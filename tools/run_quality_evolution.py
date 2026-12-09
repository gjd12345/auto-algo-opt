"""Run matched-request, same-engine CVRP evolution and freeze on selection data."""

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
from dataclasses import dataclass, field
from functools import lru_cache
from itertools import combinations
from pathlib import Path
from typing import Any, Callable, Sequence

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

import numpy as np

from agent_skill_loop.client import ProviderFailure, http_post_with_deadline, load_local_env
from agent_skill_loop.cvrp_workbench.protocol import prepare_instance_arrays
from agent_skill_loop.interface_design.cvrp_sisr import (
    SISR_TEMPLATE_KEY,
    compute_theorem_a_diagnostics,
    run_cvrp_sisr_dual_v1,
)
from agent_skill_loop.interface_design.templates import get_template_spec
from agent_skill_loop.request_budget import PersistentRequestBudget
from tools.eval_quality_benchmark import (
    DEV_SUITE,
    _verify,
    _warm_solver,
    load_quality_suite,
    split_iterations,
    write_quality_report,
)


CLASSIC_SISR_PROGRAM = """def score_ruin_nodes(radial_norm, removal_saving_norm, route_detour_norm, route_shell_excess, route_load_frac, route_size_frac, iter_frac, stag_ratio):
    return removal_saving_norm

def score_recreate_action(insert_delta_norm, regret2_norm, detour_delta_norm, radius_ext_norm, customer_radial_norm, route_load_after_frac, is_new_route, fleet_slack):
    return 0.5 * regret2_norm - insert_delta_norm - 1.5 * is_new_route
"""
METHODS = (
    "eoh_sisr", "eohs_sisr", "reevo_sisr", "ours_no_math_sisr", "ours_math_sisr", "ours_bilevel_racing",
)
SEEDS = (20261124, 20261125, 20261126)
SELECT_SUITE = "cvrp_select_multiscale_64"
MODEL = "DeepSeek-V4.1-Flash"
ENDPOINT = "https://llmapi.paratera.com/v1/chat/completions"
POPULATION_SIZE = 10
PORTFOLIO_SIZE = 3
HOOK_SPECS = {spec.name: spec.signature for spec in get_template_spec(*SISR_TEMPLATE_KEY).effective_hook_specs}
EOH_DIRECTIVES = {
    "I1": "Initialize a distinct heuristic from the task and neutral seed.",
    "E1": "Design a substantially different heuristic from the supplied parents.",
    "E2": "Identify a shared idea in the parents and build a new heuristic using it.",
    "M1": "Revise the selected parent to improve development fitness.",
    "M2": "Tune the selected parent's key parameters while retaining its structure.",
    "M3": "Simplify the selected parent by removing redundant components.",
}

# NumPy calls use fixed positional arities that exclude out= and allocation sizes.
NUMPY_ARITIES = {
    **dict.fromkeys(("abs", "absolute", "square", "sqrt", "log", "log1p", "exp", "expm1",
                     "tanh", "sign", "negative", "sin", "cos", "floor", "ceil", "isfinite",
                     "mean", "std", "median", "max", "min", "sum", "zeros_like", "ones_like", "argsort", "square", "nan_to_num"), 1),
    **dict.fromkeys(("maximum", "minimum", "power", "hypot", "greater", "less",
                     "logical_and", "logical_or", "percentile", "quantile", "full_like"), 2),
    "clip": 3, "where": 3,
}
MATH_ARITIES = {**dict.fromkeys(("sqrt", "log", "log1p", "exp", "tanh", "sin", "cos", "fabs"), 1),
                "hypot": 2}
SAFE_BUILTINS = {"abs": abs, "min": min, "max": max, "len": len, "float": float}
SAFE_EXPRESSIONS = (
    ast.Expression, ast.Name, ast.Load, ast.Constant, ast.BinOp, ast.UnaryOp,
    ast.Add, ast.Sub, ast.Mult, ast.Div, ast.Mod, ast.Pow, ast.UAdd, ast.USub, ast.Invert,
    ast.Compare, ast.Lt, ast.LtE, ast.Gt, ast.GtE, ast.Eq, ast.NotEq,
    ast.BitAnd, ast.BitOr, ast.BoolOp, ast.And, ast.Or, ast.Not, ast.IfExp,
    ast.Call, ast.Attribute,
)


def _check_expression(expression: ast.expr, defined: set[str]) -> None:
    for node in ast.walk(expression):
        if not isinstance(node, SAFE_EXPRESSIONS):
            raise ValueError(f"unsafe_expression:{type(node).__name__}")
        if isinstance(node, ast.Name) and node.id not in defined | {"np", "numpy", "math"} | SAFE_BUILTINS.keys():
            raise ValueError(f"unsafe_name:{node.id}")
        if isinstance(node, ast.Constant):
            if type(node.value) not in (int, float, bool) or abs(node.value) > 1e12 or not math.isfinite(node.value):
                raise ValueError("unsafe_literal")
            # Float arithmetic has bounded cost, even for chained local expressions.
            if type(node.value) is int:
                node.value = float(node.value)
        if isinstance(node, ast.Attribute):
            if not isinstance(node.value, ast.Name):
                raise ValueError("unsafe_attribute")
            allowed = {"np": NUMPY_ARITIES, "numpy": NUMPY_ARITIES, "math": MATH_ARITIES}.get(node.value.id, {})
            if node.attr not in allowed and node.attr not in {"pi", "e"}:
                raise ValueError(f"unsafe_attribute:{node.attr}")
            if node.value.id not in {"np", "numpy", "math"}:
                raise ValueError("unsafe_attribute_receiver")
        if isinstance(node, ast.Call):
            target = node.func
            if isinstance(target, ast.Attribute) and isinstance(target.value, ast.Name):
                arities = MATH_ARITIES if target.value.id == "math" else NUMPY_ARITIES
                arity = arities.get(target.attr)
                valid = arity is not None and len(node.args) == arity
            else:
                valid = isinstance(target, ast.Name) and target.id in SAFE_BUILTINS
            if node.keywords or not valid:
                raise ValueError("unsafe_call")


def validate_program(program: str) -> ast.Module:
    """Check a bounded vector-expression language before executing either hook."""
    if not isinstance(program, str) or not program.strip() or len(program) > 16_000:
        raise ValueError("invalid_program_size")
    tree = ast.parse(program)
    if sum(1 for _ in ast.walk(tree)) > 600:
        raise ValueError("program_too_complex")
    seen = set()
    for function in tree.body:
        if isinstance(function, ast.Import) and not seen and all(
            (alias.name, alias.asname) in {("numpy", None), ("numpy", "np"), ("math", None)}
            for alias in function.names
        ):
            continue  # The compiler provides these namespaces directly.
        if not isinstance(function, ast.FunctionDef) or function.name not in HOOK_SPECS or function.name in seen:
            raise ValueError("expected_only_sisr_hooks_and_readonly_imports")
        args = function.args
        signature = HOOK_SPECS[function.name]
        if (tuple(arg.arg for arg in args.args) != signature or any(arg.annotation for arg in args.args)
                or args.posonlyargs or args.kwonlyargs or args.vararg or args.kwarg or args.defaults
                or function.returns or function.decorator_list or getattr(function, "type_params", [])
                or not isinstance(function.body[-1], ast.Return)):
            raise ValueError(f"invalid_hook_signature_or_body:{function.name}")
        body_stmts = list(function.body)
        if body_stmts and isinstance(body_stmts[0], ast.Expr) and isinstance(body_stmts[0].value, ast.Constant) and isinstance(body_stmts[0].value.value, str):
            body_stmts = body_stmts[1:]
        if not body_stmts or not isinstance(body_stmts[-1], ast.Return):
            raise ValueError(f"invalid_hook_signature_or_body:{function.name}")
        defined = set(signature)
        reserved = defined | {"np", "numpy", "math"} | SAFE_BUILTINS.keys()
        for instruction in body_stmts[:-1]:
            if not isinstance(instruction, ast.Assign) or len(instruction.targets) != 1:
                raise ValueError("expected_local_assignment")
            target = instruction.targets[0]
            if not isinstance(target, ast.Name) or target.id.startswith("_") or target.id in reserved:
                raise ValueError("unsafe_assignment_target")
            _check_expression(instruction.value, defined)
            defined.add(target.id)
        result = body_stmts[-1].value
        if result is None:
            raise ValueError("missing_hook_return")
        _check_expression(result, defined)
        function.body = body_stmts
        seen.add(function.name)
    if seen != HOOK_SPECS.keys():
        raise ValueError("missing_sisr_hook")
    tree.body = [node for node in tree.body if isinstance(node, ast.FunctionDef)]
    return tree


@lru_cache(maxsize=128)
def compile_program(program: str) -> dict[str, Callable[..., Any]]:
    namespace = {"__builtins__": SAFE_BUILTINS, "np": np, "numpy": np, "math": math}
    exec(compile(validate_program(program), "<quality-sisr>", "exec"), namespace)
    return {name: namespace[name] for name in HOOK_SPECS}


def parse_program(content: str) -> str:
    blocks = re.findall(r"```(?:python|py)?[ \t]*\r?\n([\s\S]*?)```", content, flags=re.IGNORECASE)
    for block in (*blocks, content):
        if all(re.search(rf"(?m)^def {name}\s*\(", block) for name in HOOK_SPECS):
            start = re.search(r"(?m)^(?:import\s+|def score_(?:ruin_nodes|recreate_action)\s*\()", block)
            return block[start.start():].strip() + "\n"
    raise ValueError("missing_program_in_model_reply")


@dataclass
class SolveResult:
    cost: float
    anchor: int | None
    routes: list[list[int]]
    work: int


@dataclass
class Candidate:
    program: str
    request: int
    costs: tuple[float, ...]
    anchors: tuple[int | None, ...]
    total: float

    @property
    def fingerprint(self) -> tuple:
        return self.anchors, tuple(round(cost, 8) for cost in self.costs)


def _case_solve(
    case: dict[str, Any], arrays: tuple, hooks: dict, iterations: int, seed: int,
    convention: str, *, capture: bool = False,
) -> SolveResult:
    with np.errstate(all="ignore"):
        routes, trace = run_cvrp_sisr_dual_v1(
            *arrays, hooks, template_options={"max_iterations": iterations, "seed": seed},
            capture_merge_sequence=capture,
        )
    if trace["iterations_completed"] != iterations:
        raise RuntimeError("sisr_iteration_budget_mismatch")
    check = _verify(case, routes, convention, None, "cvrp_sisr_dual")
    return SolveResult(check["tour_length"], trace.get("first_ruin_anchor"), routes, iterations)


def _smoke_program(program: str, evaluator: SuiteEvaluator, seed: int) -> None:
    hooks = compile_program(program)
    varied = dict.fromkeys(hooks, False)

    def checked(name, hook, *columns):
        before = tuple(column.tobytes() for column in columns)
        if any(column.flags.writeable for column in columns):
            raise ValueError("writable_hook_inputs")
        scores = np.asarray(hook(*columns))
        if scores.shape != columns[0].shape or scores.dtype.kind not in "iuf" or not np.isfinite(scores).all():
            raise ValueError("expected_finite_one_dimensional_scores")
        if any(column.tobytes() != original for column, original in zip(columns, before, strict=True)):
            raise ValueError("mutated_hook_inputs")
        varied[name] |= len(scores) > 1 and bool(np.any(scores != scores[0]))
        return scores

    wrappers = {name: (lambda *columns, name=name, hook=hook: checked(name, hook, *columns))
                for name, hook in hooks.items()}
    started = time.perf_counter()
    for index in evaluator.small_cases:
        _case_solve(evaluator.cases[index], evaluator.arrays[index], wrappers, 2, seed, evaluator.convention)
    if time.perf_counter() - started >= 2.0:
        raise ValueError("candidate_smoke_timeout")
    if not all(varied.values()):
        raise ValueError("constant_hook_scores")


_worker_cases: list[dict[str, Any]] = []
_worker_arrays: list[tuple] = []
_worker_convention = ""


def _init_workers(cases: list[dict[str, Any]], convention: str) -> None:
    global _worker_cases, _worker_arrays, _worker_convention
    _worker_cases = cases
    _worker_arrays = [prepare_instance_arrays(case, convention) for case in cases]
    _worker_convention = convention


def _worker_solve(task: tuple[int, str, int, int, bool]) -> SolveResult:
    index, program, iterations, seed, capture = task
    return _case_solve(
        _worker_cases[index], _worker_arrays[index], compile_program(program),
        iterations, seed, _worker_convention, capture=capture,
    )


class SuiteEvaluator:
    """Keep one process pool and one prepared copy of the registered suite per worker."""

    def __init__(self, suite_id: str, workers: int) -> None:
        self.suite = load_quality_suite(suite_id)
        self.cases = self.suite["instances"]
        self.convention = self.suite["distance_convention"]
        self.arrays = [prepare_instance_arrays(case, self.convention) for case in self.cases]
        self.schedule = sorted(range(len(self.cases)), key=lambda i: len(self.arrays[i][1]), reverse=True)
        self.small_cases = self.schedule[-2:]
        self.pool = None
        if workers > 1:
            self.pool = ProcessPoolExecutor(
                max_workers=workers, initializer=_init_workers, initargs=(self.cases, self.convention),
            )
        self.cache: dict[tuple, list[SolveResult]] = {}

    def __enter__(self) -> SuiteEvaluator:
        return self

    def __exit__(self, *exc: Any) -> None:
        if self.pool is not None:
            self.pool.shutdown()

    def solve(self, program: str, iterations: int, seed: int, *, capture: bool = False) -> list[SolveResult]:
        key = (program, iterations, seed, capture)
        if key not in self.cache:
            hooks = compile_program(program)
            if self.pool is None:
                results = [
                    _case_solve(self.cases[i], self.arrays[i], hooks, iterations, seed, self.convention, capture=capture)
                    for i in range(len(self.cases))
                ]
            else:
                tasks = [(i, program, iterations, seed, capture) for i in self.schedule]
                scheduled = dict(zip(self.schedule, self.pool.map(_worker_solve, tasks), strict=True))
                results = [scheduled[i] for i in range(len(self.cases))]
            self.cache[key] = results
        return self.cache[key]


def _diagnostic_rows(evaluator: SuiteEvaluator, results: Sequence[SolveResult]) -> list[dict[str, float]]:
    return [
        {"tour": result.cost, **compute_theorem_a_diagnostics(*arrays, result.routes)}
        for arrays, result in zip(evaluator.arrays, results, strict=True)
    ]


def _aggregate_diagnostics(rows: Sequence[dict[str, float]]) -> dict[str, float]:
    tour = math.fsum(row["tour"] for row in rows)
    bound = math.fsum(row["R_layer"] for row in rows)
    detour = math.fsum(row["total_detour_excess"] for row in rows)
    shell = math.fsum(row["total_shell_excess"] for row in rows)
    excess = detour + shell
    return {
        "total_tour": tour, "R_layer": bound, "gap_above_R_layer": tour - bound,
        "gap_above_R_layer_pct": 100 * (tour - bound) / bound if bound else 0.0,
        "detour_share_pct": 100 * detour / excess if excess else 0.0,
        "shell_share_pct": 100 * shell / excess if excess else 0.0,
    }


def theorem_feedback(program: str, evaluator: SuiteEvaluator, results: Sequence[SolveResult]) -> str:
    rows = _diagnostic_rows(evaluator, results)
    overall = _aggregate_diagnostics(rows)
    third = max(1, len(rows) // 3)
    detour = sorted(rows, key=lambda row: row["detour_share"], reverse=True)[:third]
    shell = sorted(rows, key=lambda row: row["shell_share"], reverse=True)[:third]
    tight = [row for case, row in zip(evaluator.cases, rows, strict=True) if case.get("capacity_level") == "tight"]
    unused = []
    for function in validate_program(program).body:
        used = {node.id for node in ast.walk(function) if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load)}
        unused.extend(arg for arg in HOOK_SPECS[function.name] if arg not in used)
    return (
        f"Theorem A Quantitative Lower-Bound Feedback: dev_24 tour={overall['total_tour']:.7g}; "
        f"R_layer={overall['R_layer']:.7g}; excess={overall['gap_above_R_layer']:.7g}; "
        f"detour={overall['detour_share_pct']:.4f}%, shell={overall['shell_share_pct']:.4f}%. "
        f"High detour ({_aggregate_diagnostics(detour)['detour_share_pct']:.2f}%): route_detour_norm, detour_delta_norm. "
        f"High shell ({_aggregate_diagnostics(shell)['shell_share_pct']:.2f}%): route_shell_excess, radius_ext_norm. "
        f"Tight capacity ({len(tight)} cases, excess={_aggregate_diagnostics(tight)['gap_above_R_layer']:.5g}): "
        "regret2_norm, route_load_after_frac. Adapt with iter_frac, stag_ratio. "
        f"Unused: {', '.join(unused) or 'none'}."
    )


def race_mechanisms(evaluator: SuiteEvaluator, iterations: int, seed: int) -> dict[str, Any]:
    from agent_skill_loop.interface_design.cvrp_l3b import L3B_TEMPLATE_KEY
    from agent_skill_loop.interface_design.cvrp_sisr import _cw_priority
    from agent_skill_loop.interface_design.planner import parse_hook_candidate
    from agent_skill_loop.interface_design.runtime import compile_hook_bundle
    from agent_skill_loop.interface_design.templates import apply_relocate_2opt

    l3b = get_template_spec(*L3B_TEMPLATE_KEY)
    l3_hooks = compile_hook_bundle(
        l3b.effective_hook_specs, parse_hook_candidate(*L3B_TEMPLATE_KEY, l3b.default_template_program),
    )
    cw = get_template_spec("cvrp_parallel_merge_static", "v1")
    scorecard = {}
    for mechanism in (cw.template_id, l3b.template_id, SISR_TEMPLATE_KEY[0]):
        started = time.perf_counter()
        if mechanism == SISR_TEMPLATE_KEY[0]:
            solved = evaluator.solve(CLASSIC_SISR_PROGRAM, iterations, seed)
        else:
            solved = []
            for case, arrays in zip(evaluator.cases, evaluator.arrays, strict=True):
                if mechanism == cw.template_id:
                    initial, _ = cw.runner(*arrays, _cw_priority, time_budget_ms=None)
                    routes, meta = apply_relocate_2opt(initial, *arrays, max_outer_passes=iterations)
                    work = meta["outer_passes"]
                else:
                    routes, meta = l3b.runner(*arrays, l3_hooks, time_budget_ms=None,
                                             template_options={"max_iters": iterations})
                    work = meta["iterations_completed"]
                cost = _verify(case, routes, evaluator.convention, None, mechanism)["tour_length"]
                solved.append(SolveResult(cost, None, routes, work))
        wall_ms = (time.perf_counter() - started) * 1000
        scorecard[mechanism] = {
            **_aggregate_diagnostics(_diagnostic_rows(evaluator, solved)),
            "wall_ms": wall_ms, "api_calls": 0, "format_fallbacks": 0,
            "work_cap_per_instance": iterations, "total_work_completed": sum(row.work for row in solved),
        }
    winner = min(scorecard, key=lambda name: (scorecard[name]["total_tour"], name != SISR_TEMPLATE_KEY[0], name))
    return {
        "suite": DEV_SUITE, "pilot_iterations": iterations, "scorecard": scorecard,
        "winner_by_pilot_tour": winner, "selected_mechanism": winner,
        "selection_rule": "zero_api_short_pilot_racing",
        "api_calls": 0, "inner_budget_fraction": 1.0,
    }


@dataclass
class WindowMonitor:
    window_size: int
    previous_best: float
    enabled: bool
    rows: list[dict[str, Any]] = field(default_factory=list)
    stagnant: int = 0
    restarted: bool = False
    new: int = 0
    duplicates: int = 0

    def observe(self, calls: int, best: float, result: str) -> str:
        self.new += result == "accepted"
        self.duplicates += result == "duplicate"
        if calls % self.window_size:
            return "continue"
        improvement = 100 * (self.previous_best - best) / self.previous_best if self.previous_best else 0.0
        self.stagnant = self.stagnant + 1 if improvement < 0.05 else 0
        action = "continue"
        if self.enabled and self.restarted and self.stagnant:
            action = "early_stop"
        elif self.enabled and self.stagnant >= 2 and not self.restarted:
            action = "directed_restart"
            self.restarted = True
            self.stagnant = 0
        self.rows.append({
            "window_index": len(self.rows) + 1, "api_calls": calls, "dev_best_total_tour": best,
            "improvement_vs_prev_window_pct": improvement, "valid_new_candidates": self.new,
            "duplicate_ratio": self.duplicates / (self.new + self.duplicates) if self.new + self.duplicates else 0.0,
            "action": action,
        })
        self.new = self.duplicates = 0
        self.previous_best = best
        return action


def _candidate_key(candidate: Candidate) -> tuple[float, int]:
    return candidate.total, candidate.request


def _portfolio_key(members: Sequence[Candidate]) -> tuple[float, tuple[int, ...]]:
    return float(np.min([member.costs for member in members], axis=0).sum()), tuple(
        member.request for member in members
    )


def _complementary(pool: Sequence[Candidate], size: int = PORTFOLIO_SIZE) -> list[Candidate]:
    ordered = sorted(pool, key=_candidate_key)
    return list(min(combinations(ordered, min(size, len(ordered))), key=_portfolio_key))


def _diversify(pool: Sequence[Candidate], incumbent: Candidate) -> list[Candidate]:
    selected = [incumbent]
    available = [candidate for candidate in pool if candidate is not incumbent]
    while available and len(selected) < POPULATION_SIZE:
        def distance(candidate):
            return min(sum(a != b for a, b in zip(candidate.anchors, elite.anchors, strict=True))
                       for elite in selected)

        candidate = min(available, key=lambda row: (-distance(row), *_candidate_key(row)))
        selected.append(candidate)
        available.remove(candidate)
    return selected


@dataclass
class SearchState:
    population: list[Candidate]
    archive: list[Candidate]
    portfolio: list[Candidate] = field(default_factory=list)
    short_reflection: str = ""
    long_reflection: str = ""
    reflection_parents: list[Candidate] = field(default_factory=list)

    @property
    def best(self) -> Candidate:
        return min(self.archive, key=_candidate_key)

    def add(self, candidate: Candidate, method: str, *, restarted: bool) -> None:
        self.archive.append(candidate)
        pool = [*self.population, candidate]
        if method == "eohs_sisr":
            # Retain coverage champions even if their standalone rank is low.
            pool = list({row.request: row for row in (*pool, *self.portfolio)}.values())
            self.portfolio = _complementary(pool)
            self.population = self.portfolio + [
                row for row in sorted(pool, key=_candidate_key) if row not in self.portfolio
            ][:POPULATION_SIZE - len(self.portfolio)]
        elif restarted:
            self.population = _diversify(pool, self.best)
        else:
            self.population = sorted(pool, key=_candidate_key)[:POPULATION_SIZE]


def _rank_sample(pool: Sequence[Candidate], rng: random.Random, count: int) -> list[Candidate]:
    available = sorted(pool, key=_candidate_key)
    weights = [1.0 / (len(available) + rank) for rank in range(1, len(available) + 1)]
    selected = []
    for _ in range(min(count, len(available))):
        index = rng.choices(range(len(available)), weights=weights, k=1)[0]
        selected.append(available.pop(index))
        weights.pop(index)
    return selected


def _prompt(
    method: str, state: SearchState, monitor: WindowMonitor, calls: int, seed: int, feedback: str,
) -> tuple[str, str, list[Candidate]]:
    rng = random.Random((seed << 16) + calls)
    return_clause = "Return both complete Python functions in one Python code block."
    parents = [state.best]
    context = ""
    if method in {"eoh_sisr", "eohs_sisr"}:
        operators = ("E1", "E2", "M1", "M2", "M3")
        operator = "I1" if calls <= POPULATION_SIZE else operators[(calls - POPULATION_SIZE - 1) % len(operators)]
        directive = EOH_DIRECTIVES[operator]
        if method == "eohs_sisr":
            if operator != "I1":
                parents = state.portfolio if operator.startswith("E") else [rng.choice(state.portfolio)]
            coverage = np.min([row.costs for row in state.portfolio], axis=0).round(6).tolist()
            context = f"Improve complementary set coverage. Current per-case best tours: {coverage}."
        elif operator != "I1":
            parents = _rank_sample(state.population, rng, 5 if operator.startswith("E") else 1)
    elif method == "reevo_sisr":
        step = (calls - 1) % 4
        if step == 0:
            state.reflection_parents = [state.best, max(state.population, key=_candidate_key)]
        if step == 3:
            parents = [state.best]
        else:
            parents = state.reflection_parents
        operator, directive = (
            ("reflect_short", "Compare the better and worse parents. Give one actionable performance insight."),
            ("crossover", "Combine the parents using the short-term comparison."),
            ("reflect_long", "Accumulate durable guidance from the short-term comparison and prior long-term guidance."),
            ("mutation", "Mutate the best program using the accumulated long-term guidance."),
        )[step]
        if operator.startswith("reflect"):
            return_clause = "Return one concise plain-text reflection."
        context = f"Short-term: {state.short_reflection}\nLong-term: {state.long_reflection}"
    else:
        operator = "mutation"
        if monitor.restarted:
            parents += _rank_sample([row for row in state.population if row != state.best], rng, 2)
            directive = "Directed structural restart: redesign the ruin and recreate priorities around a new mechanism."
        else:
            parents += _rank_sample([row for row in state.population if row != state.best], rng, 1)
            directive = "Mutate and tune the incumbent's priorities using elite development fitness."
        context = feedback
    parent_text = "\n".join(
        f"Parent request {parent.request}: dev total {parent.total:.8g}\n{parent.program}"
        for parent in parents
    )
    prompt = (
        f"CVRP dual-hook SISR v1. Operator {operator}. {directive}\n"
        "Prioritize ruin anchors and feasible recreate actions. Hook arguments are immutable 1D float64 "
        "vectors of dimensionless features. Return finite per-entry scores with higher values preferred. "
        "Preserve signatures. Use ONLY local variable assignments and one final return statement with "
        f"positional numpy or math calls (no if/for blocks, no keyword arguments like a_min=, no helper functions).\nNeutral starting program:\n{CLASSIC_SISR_PROGRAM}\n{parent_text}\n{context}\n{return_clause}"
    )
    return prompt, operator, parents


MOCK_PROGRAMS = (
    CLASSIC_SISR_PROGRAM,
    CLASSIC_SISR_PROGRAM.replace("return removal_saving_norm", "return radial_norm"),
    CLASSIC_SISR_PROGRAM.replace("return removal_saving_norm", "return -radial_norm"),
    CLASSIC_SISR_PROGRAM.replace("0.5 * regret2_norm", "2.5 * regret2_norm"),
    CLASSIC_SISR_PROGRAM.replace("return removal_saving_norm", "return route_load_frac - route_size_frac"),
)


def _mock_reply(method: str, operator: str, calls: int) -> str:
    if operator.startswith("reflect"):
        return "Retain the strongest demonstrated priorities and vary one mechanism at a time."
    if calls % 5 == 0:
        return "```python\n" + CLASSIC_SISR_PROGRAM.replace("return removal_saving_norm", "return open('bad')") + "```"
    if calls == 6:
        return CLASSIC_SISR_PROGRAM.replace("return removal_saving_norm", "return 2.0 * removal_saving_norm")
    if calls == 7:
        return "Reply truncated before code."
    if method.startswith("ours_"):
        index = 1 if calls == 2 else 0
    else:
        index = (calls - 1) % len(MOCK_PROGRAMS)
        if method == "reevo_sisr":
            index = (calls // 2) % len(MOCK_PROGRAMS)
    program = MOCK_PROGRAMS[index]
    return f"```python\n{program}```" if calls % 2 else program


def _live_reply(prompt: str, seed: int, key: str, usage: dict[str, Any]) -> str:
    payload = {
        "model": MODEL, "seed": seed, "temperature": 0.7, "max_tokens": 3072,
        "thinking": {"type": "disabled"},
        "messages": [{"role": "user", "content": prompt}],
    }
    status, body = http_post_with_deadline(
        ENDPOINT, {"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
        json.dumps(payload).encode("utf-8"), 90.0,
    )
    usage["status"] = status
    if status != 200:
        raise ProviderFailure("provider_http_status", status=status)
    response = json.loads(body)
    for field_name, name in (("prompt_tokens", "input_tokens"), ("completion_tokens", "output_tokens")):
        count = (response.get("usage") or {}).get(field_name)
        if type(count) is int and count >= 0:
            usage[name] = count
    content = response["choices"][0]["message"]["content"]
    if not isinstance(content, str) or not content.strip():
        raise ValueError("empty_provider_content")
    return content


def _measure_candidate(
    program: str, request: int, evaluator: SuiteEvaluator, iterations: int, seed: int,
) -> Candidate:
    solved = evaluator.solve(program, iterations, seed, capture=True)
    costs = tuple(result.cost for result in solved)
    return Candidate(program, request, costs, tuple(result.anchor for result in solved), math.fsum(costs))


def _candidate_record(candidate: Candidate) -> dict[str, Any]:
    return {
        "program": candidate.program, "request": candidate.request, "dev_total_tour": candidate.total,
        "first_ruin_anchor": candidate.anchors, "dev_tour_vector": candidate.costs,
    }


def run_evolution(
    method: str, seed: int, mode: str, output_dir: Path, *, request_cap: int = 100,
    dev_iters: int | None = None, window_size: int = 25, eval_workers: int = 4,
    pilot_iters: int = 60, evaluator: SuiteEvaluator | None = None,
) -> dict[str, Any]:
    """Evolve one isolated method/seed cell. All provider attempts require a ledger slot."""
    if method not in METHODS or mode not in {"mock", "live"}:
        raise ValueError("invalid_evolution_method_or_mode")
    iterations = (10 if mode == "mock" else 120) if dev_iters is None else dev_iters
    if min(request_cap, iterations, eval_workers, window_size, pilot_iters) < 1:
        raise ValueError("evolution_budgets_and_workers_must_be_positive")
    if evaluator is None:
        _warm_solver(True)
        with SuiteEvaluator(DEV_SUITE, eval_workers) as dev:
            return run_evolution(
                method, seed, mode, output_dir, request_cap=request_cap, dev_iters=iterations,
                window_size=window_size, eval_workers=eval_workers, pilot_iters=pilot_iters, evaluator=dev,
            )
    if evaluator.suite["suite_id"] != DEV_SUITE:
        raise ValueError("evolution_requires_dev_24")
    key = None
    if mode == "live":
        load_local_env()
        key = os.environ.get("PARATERA_API_KEY")
        if not key:
            raise ValueError("PARATERA_API_KEY_missing")
    output_dir.mkdir(parents=True, exist_ok=True)
    run_id = f"{method}_s{seed}"
    cell = output_dir / mode / run_id
    # An exclusive directory claim prevents duplicate dispatch against the same cell.
    cell.mkdir(parents=True, exist_ok=False)
    ledger = PersistentRequestBudget(cell / "requests.sqlite3", request_cap, run_id=run_id)
    racing = race_mechanisms(evaluator, pilot_iters, seed) if method == "ours_bilevel_racing" else None
    inner_method = "ours_math_sisr" if racing else method
    math_guided = inner_method == "ours_math_sisr"
    _smoke_program(CLASSIC_SISR_PROGRAM, evaluator, seed)
    neutral = _measure_candidate(CLASSIC_SISR_PROGRAM, 0, evaluator, iterations, seed)
    state = SearchState([neutral], [neutral], [neutral])
    monitor = WindowMonitor(window_size, neutral.total, math_guided)
    fingerprints = {neutral.fingerprint}
    known_programs = {CLASSIC_SISR_PROGRAM}
    feedback_by_request: dict[int, str] = {}
    events = []
    stopped = False
    started = time.perf_counter()
    while ledger.used < request_cap:
        next_call = ledger.used + 1
        incumbent = state.best
        feedback = ""
        if math_guided:
            if incumbent.request not in feedback_by_request:
                solved = evaluator.solve(incumbent.program, iterations, seed, capture=True)
                feedback_by_request[incumbent.request] = theorem_feedback(incumbent.program, evaluator, solved)
            feedback = feedback_by_request[incumbent.request]
        prompt, operator, parents = _prompt(inner_method, state, monitor, next_call, seed, feedback)
        slot = ledger.reserve(purpose=operator, problem=SISR_TEMPLATE_KEY[0], attempt=next_call, model=MODEL)
        if slot is None:
            raise RuntimeError(f"quality_request_reservation_denied:{ledger.denial_reason}")
        ledger.mark_sent(slot)
        attempt_started = time.perf_counter()
        usage: dict[str, Any] = {}
        event = {"api_call": slot.index, "operator": operator, "parents": [p.request for p in parents],
                 "directed_restart": monitor.restarted}
        if feedback:
            event["theorem_feedback"] = feedback
        ledger_state = "response"
        content = None
        try:
            content = _live_reply(prompt, seed * 1009 + slot.index, key, usage) if key else _mock_reply(inner_method, operator, slot.index)
            if operator.startswith("reflect"):
                reflection = content.strip()
                if not reflection or len(reflection) > 4000:
                    raise ValueError("invalid_reflection_length")
                if operator == "reflect_short":
                    state.short_reflection = reflection
                else:
                    state.long_reflection = reflection
                event.update(status="reflected", reflection=reflection)
            else:
                program = parse_program(content)
                if program in known_programs:
                    event.update(status="duplicate", duplicate_kind="source")
                else:
                    _smoke_program(program, evaluator, seed)
                    candidate = _measure_candidate(program, slot.index, evaluator, iterations, seed)
                    known_programs.add(program)
                    event.update(dev_total_tour=candidate.total, fingerprint=candidate.fingerprint)
                    if candidate.fingerprint in fingerprints:
                        event.update(status="duplicate", duplicate_kind="behavior")
                    else:
                        fingerprints.add(candidate.fingerprint)
                        state.add(candidate, inner_method, restarted=monitor.restarted)
                        event.update(status="accepted")
        except ProviderFailure as exc:
            ledger_state = "failed"
            usage.update(error_code=exc.error_code, status=exc.status)
            event.update(status="provider_error", error=exc.error_code)
        except OSError:
            ledger_state = "failed"
            usage.update(error_code="provider_io_error")
            event.update(status="provider_error", error="provider_io_error")
        except (ValueError, SyntaxError, KeyError, IndexError, TypeError, ArithmeticError) as exc:
            ledger_state = "unparsed" if content is None or str(exc) == "missing_program_in_model_reply" else "invalid"
            usage.update(error_code=str(exc) if isinstance(exc, ValueError) else type(exc).__name__)
            event.update(status="invalid", error=usage["error_code"])
        finally:
            ledger.finish(slot, ledger_state, elapsed_seconds=time.perf_counter() - attempt_started, **usage)
        events.append(event)
        action = monitor.observe(slot.index, state.best.total, event["status"])
        if action == "directed_restart":
            state.population = _diversify(state.archive, state.best)
        elif action == "early_stop":
            stopped = slot.index < request_cap
            break

    elites = sorted(state.archive, key=_candidate_key)[:5]
    portfolio = [row.program for row in state.portfolio] if method == "eohs_sisr" else []
    complete = method != "eohs_sisr" or len(portfolio) == PORTFOLIO_SIZE
    frozen = ({"kind": "single", "program": state.best.program} if method != "eohs_sisr" else
              {"kind": "portfolio", "programs": portfolio} if complete else None)
    report = {
        "schema_version": "cvrp-quality-evolution/v1", "status": "complete" if complete else "insufficient_portfolio",
        "method": method, "seed": seed, "mode": mode, "template": list(SISR_TEMPLATE_KEY), "model": MODEL,
        "dev_suite": DEV_SUITE, "dev_manifest_hash": evaluator.suite["data_manifest_hash"],
        "dev_iterations": iterations, "eval_workers": eval_workers, "request_cap": request_cap,
        "api_calls_used": ledger.used, "live_api_calls": ledger.used if mode == "live" else 0,
        "request_ledger": ledger.summary(), "early_stopped": stopped, "windows": monitor.rows,
        "window_size": window_size, "racing": racing, "starting_program": CLASSIC_SISR_PROGRAM,
        "incumbent": _candidate_record(state.best), "dev_elites": [_candidate_record(row) for row in elites],
        "portfolio_members": [_candidate_record(row) for row in state.portfolio] if portfolio else [],
        "frozen_portfolio": portfolio if complete and portfolio else None, "frozen_solver": frozen,
        "events": events, "evolution_wall_ms": (time.perf_counter() - started) * 1000,
    }
    write_quality_report(cell / "evolution.json", report)
    return report


def _selection_options(run: dict[str, Any]) -> list[tuple[str, ...]]:
    rows = {entry["program"]: entry for entry in (*run["dev_elites"], run["incumbent"])}
    if run["method"] != "eohs_sisr":
        return [(program,) for program in rows]

    incumbent = tuple(run["frozen_portfolio"])
    rows.update({entry["program"]: entry for entry in run["portfolio_members"]})
    ranked = sorted(rows, key=lambda program: (rows[program]["dev_total_tour"], rows[program]["request"]))
    candidates = sorted(
        combinations(ranked, PORTFOLIO_SIZE),
        key=lambda members: (
            float(np.min([rows[program]["dev_tour_vector"] for program in members], axis=0).sum()),
            tuple(rows[program]["request"] for program in members),
        ),
    )[:5]
    return list(dict.fromkeys([incumbent, *candidates]))


def select_runs(
    runs: Sequence[dict[str, Any]], output_dir: Path, *, select_iters: int, workers: int = 4,
) -> dict[str, Any]:
    """Choose one frozen solver per completed cell using only the selection suite."""
    if not runs or select_iters < 1 or workers < 1:
        raise ValueError("selection_requires_completed_runs_and_positive_work")
    roster: dict[str, Any] = {}
    cells = {}
    modes = {run["mode"] for run in runs}
    if len(modes) != 1:
        raise ValueError("selection_requires_one_run_mode")
    for run in runs:
        if (run["schema_version"] != "cvrp-quality-evolution/v1" or run["status"] != "complete"
                or run["dev_suite"] != DEV_SUITE or run["template"] != list(SISR_TEMPLATE_KEY)
                or run["method"] not in METHODS):
            raise ValueError("selection_requires_completed_dev_24_sisr_runs")
        cell = f"{run['method']}_s{run['seed']}"
        if cell in cells:
            raise ValueError(f"duplicate_selection_cell:{cell}")
        cells[cell] = run
    selected = {}
    _warm_solver(True)
    with SuiteEvaluator(SELECT_SUITE, workers) as evaluator:
        for cell, run in cells.items():
            measured = []
            for programs in _selection_options(run):
                budgets = split_iterations(select_iters, len(programs))
                vectors = [
                    [result.cost for result in evaluator.solve(program, count, run["seed"])]
                    for program, count in zip(programs, budgets, strict=True)
                ]
                measured.append({
                    "selection_total_tour": float(np.min(vectors, axis=0).sum()),
                    "member_iteration_budgets": list(budgets),
                    "solver": ({"kind": "single", "program": programs[0]} if len(programs) == 1
                               else {"kind": "portfolio", "programs": list(programs)}),
                })
            winner = min(range(len(measured)), key=lambda index: measured[index]["selection_total_tour"])
            roster[cell] = measured[winner]["solver"]
            selected[cell] = {"winner_index": winner, "candidates": measured}
        report = {
            "schema_version": "cvrp-quality-selection/v1", "mode": next(iter(modes)), "suite": SELECT_SUITE,
            "data_manifest_hash": evaluator.suite["data_manifest_hash"], "selection_iterations": select_iters,
            "n_instances": len(evaluator.cases), "api_calls": 0, "cells": selected,
        }
    write_quality_report(output_dir / "selection.json", report)
    write_quality_report(output_dir / "solvers.json", roster)
    return report


def build_mux_manifest(output_dir: Path, *, eval_workers: int = 4) -> dict[str, Any]:
    if eval_workers < 1:
        raise ValueError("evolution_workers_must_be_positive")
    return {"panes": [
        {
            "id": f"{method}_s{seed}", "cwd": str(REPO),
            "command": [
                sys.executable, str(REPO / "tools" / "run_quality_evolution.py"), "--mode", "live",
                "--method", method, "--seed", str(seed), "--request-cap", "100",
                "--eval-workers", str(eval_workers), "--output-dir", str(output_dir.resolve()),
            ],
        }
        for seed in SEEDS for method in METHODS
    ]}


def main(argv: Sequence[str] | None = None) -> int:
    arguments = list(sys.argv[1:] if argv is None else argv)
    action = arguments.pop(0) if arguments and arguments[0] in {"select", "write-mux-manifest"} else "evolve"
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--eval-workers", type=int)
    if action == "write-mux-manifest":
        parser.add_argument("--output", type=Path, required=True)
        args = parser.parse_args(arguments)
        write_quality_report(args.output, build_mux_manifest(args.output_dir, eval_workers=(
            4 if args.eval_workers is None else args.eval_workers
        )))
        return 0
    parser.add_argument("--mode", choices=("mock", "live"), default="mock")
    parser.add_argument("--select-iters", type=int)
    if action == "select":
        parser.add_argument("--runs", type=Path, nargs="+")
        args = parser.parse_args(arguments)
        paths = args.runs or sorted((args.output_dir / args.mode).glob("*/evolution.json"))
        runs = [json.loads(path.read_text(encoding="utf-8")) for path in paths]
        if any(run["mode"] != args.mode for run in runs):
            parser.error("run mode differs from --mode")
        select_runs(
            runs, args.output_dir, select_iters=(10 if args.mode == "mock" else 250)
            if args.select_iters is None else args.select_iters,
            workers=4 if args.eval_workers is None else args.eval_workers,
        )
        return 0
    parser.add_argument("--method", choices=METHODS)
    parser.add_argument("--seed", type=int, default=SEEDS[0])
    parser.add_argument("--request-cap", type=int, help="Maximum provider attempts per cell, including failures.")
    parser.add_argument("--dev-iters", type=int)
    parser.add_argument("--pilot-iters", type=int)
    parser.add_argument("--window-size", type=int)
    parser.add_argument("--select-after", action="store_true")
    parser.add_argument("--smoke", action="store_true")
    args = parser.parse_args(arguments)
    if args.smoke and args.mode != "mock":
        parser.error("--smoke requires --mode mock")
    if not args.smoke and args.method is None:
        parser.error("--method is required unless running the mock smoke matrix")
    workers = (1 if args.smoke else 4) if args.eval_workers is None else args.eval_workers
    cap = (15 if args.smoke else 100) if args.request_cap is None else args.request_cap
    dev_iters = (1 if args.smoke else 10 if args.mode == "mock" else 120) if args.dev_iters is None else args.dev_iters
    pilot_iters = (1 if args.smoke else 60) if args.pilot_iters is None else args.pilot_iters
    window = (2 if args.smoke else 25) if args.window_size is None else args.window_size
    if min(workers, cap, dev_iters, pilot_iters, window) < 1:
        parser.error("budgets and workers must be positive")
    started = time.perf_counter()
    _warm_solver(True)
    with SuiteEvaluator(DEV_SUITE, workers) as evaluator:
        runs = [
            run_evolution(
                method, args.seed, args.mode, args.output_dir, request_cap=cap, dev_iters=dev_iters,
                window_size=window, eval_workers=workers, pilot_iters=pilot_iters, evaluator=evaluator,
            )
            for method in ((args.method,) if args.method else METHODS)
        ]
    if args.select_after:
        select_runs(
            runs, args.output_dir, select_iters=(10 if args.mode == "mock" else 250)
            if args.select_iters is None else args.select_iters, workers=workers,
        )
    print(json.dumps({
        "mode": args.mode, "dev_iterations": dev_iters, "wall_seconds": round(time.perf_counter() - started, 3),
        "runs": [
            {key: run[key] for key in ("method", "seed", "status", "api_calls_used", "live_api_calls", "early_stopped")}
            for run in runs
        ],
    }, indent=2))
    return int(any(run["status"] != "complete" for run in runs))


if __name__ == "__main__":
    raise SystemExit(main())
