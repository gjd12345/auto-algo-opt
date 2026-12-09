"""Evolve native parallel-merge peers and SISR-v2 ablations on the CVRP v2 splits."""

from __future__ import annotations

import argparse
import ast
import json
import math
import os
import random
import re
import sys
import time
from concurrent.futures import ProcessPoolExecutor
from functools import lru_cache
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

import numpy as np

from agent_skill_loop.client import ProviderFailure, load_local_env
from agent_skill_loop.cvrp_workbench.protocol import prepare_instance_arrays
from agent_skill_loop.interface_design.cvrp_sisr import (
    _shortest_depot_radii,
    compute_theorem_a_diagnostics,
    run_cvrp_sisr_dual_v1,
)
from agent_skill_loop.interface_design.cvrp_sisr_v2 import (
    CLASSIC_SISR_V2_PROGRAM,
    DEV_SUITE,
    SELECT_SUITE,
    _RECREATE,
    _RUIN,
    compile_program as compile_sisr_v2,
    load_generated_suite,
    run_sisr_v2,
)
from agent_skill_loop.interface_design.templates import run_cvrp_parallel_merge_static_v1
from agent_skill_loop.request_budget import PersistentRequestBudget
from tools.eval_quality_benchmark import _verify, split_iterations, write_quality_report
from tools.run_quality_evolution import (
    CLASSIC_SISR_PROGRAM,
    EOH_DIRECTIVES,
    MODEL,
    POPULATION_SIZE,
    PORTFOLIO_SIZE,
    SAFE_BUILTINS,
    Candidate,
    SearchState,
    _check_expression,
    _diversify,
    _live_reply,
    _rank_sample,
    _selection_options,
    compile_program as compile_sisr_v1,
)

NATIVE, SISR_V1, SISR_V2 = "cvrp_parallel_merge_static_v1", "cvrp_sisr_dual", "cvrp_sisr_v2"
NATIVE_METHODS = ("native_eoh_cvrp", "native_eohs_cvrp", "native_reevo_cvrp")
OURS_METHODS = ("ours_v2_no_math_cvrp", "ours_v2_math_cvrp", "ours_v2_bilevel_racing_cvrp")
METHODS = NATIVE_METHODS + OURS_METHODS
SEEDS = (20261124, 20261125, 20261126)
DEV_ITERS = {"mock": 6, "live": 120}
SELECT_ITERS = {"mock": 10, "live": 250}
PILOT_ITERS = {"mock": 6, "live": 12}
PILOT_TIE_FRACTION = 0.01
WINDOW_SIZE = 25
SCHEMA = "cvrp-v2-evolution/v1"
DEFAULT_OUTPUT = REPO / "experiments/quality_v2/cvrp_live"
DEFAULT_MANIFEST = REPO / "experiments/quality_v2/live_manifests/cvrp_v2_manifest.json"

NATIVE_SIGNATURE = ("distance_matrix", "demands", "capacity", "i_idx", "j_idx")
CLASSIC_CW_PROGRAM = (
    "def score_merges(distance_matrix, demands, capacity, i_idx, j_idx):\n"
    "    return distance_matrix[0, i_idx] + distance_matrix[0, j_idx] - distance_matrix[i_idx, j_idx]\n"
)
SIGNATURES = {NATIVE: {"score_merges": NATIVE_SIGNATURE},
              SISR_V2: {spec.name: spec.signature for spec in (_RUIN, _RECREATE)}}
STARTING_PROGRAMS = {NATIVE: CLASSIC_CW_PROGRAM, SISR_V1: CLASSIC_SISR_PROGRAM,
                     SISR_V2: CLASSIC_SISR_V2_PROGRAM}
_NATIVE_READS = {
    "distance_matrix[0, i_idx]", "distance_matrix[0, j_idx]", "distance_matrix[i_idx, j_idx]",
    "demands[i_idx]", "demands[j_idx]",
}


class _NativeReads(ast.NodeTransformer):
    """Check pair gathers before applying the shared positional-expression rules."""

    def __init__(self):
        self.reads = {}

    def visit_Subscript(self, node):
        if ast.unparse(node) not in _NATIVE_READS:
            raise ValueError("expected_native_pair_gather")
        name = f"__pair_read_{len(self.reads)}"
        self.reads[name] = node
        placeholder = ast.copy_location(ast.Name(id=name, ctx=ast.Load()), node)
        placeholder.native_read = node
        return placeholder


class _RestoreReads(ast.NodeTransformer):
    def visit_Name(self, node):
        return getattr(node, "native_read", node)


def validate_program(program, engine):
    """Accept only the engine's declared hooks and bounded, read-only expressions."""
    if not isinstance(program, str) or not program.strip() or len(program) > 16_000:
        raise ValueError("invalid_program_size")
    tree = ast.parse(program)
    if sum(1 for _ in ast.walk(tree)) > 600:
        raise ValueError("program_too_complex")
    signatures = SIGNATURES[engine]
    functions = {}
    for function in tree.body:
        if isinstance(function, ast.Import) and not functions and all(
            (alias.name, alias.asname) in {("numpy", None), ("numpy", "np"), ("math", None)}
            for alias in function.names
        ):
            continue
        if (not isinstance(function, ast.FunctionDef) or function.name not in signatures
                or function.name in functions or function.decorator_list or function.returns
                or getattr(function, "type_params", ())):
            raise ValueError("unexpected_hook_definition")
        signature = signatures[function.name]
        args = function.args
        if (tuple(arg.arg for arg in args.args) != signature or any(arg.annotation for arg in args.args)
                or args.posonlyargs or args.kwonlyargs or args.vararg or args.kwarg or args.defaults):
            raise ValueError("invalid_hook_signature")
        body = function.body
        if (isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant)
                and isinstance(body[0].value.value, str)):
            body = body[1:]
        if not body or not isinstance(body[-1], ast.Return) or body[-1].value is None:
            raise ValueError("expected_final_return")
        defined = set(signature)
        reserved = defined | {"np", "numpy", "math"} | SAFE_BUILTINS.keys()
        for statement in body:
            if statement is body[-1]:
                target = None
            elif (isinstance(statement, ast.Assign) and len(statement.targets) == 1
                  and isinstance(statement.targets[0], ast.Name)):
                target = statement.targets[0].id
                if target.startswith("_") or target in reserved:
                    raise ValueError("unsafe_assignment_target")
            else:
                raise ValueError("expected_local_assignment")
            reads = _NativeReads()
            expression = reads.visit(statement.value) if engine == NATIVE else statement.value
            if any(isinstance(node, ast.Name) and node.id.startswith("_")
                   and not hasattr(node, "native_read") for node in ast.walk(expression)):
                raise ValueError("unsafe_private_name")
            _check_expression(expression, defined | reads.reads.keys())
            statement.value = _RestoreReads().visit(expression) if reads.reads else expression
            if target is not None:
                defined.add(target)
        function.body = body
        functions[function.name] = function
    if functions.keys() != signatures.keys():
        raise ValueError("missing_engine_hooks")
    tree.body = list(functions.values())
    return tree


@lru_cache(maxsize=256)
def compile_native(program):
    namespace = {"__builtins__": SAFE_BUILTINS, "np": np, "numpy": np, "math": math}
    exec(compile(validate_program(program, NATIVE), "<cvrp-score-merges>", "exec"), namespace)
    return namespace["score_merges"]


def parse_program(content, engine):
    blocks = re.findall(r"```(?:python|py)?[ \t]*\r?\n([\s\S]*?)```", content, re.IGNORECASE)
    for block in blocks or [content]:
        program = block.strip() + "\n"
        try:
            if engine == NATIVE:
                compile_native(program)
            else:
                # Keep the validator's bounded float literals in the executed and exported source.
                program = ast.unparse(validate_program(program, engine)) + "\n"
                compile_sisr_v2(program)
        except (SyntaxError, ValueError):
            if len(blocks) <= 1:
                raise
        else:
            return program
    raise ValueError("missing_valid_program_in_model_reply")


def run_native(*arrays, program, time_budget_ms=None):
    return run_cvrp_parallel_merge_static_v1(
        *arrays, compile_native(program), time_budget_ms=time_budget_ms,
    )


def _solve(case, arrays, convention, engine, program, iterations, seed):
    with np.errstate(all="ignore"):
        if engine == NATIVE:
            routes, stats = run_native(*arrays, program=program)
        elif engine == SISR_V1:
            routes, stats = run_cvrp_sisr_dual_v1(
                *arrays, compile_sisr_v1(program),
                template_options={"max_iterations": iterations, "seed": seed},
            )
        else:
            routes, stats = run_sisr_v2(*arrays, program=program, max_iterations=iterations, seed=seed)
    if engine != NATIVE and stats["iterations_completed"] != iterations:
        raise RuntimeError("sisr_iteration_budget_mismatch")
    cost = _verify(case, routes, convention, None, engine)["tour_length"]
    return cost, routes


def _prepare(suite):
    convention = suite["distance_convention"]
    return [(case, prepare_instance_arrays(case, convention), convention) for case in suite["instances"]]


_worker_cases = []


def _init_worker(suite):
    global _worker_cases
    _worker_cases = _prepare(suite)


def _worker_solve(task):
    index, *options = task
    return _solve(*_worker_cases[index], *options)


class SuiteEvaluator:
    def __init__(self, suite_id, workers):
        if suite_id not in {DEV_SUITE, SELECT_SUITE} or workers < 1:
            raise ValueError("invalid_evolution_suite_or_workers")
        self.suite = load_generated_suite(suite_id)
        self.cases = _prepare(self.suite)
        self.schedule = sorted(range(len(self.cases)), key=lambda i: -len(self.cases[i][1][1]))
        self.pool = (ProcessPoolExecutor(max_workers=workers, initializer=_init_worker,
                                         initargs=(self.suite,)) if workers > 1 else None)
        self.last_key = None
        self.last_rows = None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        if self.pool is not None:
            self.pool.shutdown()

    def solve(self, engine, program, iterations, seed):
        key = (engine, program, 0 if engine == NATIVE else iterations, 0 if engine == NATIVE else seed)
        if key != self.last_key:
            if self.pool is None:
                rows = [_solve(*case, *key) for case in self.cases]
            else:
                tasks = [(i, *key) for i in self.schedule]
                scheduled = dict(zip(self.schedule, self.pool.map(_worker_solve, tasks), strict=True))
                rows = [scheduled[i] for i in range(len(self.cases))]
            self.last_key, self.last_rows = key, rows
        return self.last_rows


def race_mechanisms(evaluator, iterations, seed):
    if evaluator.suite["suite_id"] != DEV_SUITE:
        raise ValueError("pilot_requires_dev_suite")
    scorecard = {}
    for engine, program in STARTING_PROGRAMS.items():
        started = time.perf_counter()
        rows = evaluator.solve(engine, program, iterations, seed)
        scorecard[engine] = {
            "total_tour": math.fsum(cost for cost, _ in rows),
            "work_per_instance": 1 if engine == NATIVE else iterations,
            "work_unit": "construction" if engine == NATIVE else "search_iteration",
            "wall_ms": (time.perf_counter() - started) * 1000,
            "api_calls": 0,
        }
    raw_winner = min(scorecard, key=lambda engine: scorecard[engine]["total_tour"])
    cutoff = scorecard[raw_winner]["total_tour"] * (1 + PILOT_TIE_FRACTION)
    winner = SISR_V2 if scorecard[SISR_V2]["total_tour"] <= cutoff else raw_winner
    return {"suite": DEV_SUITE, "pilot_iterations": iterations, "scorecard": scorecard,
            "winner_by_pilot_tour": raw_winner, "selected_mechanism": winner,
            "selection_rule": "lowest_total_tour_with_a2_capability_preferred_within_1_percent",
            "practical_tie_fraction": PILOT_TIE_FRACTION, "api_calls": 0}


def theorem_feedback(evaluator, rows):
    """Aggregate reference-free diagnostics over the incumbent's verified dev routes."""
    def case_diagnostics(arrays, routes):
        distances, demands, capacity = arrays
        radial = _shortest_depot_radii(distances)
        decomposition = compute_theorem_a_diagnostics(*arrays, routes)
        angular = math.fsum(
            max(0.0, distances[i, j] - abs(radial[i] - radial[j]))
            for route in routes for i, j in zip(route, route[1:])
        )
        return (decomposition["total_detour_excess"], angular, decomposition["total_shell_excess"],
                math.fsum(1.0 - demands[route].sum() / capacity for route in routes) / len(routes),
                (len(demands) - 1) / len(routes), demands.sum() / (capacity * len(routes)))

    metrics = [case_diagnostics(arrays, routes)
               for (_, arrays, _), (_, routes) in zip(evaluator.cases, rows, strict=True)]
    values = dict(zip(("detour d", "angular detour", "shell excess s", "route slack",
                       "scale m=n/K", "fleet utilization rho_Q"),
                      map(np.mean, zip(*metrics, strict=True)), strict=True))
    return "Theorem A2 reference-free dev means: " + "; ".join(
        f"{label}={value:.7g}" for label, value in values.items()
    )


def _prompt(method, engine, state, call, seed, feedback, restart):
    rng = random.Random(seed * 1009 + call)
    parents = [state.best]
    context = feedback
    if method in NATIVE_METHODS[:2]:
        operators = ("E1", "E2", "M1", "M2", "M3")
        operator = "I1" if call <= POPULATION_SIZE else operators[(call - POPULATION_SIZE - 1) % 5]
        directive = EOH_DIRECTIVES[operator]
        if method == "native_eohs_cvrp":
            parents = state.portfolio if operator.startswith("E") else [rng.choice(state.portfolio)]
            coverage = np.min([row.costs for row in state.portfolio], axis=0)
            context = f"Improve complementary coverage across three merge rules. Current dev tours: {coverage.tolist()}."
        elif operator != "I1":
            parents = _rank_sample(state.population, rng, 5 if operator.startswith("E") else 1)
    elif method == "native_reevo_cvrp":
        if call <= 2:
            operator, directive = "I1", EOH_DIRECTIVES["I1"]
        else:
            step = (call - 3) % 4
            if step == 0:
                state.reflection_parents = [state.best, max(state.population, key=lambda row: row.total)]
            operator, directive = (
                ("reflect_short", "Compare better and worse merge rules and identify one actionable insight."),
                ("crossover", "Combine the two rules using short-term guidance."),
                ("reflect_long", "Consolidate short-term and previous long-term guidance."),
                ("mutation", "Mutate the best rule using the accumulated guidance."),
            )[step]
            parents = [state.best] if step == 3 else state.reflection_parents
            context = f"Short-term: {state.short_reflection}\nLong-term: {state.long_reflection}"
    else:
        operator = "directed_restart" if restart else "mutation"
        directive = (
            "Use the diagnostics to redesign both priorities around a different search mechanism."
            if restart else "Mutate or tune the incumbent's priorities based on development fitness."
        )
        parents += _rank_sample([row for row in state.population if row != state.best], rng, 2 if restart else 1)
    task = (
        "Prioritize feasible endpoint pairs for one static parallel-merge construction. "
        "Use only the supplied distances, demands, capacity and candidate pair indices."
        if engine == NATIVE else "Prioritize ruin anchors and recreate actions using the supplied dimensionless columns."
    )
    output = ("Return one concise plain-text reflection." if operator.startswith("reflect")
              else "Return the complete hook definitions in a single Python code block.")
    parent_text = "\n".join(f"Parent {row.request}, dev total {row.total:.8g}\n{row.program}" for row in parents)
    prompt = (
        f"CVRP {engine}. Operator {operator}. {directive}\n{task}\n"
        "Preserve signatures. Inputs are immutable. Return a finite score vector, higher is better. "
        "Use ONLY local variable assignments and one final return statement with positional numpy/math calls "
        "(no if/for blocks, no keyword arguments like a_min=, no helper functions).\n"
        f"Neutral program:\n{STARTING_PROGRAMS[engine]}\n{parent_text}\n{context}\n{output}"
    )
    return prompt, operator, parents


def _mock_reply(engine, operator, call):
    if operator.startswith("reflect"):
        return "Compare coverage and vary one priority term at a time."
    if engine == NATIVE:
        terms = ("- 0.5 * distance_matrix[i_idx, j_idx]",
                 "- 4.0 * (demands[i_idx] + demands[j_idx]) / capacity",
                 "+ 0.3 * np.abs(distance_matrix[0, i_idx] - distance_matrix[0, j_idx])")
        return CLASSIC_CW_PROGRAM.rstrip() + " " + terms[(call - 1) % len(terms)] + "\n"
    ruins = ("removal_saving_norm", "-radial_norm", "np.square(radial_norm)")
    return CLASSIC_SISR_V2_PROGRAM.replace("radial_norm * 0.0", ruins[(call - 1) % len(ruins)])


def _measure(evaluator, engine, program, iterations, seed, request):
    rows = evaluator.solve(engine, program, iterations, seed)
    costs = tuple(cost for cost, _ in rows)
    route_counts = tuple(len(routes) for _, routes in rows)
    return Candidate(program, request, costs, route_counts, math.fsum(costs))


def _record(candidate):
    return {"program": candidate.program, "request": candidate.request,
            "dev_total_tour": candidate.total, "dev_tour_vector": candidate.costs}


def _frozen(engine, programs):
    if engine == NATIVE:
        return {"kind": "parallel_merge_static", "programs": list(programs)}
    return {"kind": "single", "program": programs[0]}


def run_evolution(method, seed, mode, output_dir, *, request_cap=100, eval_workers=4, evaluator=None):
    if method not in METHODS or seed not in SEEDS or mode not in DEV_ITERS:
        raise ValueError("invalid_method_seed_or_mode")
    if min(request_cap, eval_workers) < 1:
        raise ValueError("request_cap_and_workers_must_be_positive")
    if evaluator is None:
        with SuiteEvaluator(DEV_SUITE, eval_workers) as dev:
            return run_evolution(method, seed, mode, output_dir, request_cap=request_cap,
                                 eval_workers=eval_workers, evaluator=dev)
    if evaluator.suite["suite_id"] != DEV_SUITE:
        raise ValueError("evolution_requires_dev_suite")
    key = None
    if mode == "live":
        load_local_env()
        key = os.environ.get("PARATERA_API_KEY")
        if not key:
            raise ValueError("PARATERA_API_KEY_missing")

    iterations = DEV_ITERS[mode]
    engine = NATIVE if method in NATIVE_METHODS else SISR_V2
    racing = race_mechanisms(evaluator, PILOT_ITERS[mode], seed) if method == OURS_METHODS[2] else None
    if racing is not None:
        engine = racing["selected_mechanism"]
        if engine != SISR_V2:
            raise ValueError(f"pilot_winner_lacks_a2_hooks:{engine}")
    guided = method in OURS_METHODS[1:]
    portfolio_method = method == NATIVE_METHODS[1]
    starting_program = STARTING_PROGRAMS[engine]
    run_id = f"{method}_s{seed}"
    cell = Path(output_dir) / mode / run_id
    cell.mkdir(parents=True, exist_ok=False)
    ledger = PersistentRequestBudget(cell / "requests.sqlite3", request_cap, run_id=run_id)
    neutral = _measure(evaluator, engine, starting_program, iterations, seed, 0)
    state = SearchState([neutral], [neutral], [neutral])
    previous_best = neutral.total
    known_programs = {starting_program}
    fingerprints = {neutral.fingerprint}
    feedback_cache = {}
    events, windows = [], []
    stagnant = 0
    restart_pending = restarted = False
    for call in range(1, request_cap + 1):
        feedback = ""
        if guided:
            incumbent = state.best
            if incumbent.request not in feedback_cache:
                rows = evaluator.solve(engine, incumbent.program, iterations, seed)
                feedback_cache[incumbent.request] = theorem_feedback(evaluator, rows)
            feedback = feedback_cache[incumbent.request]
        prompt, operator, parents = _prompt(method, engine, state, call, seed, feedback, restart_pending)
        restart_pending = False
        slot = ledger.reserve(purpose=operator, problem=engine, attempt=call, model=MODEL)
        if slot is None:
            raise RuntimeError(f"request_reservation_denied:{ledger.denial_reason}")
        ledger.mark_sent(slot)
        started = time.perf_counter()
        event = {"api_call": slot.index, "operator": operator, "parents": [row.request for row in parents]}
        if feedback:
            event["theorem_feedback"] = feedback
        terminal, usage = "response", {}
        try:
            content = (_live_reply(prompt, seed * 1009 + slot.index, key, usage)
                       if key else _mock_reply(engine, operator, slot.index))
            if operator.startswith("reflect"):
                reflection = content.strip()
                if not 0 < len(reflection) <= 4000:
                    raise ValueError("invalid_reflection_length")
                if operator == "reflect_short":
                    state.short_reflection = reflection
                else:
                    state.long_reflection = reflection
                event.update(status="reflected", reflection=reflection)
            else:
                program = parse_program(content, engine)
                event["status"] = "duplicate"
                if program not in known_programs:
                    candidate = _measure(evaluator, engine, program, iterations, seed, slot.index)
                    known_programs.add(program)
                    event["dev_total_tour"] = candidate.total
                    if candidate.fingerprint not in fingerprints:
                        fingerprints.add(candidate.fingerprint)
                        state.add(candidate, "eohs_sisr" if portfolio_method else method, restarted=restarted)
                        event["status"] = "accepted"
        except ProviderFailure as exc:
            terminal = "failed"
            usage.update(error_code=exc.error_code, status=exc.status)
            event.update(status="provider_error", error=exc.error_code)
        except OSError:
            terminal = "failed"
            usage.update(error_code="provider_io_error")
            event.update(status="provider_error", error="provider_io_error")
        except (ValueError, SyntaxError, ArithmeticError, KeyError, IndexError, TypeError) as exc:
            terminal = "invalid"
            usage.update(error_code=str(exc) if isinstance(exc, ValueError) else type(exc).__name__)
            event.update(status="invalid", error=usage["error_code"])
        finally:
            ledger.finish(slot, terminal, elapsed_seconds=time.perf_counter() - started, **usage)
        events.append(event)
        if guided and slot.index % WINDOW_SIZE == 0:
            best = state.best.total
            improvement = (previous_best - best) / previous_best if previous_best else 0.0
            stagnant = stagnant + 1 if improvement < 0.0005 else 0
            previous_best = best
            restart_pending = not restarted and stagnant >= 2 and slot.index < request_cap
            if restart_pending:
                restarted = True
                state.population = _diversify(state.archive, state.best)
            windows.append({"api_calls": slot.index, "improvement_fraction": improvement,
                            "action": "directed_restart" if restart_pending else "continue"})

    portfolio = [row.program for row in state.portfolio] if portfolio_method else None
    complete = not portfolio_method or len(portfolio) == PORTFOLIO_SIZE
    report = {
        "schema_version": SCHEMA, "status": "complete" if complete else "insufficient_portfolio",
        "method": method, "seed": seed, "mode": mode, "template": engine, "model": MODEL,
        "dev_suite": DEV_SUITE, "dev_manifest_hash": evaluator.suite["data_manifest_hash"],
        "dev_iterations": iterations, "request_cap": request_cap, "eval_workers": eval_workers,
        "api_calls_used": ledger.used, "live_api_calls": ledger.used if mode == "live" else 0,
        "request_ledger": ledger.summary(), "starting_program": starting_program, "racing": racing,
        "window_size": WINDOW_SIZE if guided else None, "windows": windows, "events": events,
        "incumbent": _record(state.best),
        "dev_elites": [_record(row) for row in sorted(state.archive, key=lambda row: (row.total, row.request))[:5]],
        "portfolio_members": [_record(row) for row in state.portfolio] if portfolio_method else [],
        "frozen_portfolio": portfolio if complete else None,
        "frozen_solver": _frozen(engine, portfolio or [state.best.program]) if complete else None,
    }
    write_quality_report(cell / "evolution.json", report)
    return report


def select_runs(runs, output_dir, *, workers=4):
    modes = {run["mode"] for run in runs}
    if len(modes) != 1 or not modes <= SELECT_ITERS.keys():
        raise ValueError("selection_requires_one_run_mode")
    mode = modes.pop()
    cells = {}
    for run in runs:
        method, seed = run["method"], run["seed"]
        engine = NATIVE if method in NATIVE_METHODS else SISR_V2
        if (run["schema_version"] != SCHEMA or run["status"] != "complete" or method not in METHODS
                or seed not in SEEDS or run["dev_suite"] != DEV_SUITE or run["template"] != engine
                or run["dev_iterations"] != DEV_ITERS[mode]):
            raise ValueError("selection_requires_completed_v2_dev_cells")
        cell = f"{method}_s{seed}"
        if cell in cells:
            raise ValueError(f"duplicate_selection_cell:{cell}")
        cells[cell] = run
    iterations = SELECT_ITERS[mode]
    selected, roster = {}, {}
    with SuiteEvaluator(SELECT_SUITE, workers) as evaluator:
        for cell, run in cells.items():
            engine = run["template"]
            options = _selection_options(
                {**run, "method": "eohs_sisr"} if run["method"] == NATIVE_METHODS[1] else run
            )
            measured = []
            costs_by_program = {}
            for programs in options:
                if engine == SISR_V2:
                    programs = tuple(ast.unparse(validate_program(program, engine)) + "\n" for program in programs)
                budgets = (0,) * len(programs) if engine == NATIVE else split_iterations(iterations, len(programs))
                vectors = []
                for program, count in zip(programs, budgets, strict=True):
                    key = (program, count)
                    if key not in costs_by_program:
                        if engine == NATIVE:
                            compile_native(program)
                        solved = evaluator.solve(engine, program, count, run["seed"])
                        costs_by_program[key] = [cost for cost, _ in solved]
                    vectors.append(costs_by_program[key])
                measured.append({"selection_total_tour": math.fsum(np.min(vectors, axis=0)),
                                 "member_iteration_budgets": list(budgets),
                                 "solver": _frozen(engine, programs)})
            winner = min(range(len(measured)), key=lambda i: measured[i]["selection_total_tour"])
            roster[cell] = measured[winner]["solver"]
            selected[cell] = {"winner_index": winner, "candidates": measured}
        report = {"schema_version": "cvrp-v2-selection/v1", "mode": mode, "suite": SELECT_SUITE,
                  "data_manifest_hash": evaluator.suite["data_manifest_hash"], "api_calls": 0,
                  "selection_iterations": iterations, "n_instances": len(evaluator.cases), "cells": selected}
    write_quality_report(Path(output_dir) / "selection.json", report)
    write_quality_report(Path(output_dir) / "solvers.json", roster)
    return report


def build_mux_manifest(output_dir=DEFAULT_OUTPUT, *, request_cap=100, eval_workers=4):
    if min(request_cap, eval_workers) < 1:
        raise ValueError("request_cap_and_workers_must_be_positive")
    return {"panes": [
        {"id": f"{method}_s{seed}", "cwd": str(REPO),
         "command": [sys.executable, str(Path(__file__).resolve()), "evolve", "--mode", "live",
                     "--method", method, "--seed", str(seed), "--request-cap", str(request_cap),
                     "--eval-workers", str(eval_workers), "--output-dir", str(Path(output_dir).resolve())]}
        for seed in SEEDS for method in METHODS
    ]}


def main(argv=None):
    arguments = list(sys.argv[1:] if argv is None else argv)
    action = arguments.pop(0) if arguments and arguments[0] in {"evolve", "select", "write-mux-manifest"} else "evolve"
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", type=Path, default=DEFAULT_OUTPUT)
    parser.add_argument("--eval-workers", type=int, default=4)
    if action == "write-mux-manifest":
        parser.add_argument("--output", type=Path, default=DEFAULT_MANIFEST)
        parser.add_argument("--request-cap", type=int, default=100)
        args = parser.parse_args(arguments)
        write_quality_report(args.output, build_mux_manifest(
            args.output_dir, request_cap=args.request_cap, eval_workers=args.eval_workers,
        ))
        return 0
    parser.add_argument("--mode", choices=tuple(DEV_ITERS), default="mock")
    if action == "select":
        parser.add_argument("--runs", nargs="+", type=Path)
        args = parser.parse_args(arguments)
        paths = args.runs or sorted((args.output_dir / args.mode).glob("*/evolution.json"))
        runs = [json.loads(path.read_text(encoding="utf-8")) for path in paths]
        if any(run["mode"] != args.mode for run in runs):
            parser.error("run mode differs from --mode")
        select_runs(runs, args.output_dir, workers=args.eval_workers)
        return 0
    parser.add_argument("--method", choices=METHODS, required=True)
    parser.add_argument("--seed", type=int, choices=SEEDS, default=SEEDS[0])
    parser.add_argument("--request-cap", type=int, default=100)
    args = parser.parse_args(arguments)
    result = run_evolution(args.method, args.seed, args.mode, args.output_dir, request_cap=args.request_cap,
                           eval_workers=args.eval_workers)
    print(json.dumps({key: result[key] for key in ("status", "method", "seed", "api_calls_used", "live_api_calls")}))
    return int(result["status"] != "complete")


if __name__ == "__main__":
    raise SystemExit(main())
