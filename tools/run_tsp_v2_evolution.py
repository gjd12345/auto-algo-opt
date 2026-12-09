"""Evolve native TSP peers and alpha-GLS ablations on the development split."""

from __future__ import annotations

import argparse
import ast
import json
import math
import os
import random
import re
import sys
from concurrent.futures import ThreadPoolExecutor
from functools import lru_cache
from itertools import combinations
from pathlib import Path
from time import perf_counter
from typing import NamedTuple, Sequence

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

import numpy as np

from agent_skill_loop.client import ProviderFailure, load_local_env
from agent_skill_loop.cvrp_workbench.tsp_obp import (
    compute_tsp_distance_matrix,
    solve_tsp_nn_2opt,
    verify_tsp_solution,
)
from agent_skill_loop.interface_design._tsp_v2_kernels import compute_held_karp_alpha_graph
from agent_skill_loop.interface_design.contracts import sha256_text
from agent_skill_loop.interface_design.runtime import compile_hook_function
from agent_skill_loop.interface_design.templates import get_template_spec
from agent_skill_loop.interface_design.tsp_quality import _normalization_scale
from agent_skill_loop.interface_design.tsp_v2 import (
    CLASSIC_TSP_V2_PROGRAM,
    NATIVE_RAW_TSP_SEED,
    TSP_NATIVE_RAW_TEMPLATE_KEY,
    TSP_V2_TEMPLATE_KEY,
)
from agent_skill_loop.request_budget import PersistentRequestBudget
from research_agent.contracts import atomic_write_text
from tools.eval_tsp_quality import DEV_SUITE, NN_BASELINE, load_tsp_quality_suite
from tools.run_quality_evolution import (
    EOH_DIRECTIVES, MODEL, POPULATION_SIZE, PORTFOLIO_SIZE, SAFE_BUILTINS, SEEDS,
    WindowMonitor, _check_expression,
)
from tools.run_tsp_quality_evolution import SELECT_SUITE, _live_reply, _split_budget

NATIVE_METHODS = ("native_eoh_tsp", "native_eohs_tsp", "native_reevo_tsp")
OURS_METHODS = ("ours_v2_no_math_tsp", "ours_v2_math_tsp", "ours_v2_bilevel_racing_tsp")
METHODS = (*NATIVE_METHODS, *OURS_METHODS)
EOH, EOHS, REEVO = NATIVE_METHODS
NO_MATH, MATH, RACING = OURS_METHODS
DEV_ITERS = {"live": 60, "mock": 4}
SELECT_ITERS = {"live": 100, "mock": 6}
WINDOW_SIZE = 15
DEFAULT_OUTPUT = Path("experiments/quality_v2/tsp_live")
DEFAULT_MANIFEST = Path("experiments/quality_v2/live_manifests/tsp_v2_manifest.json")
RUN_SCHEMA = "tsp-v2-evolution/v1"


def _template(method):
    return TSP_NATIVE_RAW_TEMPLATE_KEY if method in NATIVE_METHODS else TSP_V2_TEMPLATE_KEY


def _write_json(path, payload):
    atomic_write_text(path, json.dumps(payload, indent=2, allow_nan=False) + "\n")


def _canonical_program(program, key):
    """Apply the evolution grammar before the shared evaluator's AST gate."""
    spec = get_template_spec(*key)
    if not program.strip() or len(program) > 12_000:
        raise ValueError("invalid_program_size")
    tree = ast.parse(program)
    if not tree.body or sum(1 for _ in ast.walk(tree)) > 450:
        raise ValueError("program_too_complex")
    function = tree.body[-1]
    for node in tree.body[:-1]:
        if not isinstance(node, ast.Import) or any(
            (alias.name, alias.asname) not in {("numpy", None), ("numpy", "np"), ("math", None)}
            for alias in node.names
        ):
            raise ValueError("unexpected_tsp_source_statement")
    if not isinstance(function, ast.FunctionDef) or function.name != spec.hook_name:
        raise ValueError("expected_only_tsp_edge_hook")
    args = function.args
    if (
        tuple(arg.arg for arg in args.args) != spec.hook_signature
        or any(arg.annotation for arg in args.args)
        or args.posonlyargs or args.kwonlyargs or args.vararg or args.kwarg or args.defaults
        or function.returns or function.decorator_list or getattr(function, "type_params", [])
    ):
        raise ValueError("invalid_tsp_hook_signature")
    body = function.body[1:] if ast.get_docstring(function, clean=False) is not None else function.body
    if not body or not isinstance(body[-1], ast.Return) or body[-1].value is None:
        raise ValueError("expected_final_tsp_return")
    defined = set(spec.hook_signature)
    reserved = defined | {"np", "numpy", "math"} | SAFE_BUILTINS.keys()
    for statement in body:
        if isinstance(statement, ast.Assign) and len(statement.targets) == 1:
            target = statement.targets[0]
            if not isinstance(target, ast.Name) or target.id.startswith("_") or target.id in reserved:
                raise ValueError("unsafe_assignment_target")
        elif statement is body[-1]:
            target = None
        else:
            raise ValueError("expected_local_assignment")
        if any(isinstance(node, ast.IfExp) for node in ast.walk(statement.value)):
            raise ValueError("conditional_expression_forbidden")
        _check_expression(statement.value, defined)
        if target is not None:
            defined.add(target.id)
    function.body = body
    tree.body = [function]
    # Use the same validated float literals and restricted runtime in both phases.
    return ast.unparse(tree) + "\n"


@lru_cache(maxsize=256)
def _compile(program, key):
    spec = get_template_spec(*key)
    return compile_hook_function(
        _canonical_program(program, key), hook_name=spec.hook_name, expected_args=spec.hook_signature,
    )


def _parse_reply(content, key):
    blocks = re.findall(r"```(?:python|py)?[ \t]*\r?\n([\s\S]*?)```", content, re.IGNORECASE)
    for source in (*blocks, content):
        if re.search(r"(?m)^def score_penalize_edges\s*\(", source):
            return _canonical_program(source.strip(), key)
    raise ValueError("missing_tsp_program_in_reply")


class TspSuiteEvaluator:
    def __init__(self, suite_id, workers=4):
        if suite_id not in (DEV_SUITE, SELECT_SUITE) or workers < 1:
            raise ValueError("invalid_tsp_suite_or_workers")
        self.suite_id = suite_id
        suite = load_tsp_quality_suite(suite_id)
        self.cases = suite["instances"]
        self.convention = suite["distance_convention"]
        self.matrices = [
            compute_tsp_distance_matrix(case["coordinates"], distance_convention=self.convention)
            for case in self.cases
        ]
        self.workers = workers
        self.alpha_graphs = {}
        self.warmed = set()

    def verified_cost(self, index, tour):
        case = self.cases[index]
        verified = verify_tsp_solution(
            case, tour, distance_convention=self.convention, expected_matrix=self.matrices[index],
        )
        if not verified["valid"]:
            raise ValueError(f"invalid_tsp_tour:{case['instance_id']}:{verified['error_code']}")
        return float(verified["tour_length"])

    def _diagnostics(self, index, tour, cost, metadata):
        matrix = self.matrices[index]
        if index not in self.alpha_graphs:
            self.alpha_graphs[index] = compute_held_karp_alpha_graph(matrix)
        graph = self.alpha_graphs[index]
        bound = metadata["L_1T"]
        if not math.isclose(bound, graph.lower_bound, rel_tol=1e-12, abs_tol=1e-12):
            raise RuntimeError("tsp_alpha_diagnostic_bound_mismatch")
        sigma = _normalization_scale(matrix, bound)
        excess = graph.alpha[tour, np.roll(tour, -1)] / sigma
        return {
            "dual_gap": (cost - bound) / bound if bound > 0.0 else None,
            "nonzero_alpha_edge_share": float(np.count_nonzero(excess > 1e-12) / len(tour)),
            "sum_alpha_over_sigma": float(excess.sum()),
        }

    def solve(self, key, program, iterations, seed, *, diagnostics=False):
        if diagnostics and (key != TSP_V2_TEMPLATE_KEY or self.suite_id != DEV_SUITE):
            raise ValueError("alpha_feedback_requires_v2_and_dev")
        runner = get_template_spec(*key).runner
        hook = _compile(program, key)
        if key not in self.warmed:
            cities = np.random.default_rng(0).random((12, 2))
            matrix = np.linalg.norm(cities[:, None] - cities[None, :], axis=2)
            runner(matrix, template_options={"max_iterations": 1})
            self.warmed.add(key)

        def one(index):
            with np.errstate(all="ignore"):
                tour, meta = runner(
                    self.matrices[index], hook, capture_merge_sequence=True,
                    template_options={"max_iterations": iterations, "seed": seed},
                )
            cost = self.verified_cost(index, tour)
            if not math.isclose(cost, meta["best_cost"], rel_tol=1e-12, abs_tol=1e-12):
                raise ValueError("tsp_objective_mismatch")
            action = meta.get("first_action")
            stats = self._diagnostics(index, tour, cost, meta["diagnostics"]) if diagnostics else None
            return cost, tuple(action) if action is not None else None, stats, meta["informative_hook_calls"]

        indexes = range(len(self.cases))
        if self.workers == 1:
            return list(map(one, indexes))
        with ThreadPoolExecutor(max_workers=self.workers) as pool:
            return list(pool.map(one, indexes))


def race_tsp_mechanisms(evaluator, pilot_iters, seed):
    if evaluator.suite_id != DEV_SUITE:
        raise ValueError("tsp_racing_requires_dev")
    started = perf_counter()
    nn_costs = [
        evaluator.verified_cost(i, solve_tsp_nn_2opt(matrix, time_budget_ms=None)[0])
        for i, matrix in enumerate(evaluator.matrices)
    ]
    scorecard = {NN_BASELINE: {
        "total_tour": math.fsum(nn_costs), "wall_ms": 1000 * (perf_counter() - started), "api_calls": 0,
    }}
    for key, program in (
        (TSP_NATIVE_RAW_TEMPLATE_KEY, NATIVE_RAW_TSP_SEED),
        (TSP_V2_TEMPLATE_KEY, CLASSIC_TSP_V2_PROGRAM),
    ):
        started = perf_counter()
        rows = evaluator.solve(key, program, pilot_iters, seed)
        scorecard[key[0]] = {
            "total_tour": math.fsum(row[0] for row in rows),
            "pilot_iterations": pilot_iters, "wall_ms": 1000 * (perf_counter() - started), "api_calls": 0,
        }
    alpha = TSP_V2_TEMPLATE_KEY[0]
    winner = min(scorecard, key=lambda name: (scorecard[name]["total_tour"], name != alpha, name))
    return {
        "suite": DEV_SUITE, "pilot_iterations": pilot_iters, "scorecard": scorecard,
        "winner_by_pilot_tour": winner, "selected_mechanism": winner, "api_calls": 0,
    }


class Candidate(NamedTuple):
    program: str
    request: int
    iterations: int
    costs: tuple
    first_actions: tuple
    diagnostics: tuple

    @property
    def total(self):
        return math.fsum(self.costs)

    @property
    def fingerprint(self):
        return self.first_actions, tuple(round(cost, 8) for cost in self.costs)

    def report(self):
        return {
            "program": self.program, "request": self.request, "iterations": self.iterations,
            "dev_total_tour": self.total, "dev_tour_vector": list(self.costs),
        }


def _measure(evaluator, key, program, request, iterations, seed, *, diagnostics=False):
    rows = evaluator.solve(key, program, iterations, seed, diagnostics=diagnostics)
    if iterations and not any(row[3] for row in rows):
        raise ValueError("constant_tsp_hook_scores")
    return Candidate(program, request, iterations, tuple(row[0] for row in rows),
                     tuple(row[1] for row in rows), tuple(row[2] for row in rows))


def _rank(candidate):
    return candidate.total, candidate.request


def _coverage(vectors):
    return math.fsum(min(costs) for costs in zip(*vectors, strict=True))


def _portfolio(candidates, bonus):
    size = min(PORTFOLIO_SIZE, len(candidates))
    ordered = sorted(candidates, key=lambda candidate: candidate.request)

    def score(members):
        return _coverage((bonus[members[0].request].costs, *(m.costs for m in members[1:]))), tuple(
            m.request for m in members
        )

    winner = min(combinations(ordered, size), key=score)
    return [bonus[winner[0].request], *winner[1:]]


def theorem_b2_feedback(evaluator, candidate):
    groups = {}
    for case, stats in zip(evaluator.cases, candidate.diagnostics, strict=True):
        distribution = case.get("distribution") or str(case["cell"]).rsplit("_n", 1)[0]
        groups.setdefault(distribution, []).append(stats)

    def mean_text(rows, metric):
        values = [row[metric] for row in rows if row[metric] is not None]
        return f"{math.fsum(values) / len(values):.5g}" if values else "undefined"

    metrics = ("dual_gap", "nonzero_alpha_edge_share", "sum_alpha_over_sigma")
    summary = "; ".join(
        f"{name}: " + ", ".join(mean_text(rows, metric) for metric in metrics)
        for name, rows in sorted(groups.items())
    )
    return (
        "Theorem B2 reference-free development diagnostics. Per-distribution means of "
        "(L(H) - L_1T)/L_1T, nonzero-alpha edge share, sum(alpha_e/sigma), in that order: "
        f"{summary}. Each edge of an optimal tour has alpha_e at most L(H) - L_1T. "
        "Use alpha with the incumbent gap and penalty progress to prioritize suspect edges."
    )


def _prompt(method, key, neutral, best, population, portfolio, reflection, call, seed, restart, feedback):
    rng = random.Random((seed << 16) + call)
    parents = [best]
    context = feedback
    if method in (EOH, EOHS):
        ops = ("E1", "E2", "M1", "M2", "M3")
        op = "I1" if call <= POPULATION_SIZE else ops[(call - POPULATION_SIZE - 1) % len(ops)]
        directive = EOH_DIRECTIVES[op]
        pool = portfolio if method == EOHS else population
        if op != "I1":
            parents = list(pool) if op.startswith("E") else [rng.choice(pool)]
        if method == EOHS:
            context = "Design complementary rules for a three-member portfolio with evenly split iterations."
    elif method == REEVO:
        op, directive = (
            ("reflect_short", "Compare the better and worse rules and give one actionable insight."),
            ("crossover", "Combine the two rules using the short reflection."),
            ("reflect_long", "Extract durable guidance from the previous reflections."),
            ("mutation", "Mutate the best rule using accumulated guidance."),
        )[(call - 1) % 4]
        if op in ("reflect_short", "crossover"):
            parents = [best, max(population, key=_rank)]
        context = f"Short reflection: {reflection.get('reflect_short', '')}\nLong reflection: {reflection.get('reflect_long', '')}"
    else:
        op = "directed_restart" if restart else "mutation"
        directive = (
            "Redesign the rule around a new nonlinear interaction of edge length, alpha, "
            "neighbor ranks, dual gap and search progress."
            if restart else "Mutate and refine the rule to lower total development tour length."
        )
        others = [candidate for candidate in population if candidate != best]
        if others:
            parents += rng.sample(others, min(2 if restart else 1, len(others)))

    spec = get_template_spec(*key)
    signature = ", ".join(spec.hook_signature)
    sources = "\n".join(f"Call {p.request}, development tour total {p.total:.8g}\n{p.program}" for p in parents)
    response = (
        "Return one concise plain-text reflection." if op.startswith("reflect")
        else "Return the complete Python function in one Python code block."
    )
    return (
        f"Engine: {key[0]}. Operator: {op}. {directive}\n"
        f"Signature: def {spec.hook_name}({signature}):\n"
        "All arguments are read-only 1D float64 features. Return a finite score for each edge; "
        "higher scores penalize edges first. Use only local assignments and one final return. "
        "Use positional arguments only for read-only NumPy and math calls. "
        "No if/for, conditional expressions, kwargs, helper functions, mutation, randomness or I/O.\n"
        f"Neutral starting program:\n{neutral}\n{sources}\n{context}\n{response}"
    ), op, parents


def _mock_reply(key, operator, call):
    if operator.startswith("reflect"):
        return "Adjust the penalty decay to complement the best rule."
    spec = get_template_spec(*key)
    expressions = (
        "edge_len_norm / (1.0 + 2.0 * penalty_norm)",
        "edge_len_norm - 0.25 * penalty_norm",
        "edge_len_norm * (1.0 - 0.7 * penalty_norm)",
        "edge_len_norm / (0.75 + penalty_norm)",
    ) if key == TSP_NATIVE_RAW_TEMPLATE_KEY else (
        "(edge_len_norm + 0.2 * alpha_norm) / (1.0 + penalty_norm)",
        "edge_len_norm + alpha_norm * (1.0 - stag_ratio) - 0.25 * penalty_norm",
        "(edge_len_norm + 0.4 * alpha_rank_u) / (1.0 + penalty_norm)",
        "edge_len_norm + np.maximum(alpha_norm - dual_gap_norm, 0.0) - penalty_norm",
    )
    expr = expressions[(call - 1) % len(expressions)]
    return f"```python\ndef {spec.hook_name}({', '.join(spec.hook_signature)}):\n    return {expr}\n```"


def run_tsp_evolution(
    method, seed, mode, output_dir, *, request_cap=60, eval_workers=4, evaluator=None,
):
    if method not in METHODS or seed not in SEEDS or mode not in DEV_ITERS or request_cap < 0:
        raise ValueError("invalid_tsp_cell")
    ev = evaluator if evaluator is not None else TspSuiteEvaluator(DEV_SUITE, eval_workers)
    if ev.suite_id != DEV_SUITE:
        raise ValueError("tsp_evolution_requires_dev")
    key = _template(method)
    dev_iters = DEV_ITERS[mode]
    math_guided = method in (MATH, RACING)
    api_key = None
    if mode == "live":
        load_local_env()
        api_key = os.environ.get("PARATERA_API_KEY")
        if not api_key:
            raise ValueError("PARATERA_API_KEY_missing")

    started = perf_counter()
    racing = race_tsp_mechanisms(ev, 25 if mode == "live" else dev_iters, seed) if method == RACING else None
    if racing is not None and racing["selected_mechanism"] != key[0]:
        raise RuntimeError(f"tsp_v2_lost_pilot:{racing['selected_mechanism']}")
    neutral = NATIVE_RAW_TSP_SEED if method in NATIVE_METHODS else CLASSIC_TSP_V2_PROGRAM
    run_id = f"{method}_s{seed}"
    cell = output_dir / mode / run_id
    cell.mkdir(parents=True, exist_ok=False)
    ledger = PersistentRequestBudget(cell / "requests.sqlite3", request_cap, run_id=run_id)

    budgets = _split_budget(dev_iters, PORTFOLIO_SIZE) if method == EOHS else (dev_iters,)
    bonus = {}

    def measure(program, request):
        candidate = _measure(ev, key, program, request, budgets[-1], seed, diagnostics=math_guided)
        if method == EOHS:
            bonus[request] = (
                candidate if budgets[0] == budgets[-1]
                else _measure(ev, key, program, request, budgets[0], seed)
            )
        return candidate

    best = measure(neutral, 0)
    archive = [best]
    population = [best]
    portfolio = [bonus[0]] if method == EOHS else []
    reflection = {}
    monitor = WindowMonitor(WINDOW_SIZE, best.total, math_guided)
    known = {_canonical_program(neutral, key)}
    fingerprints = {best.fingerprint}
    events = []
    stopped = False
    for call in range(1, request_cap + 1):
        feedback = theorem_b2_feedback(ev, best) if math_guided else ""
        prompt, operator, parents = _prompt(
            method, key, neutral, best, population, portfolio, reflection, call, seed,
            monitor.restarted, feedback,
        )
        slot = ledger.reserve(purpose=operator, problem=key[0], attempt=call, model=MODEL)
        if slot is None:
            raise RuntimeError(f"tsp_budget_denied:{ledger.denial_reason}")
        ledger.mark_sent(slot)
        requested = perf_counter()
        request_seed = seed * 1009 + slot.index
        event = {
            "api_call": slot.index, "request_seed": request_seed, "operator": operator,
            "parents": [parent.request for parent in parents], "directed_restart": monitor.restarted,
        }
        if feedback:
            event["theorem_feedback"] = feedback
        ledger_state = "response"
        usage = {}
        try:
            content = (
                _live_reply(prompt, request_seed, api_key, usage) if mode == "live"
                else _mock_reply(key, operator, slot.index)
            )
            if operator.startswith("reflect"):
                reflection[operator] = content.strip()[:4000]
                event.update(status="reflected", reflection=reflection[operator])
            else:
                program = _parse_reply(content, key)
                if program in known:
                    event.update(status="duplicate", duplicate_kind="source")
                else:
                    candidate = measure(program, slot.index)
                    known.add(program)
                    event["dev_total_tour"] = candidate.total
                    # Split-budget EoHS members may tie on a limited pilot while
                    # still providing different scoring rules for selection.
                    if method != EOHS and candidate.fingerprint in fingerprints:
                        event.update(status="duplicate", duplicate_kind="behavior")
                    else:
                        fingerprints.add(candidate.fingerprint)
                        archive.append(candidate)
                        best = min(best, candidate, key=_rank)
                        population = sorted([*population, candidate], key=_rank)[:POPULATION_SIZE]
                        if method == EOHS:
                            portfolio_pool = {member.request: member for member in population}
                            for member in portfolio:
                                portfolio_pool[member.request] = next(
                                    row for row in archive if row.request == member.request
                                )
                            portfolio_pool[candidate.request] = candidate
                            portfolio = _portfolio(portfolio_pool.values(), bonus)
                        event["status"] = "accepted"
        except (ProviderFailure, OSError) as exc:
            ledger_state = "failed"
            error = exc.error_code if isinstance(exc, ProviderFailure) else "provider_io_error"
            if isinstance(exc, ProviderFailure):
                usage["status"] = exc.status
            event.update(status="provider_error", error=error)
            usage["error_code"] = error
        except (ValueError, SyntaxError, TypeError, ArithmeticError, KeyError, IndexError) as exc:
            ledger_state = "invalid"
            error = str(exc) if isinstance(exc, ValueError) else type(exc).__name__
            event.update(status="invalid", error=error)
            usage["error_code"] = error
        finally:
            ledger.finish(slot, ledger_state, elapsed_seconds=perf_counter() - requested, **usage)
        events.append(event)
        if math_guided:
            action = monitor.observe(slot.index, best.total, event["status"])
            if action == "directed_restart":
                # Keep the incumbent as the anchor and clear the active parent pool.
                population = [best]
            if action == "early_stop":
                stopped = slot.index < request_cap
                break

    complete = method != EOHS or len(portfolio) == PORTFOLIO_SIZE
    report = {
        "schema_version": RUN_SCHEMA, "status": "complete" if complete else "insufficient_portfolio",
        "method": method, "seed": seed, "mode": mode, "template": list(key), "model": MODEL,
        "dev_suite": DEV_SUITE, "dev_iterations": dev_iters, "request_cap": request_cap,
        "api_calls_used": ledger.used, "live_api_calls": ledger.used if mode == "live" else 0,
        "request_ledger": ledger.summary(), "early_stopped": stopped, "windows": monitor.rows,
        "window_size": WINDOW_SIZE, "racing": racing, "starting_program": neutral,
        "incumbent": best.report(), "dev_elites": [c.report() for c in sorted(archive, key=_rank)[:5]],
        "portfolio_members": [c.report() for c in portfolio], "events": events,
        "evolution_wall_ms": 1000 * (perf_counter() - started),
    }
    if portfolio:
        report["portfolio_dev_total_tour"] = _coverage(member.costs for member in portfolio)
    _write_json(cell / "evolution.json", report)
    return report


def _solver_manifest(solver_id, key, program):
    spec = get_template_spec(*key)
    program = _canonical_program(program, key)
    return {
        "solver_id": solver_id, "template_id": key[0], "template_version": key[1],
        "problem_family": "tsp", "template_source_sha256": spec.template_source_sha256,
        "hook_name": spec.hook_name, "hook_code": program, "hook_code_sha256": sha256_text(program),
    }


def select_tsp_runs(runs, output_dir, *, workers=4):
    if not runs:
        raise ValueError("no_tsp_evolution_runs")
    mode = runs[0]["mode"]
    select_iters = SELECT_ITERS[mode]
    ev = TspSuiteEvaluator(SELECT_SUITE, workers)
    cells = {}
    solvers = []
    for run in runs:
        method, seed = run["method"], run["seed"]
        cell = f"{method}_s{seed}"
        key = _template(method)
        if (
            method not in METHODS or seed not in SEEDS or cell in cells
            or run["schema_version"] != RUN_SCHEMA or run["status"] != "complete"
            or run["mode"] != mode or run["dev_suite"] != DEV_SUITE or tuple(run["template"]) != key
            or run["dev_iterations"] != DEV_ITERS[mode]
        ):
            raise ValueError(f"invalid_tsp_selection_run:{cell}")
        ranked = {candidate["program"]: candidate for candidate in (*run["dev_elites"], run["incumbent"])}
        if method == EOHS:
            portfolio = tuple(row["program"] for row in run["portfolio_members"])
            if len(set(portfolio)) != PORTFOLIO_SIZE:
                raise ValueError(f"invalid_tsp_selection_portfolio:{cell}")
            options = list(dict.fromkeys([portfolio, *combinations(ranked, PORTFOLIO_SIZE)]))
            total_budgets = _split_budget(select_iters, PORTFOLIO_SIZE)
        else:
            options = [(program,) for program in ranked]
            total_budgets = (select_iters,)
        evaluated = {}
        totals = []
        for programs in options:
            vectors = []
            for program, iterations in zip(programs, total_budgets, strict=True):
                measurement = (program, iterations)
                if measurement not in evaluated:
                    evaluated[measurement] = [r[0] for r in ev.solve(key, program, iterations, seed)]
                vectors.append(evaluated[measurement])
            totals.append(_coverage(vectors))
        index = min(range(len(totals)), key=totals.__getitem__)
        programs = options[index]
        ids = [cell] if method != EOHS else [f"{cell}_m{i}" for i in range(1, PORTFOLIO_SIZE + 1)]
        solvers.extend(_solver_manifest(name, key, program) for name, program in zip(ids, programs, strict=True))
        cells[cell] = {
            "winner_index": index, "winner_selection_total": totals[index],
            "candidates": len(options), "solver_ids": ids, "budgets": list(total_budgets),
        }
    report = {
        "schema_version": "tsp-v2-selection/v1", "suite": SELECT_SUITE, "mode": mode,
        "selection_iterations": select_iters, "cells": cells,
    }
    _write_json(output_dir / "solvers.json", {"solvers": solvers})
    _write_json(output_dir / "selection.json", report)
    return report


def build_tsp_mux_manifest(output_dir=DEFAULT_OUTPUT, *, request_cap=60, eval_workers=4):
    if request_cap < 0 or eval_workers < 1:
        raise ValueError("invalid_tsp_manifest_limits")
    return {"panes": [
        {
            "id": f"{method}_s{seed}", "cwd": str(REPO),
            "command": [
                sys.executable, str(REPO / "tools" / "run_tsp_v2_evolution.py"),
                "--mode", "live", "--method", method, "--seed", str(seed),
                "--request-cap", str(request_cap), "--eval-workers", str(eval_workers),
                "--output-dir", str(output_dir.resolve()),
            ],
        }
        for seed in SEEDS for method in METHODS
    ]}


def main(argv: Sequence[str] | None = None):
    arguments = list(sys.argv[1:] if argv is None else argv)
    action = arguments.pop(0) if arguments and arguments[0] in {"select", "write-mux-manifest", "evolve"} else "evolve"
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", type=Path, default=DEFAULT_OUTPUT)
    parser.add_argument("--eval-workers", type=int, default=4)
    if action == "write-mux-manifest":
        parser.add_argument("--output", type=Path, default=DEFAULT_MANIFEST)
        parser.add_argument("--request-cap", type=int, default=60)
        args = parser.parse_args(arguments)
        _write_json(args.output, build_tsp_mux_manifest(
            args.output_dir, request_cap=args.request_cap, eval_workers=args.eval_workers,
        ))
        return 0
    parser.add_argument("--mode", choices=DEV_ITERS, default="mock")
    if action == "select":
        args = parser.parse_args(arguments)
        runs = [
            json.loads(path.read_bytes())
            for path in sorted((args.output_dir / args.mode).glob("*/evolution.json"))
        ]
        select_tsp_runs(runs, args.output_dir, workers=args.eval_workers)
        return 0

    parser.add_argument("--method", choices=METHODS)
    parser.add_argument("--seed", type=int, choices=SEEDS, default=SEEDS[0])
    parser.add_argument("--request-cap", type=int)
    parser.add_argument("--smoke", action="store_true", help="use a small mock request budget")
    parser.add_argument("--select-after", action="store_true")
    args = parser.parse_args(arguments)
    if args.mode == "live" and (args.method is None or args.smoke):
        parser.error("live runs require --method; use write-mux-manifest for the full sweep")
    cap = args.request_cap if args.request_cap is not None else (5 if args.smoke else 60)
    ev = TspSuiteEvaluator(DEV_SUITE, args.eval_workers)
    runs = [
        run_tsp_evolution(method, args.seed, args.mode, args.output_dir, request_cap=cap, evaluator=ev)
        for method in ((args.method,) if args.method else METHODS)
    ]
    if args.select_after:
        select_tsp_runs(runs, args.output_dir, workers=args.eval_workers)
    print(json.dumps({
        "runs": [{field: run[field] for field in ("method", "seed", "status", "api_calls_used")} for run in runs],
    }, indent=2))
    return int(any(run["status"] != "complete" for run in runs))


if __name__ == "__main__":
    raise SystemExit(main())
