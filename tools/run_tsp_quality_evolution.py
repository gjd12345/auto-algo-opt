"""Matched-budget, same-engine TSP quality evolution with shared mechanisms A & B.

Shared Mechanism A: Reference-free Theorem B (1-Tree / Held-Karp dual edge excess)
quantitative diagnostic feedback across spatial regimes.
Shared Mechanism B: Zero-API outer short-pilot racing across TSP solving structures
plus windowed stagnation monitoring and directed structural restart.
"""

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
from concurrent.futures import ThreadPoolExecutor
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
from agent_skill_loop.cvrp_workbench.tsp_obp import (
    compute_tsp_distance_matrix,
    solve_tsp_nn_2opt,
    verify_tsp_solution,
)
from agent_skill_loop.interface_design.contracts import sha256_text
from agent_skill_loop.interface_design.templates import get_template_spec
from agent_skill_loop.interface_design.tsp_quality import (
    CLASSIC_TSP_GLS_PROGRAM,
    TSP_QUALITY_TEMPLATE_KEY,
    run_tsp_gls_ils_dual_v1,
)
from agent_skill_loop.interface_design.tsp_templates import (
    TSP_GUIDED_INSERTION_KNN,
    _FARTHEST_BASELINE,
    run_tsp_guided_insertion_knn_2opt_v2,
)
from agent_skill_loop.request_budget import PersistentRequestBudget
from research_agent.contracts import atomic_write_text
from tools.eval_tsp_quality import load_tsp_quality_suite
from tools.run_quality_evolution import (
    ENDPOINT,
    EOH_DIRECTIVES,
    MATH_ARITIES,
    MODEL,
    NUMPY_ARITIES,
    POPULATION_SIZE,
    PORTFOLIO_SIZE,
    SAFE_BUILTINS,
    SAFE_EXPRESSIONS,
    SEEDS,
    WindowMonitor,
    _check_expression,
)

DEV_SUITE = "tsp_m31_dev_36"
SELECT_SUITE = "tsp_m31_select_36"
METHODS = (
    "eoh_tsp",
    "eohs_tsp",
    "reevo_tsp",
    "ours_no_math_tsp",
    "ours_math_tsp",
    "ours_bilevel_racing_tsp",
)
HOOK_SPEC = get_template_spec(*TSP_QUALITY_TEMPLATE_KEY).effective_hook_specs[0]
HOOK_NAME = HOOK_SPEC.name
HOOK_SIG = HOOK_SPEC.signature


def validate_tsp_program(program: str) -> ast.Module:
    if not isinstance(program, str) or not program.strip() or len(program) > 12_000:
        raise ValueError("invalid_program_size")
    tree = ast.parse(program)
    if sum(1 for _ in ast.walk(tree)) > 450:
        raise ValueError("program_too_complex")
    seen = False
    for node in tree.body:
        if isinstance(node, ast.Import) and not seen and all(
            (a.name, a.asname) in {("numpy", None), ("numpy", "np"), ("math", None)}
            for a in node.names
        ):
            continue
        if not isinstance(node, ast.FunctionDef) or node.name != HOOK_NAME or seen:
            raise ValueError("expected_only_tsp_edge_hook")
        args = node.args
        if (
            tuple(a.arg for a in args.args) != HOOK_SIG
            or any(a.annotation for a in args.args)
            or args.posonlyargs or args.kwonlyargs or args.vararg or args.kwarg or args.defaults
            or node.returns or node.decorator_list or getattr(node, "type_params", [])
            or not node.body or not isinstance(node.body[-1], ast.Return)
        ):
            raise ValueError("invalid_tsp_hook_signature_or_body")
        body_stmts = list(node.body)
        if body_stmts and isinstance(body_stmts[0], ast.Expr) and isinstance(body_stmts[0].value, ast.Constant) and isinstance(body_stmts[0].value.value, str):
            body_stmts = body_stmts[1:]
        if not body_stmts or not isinstance(body_stmts[-1], ast.Return):
            raise ValueError("invalid_tsp_hook_signature_or_body")
        defined = set(HOOK_SIG)
        reserved = defined | {"np", "numpy", "math"} | SAFE_BUILTINS.keys()
        for stmt in body_stmts[:-1]:
            if not isinstance(stmt, ast.Assign) or len(stmt.targets) != 1:
                raise ValueError("expected_local_assignment")
            target = stmt.targets[0]
            if not isinstance(target, ast.Name) or target.id.startswith("_") or target.id in reserved:
                raise ValueError("unsafe_assignment_target")
            _check_expression(stmt.value, defined)
            defined.add(target.id)
        if body_stmts[-1].value is None:
            raise ValueError("missing_hook_return")
        _check_expression(body_stmts[-1].value, defined)
        node.body = body_stmts
        seen = True
    if not seen:
        raise ValueError("missing_tsp_hook")
    tree.body = [n for n in tree.body if isinstance(n, ast.FunctionDef)]
    return tree


@lru_cache(maxsize=128)
def compile_tsp_program(program: str) -> Callable[..., Any]:
    ns: dict[str, Any] = {"__builtins__": SAFE_BUILTINS, "np": np, "numpy": np, "math": math}
    exec(compile(validate_tsp_program(program), "<quality-tsp>", "exec"), ns)
    return ns[HOOK_NAME]


def parse_tsp_program(content: str) -> str:
    blocks = re.findall(r"```(?:python|py)?[ \t]*\r?\n([\s\S]*?)```", content, flags=re.IGNORECASE)
    for block in (*blocks, content):
        if re.search(rf"(?m)^def {HOOK_NAME}\s*\(", block):
            start = re.search(rf"(?m)^(?:import\s+|def {HOOK_NAME}\s*\()", block)
            return block[start.start():].strip() + "\n"
    raise ValueError("missing_tsp_program_in_reply")


@dataclass
class TspCandidate:
    program: str
    request: int
    costs: tuple[float, ...]
    first_actions: tuple[tuple[int, int] | None, ...]
    total: float
    diagnostics: tuple[dict[str, Any], ...] = ()

    @property
    def fingerprint(self) -> tuple[Any, ...]:
        return self.first_actions, tuple(round(c, 4) for c in self.costs)


def _cand_key(c: TspCandidate) -> tuple[float, int]:
    return c.total, c.request


def _split_budget(total: int, members: int) -> tuple[int, ...]:
    base, rem = divmod(total, members)
    return tuple(base + (1 if i < rem else 0) for i in range(members))


class TspSuiteEvaluator:
    def __init__(self, suite_id: str, workers: int = 4) -> None:
        self.suite = load_tsp_quality_suite(suite_id)
        self.cases = self.suite["instances"]
        self.convention = self.suite["distance_convention"]
        self.dmats = [
            compute_tsp_distance_matrix(inst["coordinates"], distance_convention=self.convention)
            for inst in self.cases
        ]
        self.workers = max(1, workers)
        sizes = sorted(range(len(self.cases)), key=lambda i: len(self.cases[i]["coordinates"]))
        self.small_cases = sizes[:2]
        # Warm Numba kernels once
        hook = compile_tsp_program(CLASSIC_TSP_GLS_PROGRAM)
        run_tsp_gls_ils_dual_v1(self.dmats[self.small_cases[0]], hook, template_options={"max_iterations": 2, "seed": 1})

    def solve(self, program: str, iterations: int, seed: int, *, capture: bool = False) -> list[tuple[float, tuple[int, int] | None, dict[str, Any]]]:
        hook = compile_tsp_program(program)

        def _one(idx: int) -> tuple[float, tuple[int, int] | None, dict[str, Any]]:
            dmat = self.dmats[idx]
            with np.errstate(all="ignore"):
                tour, meta = run_tsp_gls_ils_dual_v1(
                    dmat,
                    hook,
                    template_options={"max_iterations": iterations, "seed": seed, "use_numba": True},
                    capture_merge_sequence=capture,
                )
            ver = verify_tsp_solution(self.cases[idx], tour, distance_convention=self.convention, expected_matrix=dmat)
            if not ver["valid"]:
                raise ValueError(f"invalid_tsp_tour:{self.cases[idx]['instance_id']}:{ver['error_code']}")
            fa = meta.get("first_action")
            fa_t = (int(fa[0]), int(fa[1])) if isinstance(fa, (list, tuple)) and len(fa) == 2 else None
            return float(ver["tour_length"]), fa_t, dict(meta["diagnostics"])

        if self.workers == 1:
            return [_one(i) for i in range(len(self.cases))]
        with ThreadPoolExecutor(max_workers=self.workers) as pool:
            return list(pool.map(_one, range(len(self.cases))))

    def smoke(self, program: str, seed: int) -> None:
        hook = compile_tsp_program(program)
        varied = False

        def checked(*cols):
            nonlocal varied
            before = tuple(c.tobytes() for c in cols)
            if any(c.flags.writeable for c in cols):
                raise ValueError("writable_tsp_hook_inputs")
            scores = np.asarray(hook(*cols))
            if scores.shape != cols[0].shape or scores.dtype.kind not in "iuf" or not np.isfinite(scores).all():
                raise ValueError("invalid_tsp_hook_output")
            if any(c.tobytes() != b for c, b in zip(cols, before, strict=True)):
                raise ValueError("mutated_tsp_hook_inputs")
            varied = varied or (len(scores) > 1 and bool(np.any(scores != scores[0])))
            return scores

        t0 = time.perf_counter()
        for idx in self.small_cases:
            run_tsp_gls_ils_dual_v1(self.dmats[idx], checked, template_options={"max_iterations": 2, "seed": seed})
        if time.perf_counter() - t0 >= 4.0:
            raise ValueError("tsp_candidate_smoke_timeout")
        if not varied:
            raise ValueError("constant_tsp_hook_scores")


def race_tsp_mechanisms(evaluator: TspSuiteEvaluator, pilot_iters: int, seed: int) -> dict[str, Any]:
    """Zero-API outer short-pilot racing across 3 TSP solving structures."""
    scorecard: dict[str, Any] = {}
    # 1. NN + 2-opt
    t0 = time.perf_counter()
    nn2_costs = []
    for inst, dmat in zip(evaluator.cases, evaluator.dmats, strict=True):
        tour, _ = solve_tsp_nn_2opt(dmat, time_budget_ms=None)
        nn2_costs.append(float(verify_tsp_solution(inst, tour, distance_convention=evaluator.convention, expected_matrix=dmat)["tour_length"]))
    scorecard["tsp_nn_2opt"] = {"total_tour": math.fsum(nn2_costs), "wall_ms": (time.perf_counter() - t0) * 1000.0, "api_calls": 0, "format_fallbacks": 0}

    # 2. Guided insertion k-NN + 2-opt
    t0 = time.perf_counter()
    ns: dict[str, Any] = {"np": np}
    exec(_FARTHEST_BASELINE, ns)
    ins_hook = ns["score_insertion"]
    ins_costs = []
    for inst, dmat in zip(evaluator.cases, evaluator.dmats, strict=True):
        tour, _ = run_tsp_guided_insertion_knn_2opt_v2(dmat, ins_hook, time_budget_ms=None)
        ins_costs.append(float(verify_tsp_solution(inst, tour, distance_convention=evaluator.convention, expected_matrix=dmat)["tour_length"]))
    scorecard[TSP_GUIDED_INSERTION_KNN] = {"total_tour": math.fsum(ins_costs), "wall_ms": (time.perf_counter() - t0) * 1000.0, "api_calls": 0, "format_fallbacks": 0}

    # 3. GLS + ILS dual (neutral classic seed at pilot_iters)
    t0 = time.perf_counter()
    gls_res = evaluator.solve(CLASSIC_TSP_GLS_PROGRAM, pilot_iters, seed)
    scorecard[TSP_QUALITY_TEMPLATE_KEY[0]] = {
        "total_tour": math.fsum(r[0] for r in gls_res),
        "wall_ms": (time.perf_counter() - t0) * 1000.0,
        "api_calls": 0,
        "format_fallbacks": 0,
        "pilot_iterations": pilot_iters,
    }
    winner = min(scorecard, key=lambda k: (scorecard[k]["total_tour"], k != TSP_QUALITY_TEMPLATE_KEY[0], k))
    return {
        "suite": DEV_SUITE,
        "pilot_iterations": pilot_iters,
        "scorecard": scorecard,
        "winner_by_pilot_tour": winner,
        "selected_mechanism": winner,
        "selection_rule": "zero_api_short_pilot_racing",
        "api_calls": 0,
        "format_fallbacks": 0,
    }


def theorem_b_feedback(program: str, evaluator: TspSuiteEvaluator, cand: TspCandidate) -> str:
    """Compact reference-free Theorem B diagnostic feedback (<= 750 chars)."""
    gaps = [d["gap_above_1T_pct"] for d in cand.diagnostics if d.get("gap_above_1T_pct") is not None]
    deltas = [d["sum_delta_e_norm"] for d in cand.diagnostics]
    fracs = [d["fraction_nonzero_delta_edges"] for d in cand.diagnostics]
    by_dist: dict[str, list[float]] = {}
    for inst, d in zip(evaluator.cases, cand.diagnostics, strict=True):
        raw_dist = inst.get("distribution")
        if raw_dist:
            dist_name = str(raw_dist)
        else:
            cell_parts = str(inst.get("cell", "all")).split("_")
            dist_name = cell_parts[-2] if len(cell_parts) >= 2 else cell_parts[0]
        if d.get("gap_above_1T_pct") is not None:
            by_dist.setdefault(dist_name, []).append(float(d["gap_above_1T_pct"]))
    dist_str = ", ".join(f"{k}:{np.mean(v):.2f}%" for k, v in sorted(by_dist.items()))
    used = {n.id for n in ast.walk(ast.parse(program)) if isinstance(n, ast.Name)} & set(HOOK_SIG)
    unused = [a for a in HOOK_SIG if a not in used]
    text = (
        f"Theorem B 1-Tree Dual Diagnostics (dev_36): total={cand.total:.1f}, "
        f"mean gap above L_1T={np.mean(gaps):.2f}% ({dist_str}), "
        f"mean sum(delta_e/sigma)={np.mean(deltas):.2f}, nonzero-delta edge share={100*np.mean(fracs):.1f}%. "
        f"Mathematical guidance: L(H)-L_1T >= sum delta_e >= 0; edges with high delta_norm AND high rank_u_norm/rank_v_norm "
        f"are forced-inclusion bottlenecks escaping 2-opt/Or-opt traps, while excessive static delta_norm weight over-penalizes "
        f"necessary clustered/grid bridges; modulate delta_norm with penalty_norm, iter_frac, stag_ratio. "
        f"Unused args: {', '.join(unused) if unused else 'none'}."
    )
    return text[:780]


@dataclass
class TspSearchState:
    population: list[TspCandidate]
    archive: list[TspCandidate]
    portfolio: list[TspCandidate] = field(default_factory=list)
    short_reflection: str = ""
    long_reflection: str = ""
    reflection_parents: list[TspCandidate] = field(default_factory=list)

    @property
    def best(self) -> TspCandidate:
        return min(self.archive, key=_cand_key)

    def add(self, cand: TspCandidate, method: str, *, restarted: bool) -> None:
        self.archive.append(cand)
        pool = [*self.population, cand]
        if method == "eohs_tsp":
            pool = list({r.request: r for r in (*pool, *self.portfolio)}.values())
            ordered = sorted(pool, key=_cand_key)
            k = min(PORTFOLIO_SIZE, len(ordered))
            self.portfolio = list(
                min(combinations(ordered, k), key=lambda m: (float(np.min([x.costs for x in m], axis=0).sum()), tuple(x.request for x in m)))
            )
            self.population = self.portfolio + [r for r in ordered if r not in self.portfolio][: POPULATION_SIZE - len(self.portfolio)]
        elif restarted:
            sel = [self.best]
            rem = [c for c in pool if c is not self.best]
            while rem and len(sel) < POPULATION_SIZE:
                nxt = min(rem, key=lambda c: (-min(sum(a != b for a, b in zip(c.first_actions, e.first_actions)) for e in sel), *_cand_key(c)))
                sel.append(nxt)
                rem.remove(nxt)
            self.population = sel
        else:
            self.population = sorted(pool, key=_cand_key)[:POPULATION_SIZE]


def _tsp_prompt(method: str, state: TspSearchState, monitor: WindowMonitor, calls: int, seed: int, feedback: str) -> tuple[str, str, list[TspCandidate]]:
    rng = random.Random((seed << 16) + calls)
    return_clause = "Return the complete Python function `score_penalize_edges` in one Python code block."
    parents = [state.best]
    context = ""
    if method in {"eoh_tsp", "eohs_tsp"}:
        ops = ("E1", "E2", "M1", "M2", "M3")
        operator = "I1" if calls <= POPULATION_SIZE else ops[(calls - POPULATION_SIZE - 1) % len(ops)]
        directive = EOH_DIRECTIVES[operator]
        if method == "eohs_tsp":
            if operator != "I1":
                parents = state.portfolio if operator.startswith("E") else [rng.choice(state.portfolio)]
            cov = np.min([r.costs for r in state.portfolio], axis=0).round(1).tolist()[:12]
            context = f"Improve complementary set coverage across distributions. Sample best per-case tours: {cov}."
        elif operator != "I1":
            avail = sorted(state.population, key=_cand_key)
            k = min(4 if operator.startswith("E") else 1, len(avail))
            weights = [1.0 / (len(avail) + i + 1) for i in range(len(avail))]
            parents = []
            for _ in range(k):
                idx = rng.choices(range(len(avail)), weights=weights, k=1)[0]
                parents.append(avail.pop(idx))
                weights.pop(idx)
    elif method == "reevo_tsp":
        step = (calls - 1) % 4
        if step == 0:
            state.reflection_parents = [state.best, max(state.population, key=_cand_key)]
        parents = [state.best] if step == 3 else state.reflection_parents
        operator, directive = (
            ("reflect_short", "Compare the better and worse TSP edge-scoring rules. Give one concise actionable insight."),
            ("crossover", "Combine the parents using the short-term reflection."),
            ("reflect_long", "Accumulate durable guidance from short-term and prior long-term reflections."),
            ("mutation", "Mutate the best TSP edge-scoring rule using the accumulated long-term guidance."),
        )[step]
        if operator.startswith("reflect"):
            return_clause = "Return one concise plain-text reflection."
        context = f"Short-term: {state.short_reflection}\nLong-term: {state.long_reflection}"
    else:
        operator = "mutation"
        others = [r for r in state.population if r is not state.best]
        if others:
            parents += rng.sample(others, min(2 if monitor.restarted else 1, len(others)))
        directive = (
            "Directed structural restart: redesign `score_penalize_edges` around a substantially new nonlinear interaction of edge length, 1-tree dual excess, neighbor ranks, and search progress."
            if monitor.restarted
            else "Mutate and refine `score_penalize_edges` to lower development total tour length."
        )
        context = feedback

    parent_text = "\n".join(f"Parent req {p.request}: dev_36 total={p.total:.2f}\n{p.program}" for p in parents)
    prompt = (
        f"TSP k-NN GLS+ILS v1. Operator {operator}. {directive}\n"
        f"Signature: def {HOOK_NAME}({', '.join(HOOK_SIG)}):\n"
        "All inputs are immutable 1D float64 vectors of dimensionless per-edge features (higher score = penalize/break earlier). "
        "Use ONLY local variable assignments and one final return statement with positional numpy/math calls (no if/for blocks, no keyword arguments like a_min=, no helper functions, no loops/random/I/O).\n"
        f"Neutral starting program:\n{CLASSIC_TSP_GLS_PROGRAM}\n{parent_text}\n{context}\n{return_clause}"
    )
    return prompt, operator, parents


MOCK_TSP_PROGRAMS = (
    CLASSIC_TSP_GLS_PROGRAM,
    f"def {HOOK_NAME}({', '.join(HOOK_SIG)}):\n    return (edge_len_norm + 0.35 * delta_norm) / (1.0 + penalty_norm)\n",
    f"def {HOOK_NAME}({', '.join(HOOK_SIG)}):\n    return (edge_len_norm + 0.25 * delta_norm * (1.0 - 0.5 * iter_frac) + 0.2 * (rank_u_norm + rank_v_norm)) / (1.0 + 1.5 * penalty_norm)\n",
    f"def {HOOK_NAME}({', '.join(HOOK_SIG)}):\n    return edge_len_norm * (1.0 + 0.4 * stag_ratio * delta_norm) * (1.0 - penalty_norm)\n",
)


def _mock_tsp_reply(method: str, operator: str, calls: int) -> str:
    if operator.startswith("reflect"):
        return "Modulate 1-tree delta_norm softly with neighbor ranks and penalty decay."
    if calls % 5 == 0:
        return f"```python\ndef {HOOK_NAME}({', '.join(HOOK_SIG)}):\n    return open('bad')\n```"
    if method.startswith("ours_"):
        prog = MOCK_TSP_PROGRAMS[2 if calls == 2 else 0]
    else:
        prog = MOCK_TSP_PROGRAMS[(calls - 1) % len(MOCK_TSP_PROGRAMS)]
    return f"```python\n{prog}```"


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
    resp = json.loads(body)
    for src, dst in (("prompt_tokens", "input_tokens"), ("completion_tokens", "output_tokens")):
        val = (resp.get("usage") or {}).get(src)
        if type(val) is int and val >= 0:
            usage[dst] = val
    content = resp["choices"][0]["message"]["content"]
    if not isinstance(content, str) or not content.strip():
        raise ValueError("empty_provider_content")
    return content


def _measure(program: str, req: int, evaluator: TspSuiteEvaluator, iters: int, seed: int) -> TspCandidate:
    solved = evaluator.solve(program, iters, seed, capture=True)
    costs = tuple(r[0] for r in solved)
    actions = tuple(r[1] for r in solved)
    diags = tuple(r[2] for r in solved)
    return TspCandidate(program, req, costs, actions, math.fsum(costs), diags)


def run_tsp_evolution(
    method: str, seed: int, mode: str, output_dir: Path, *,
    request_cap: int = 60, dev_iters: int = 60, window_size: int = 15,
    eval_workers: int = 4, pilot_iters: int = 25, evaluator: TspSuiteEvaluator | None = None,
) -> dict[str, Any]:
    if method not in METHODS or mode not in {"mock", "live"}:
        raise ValueError("invalid_tsp_method_or_mode")
    ev = evaluator or TspSuiteEvaluator(DEV_SUITE, eval_workers)
    key = None
    if mode == "live":
        load_local_env()
        key = os.environ.get("PARATERA_API_KEY")
        if not key:
            raise ValueError("PARATERA_API_KEY_missing")
    output_dir.mkdir(parents=True, exist_ok=True)
    run_id = f"{method}_s{seed}"
    cell = output_dir / mode / run_id
    cell.mkdir(parents=True, exist_ok=False)
    ledger = PersistentRequestBudget(cell / "requests.sqlite3", request_cap, run_id=run_id)
    racing = race_tsp_mechanisms(ev, pilot_iters, seed) if method == "ours_bilevel_racing_tsp" else None
    inner_method = "ours_math_tsp" if racing else method
    math_guided = inner_method == "ours_math_tsp"

    ev.smoke(CLASSIC_TSP_GLS_PROGRAM, seed)
    neutral = _measure(CLASSIC_TSP_GLS_PROGRAM, 0, ev, dev_iters, seed)
    state = TspSearchState([neutral], [neutral], [neutral])
    monitor = WindowMonitor(window_size, neutral.total, math_guided)
    fingerprints = {neutral.fingerprint}
    known = {CLASSIC_TSP_GLS_PROGRAM}
    events = []
    stopped = False
    t0 = time.perf_counter()

    while ledger.used < request_cap:
        next_call = ledger.used + 1
        fb = theorem_b_feedback(state.best.program, ev, state.best) if math_guided else ""
        prompt, op, parents = _tsp_prompt(inner_method, state, monitor, next_call, seed, fb)
        slot = ledger.reserve(purpose=op, problem=TSP_QUALITY_TEMPLATE_KEY[0], attempt=next_call, model=MODEL)
        if slot is None:
            raise RuntimeError(f"tsp_budget_denied:{ledger.denial_reason}")
        ledger.mark_sent(slot)
        t_req = time.perf_counter()
        usage: dict[str, Any] = {}
        event: dict[str, Any] = {"api_call": slot.index, "operator": op, "parents": [p.request for p in parents], "directed_restart": monitor.restarted}
        if fb:
            event["theorem_feedback"] = fb
        lstate = "response"
        content = None
        try:
            content = _live_reply(prompt, seed * 1009 + slot.index, key, usage) if key else _mock_tsp_reply(inner_method, op, slot.index)
            if op.startswith("reflect"):
                refl = content.strip()[:4000]
                if not refl:
                    raise ValueError("empty_reflection")
                if op == "reflect_short":
                    state.short_reflection = refl
                else:
                    state.long_reflection = refl
                event.update(status="reflected", reflection=refl)
            else:
                prog = parse_tsp_program(content)
                if prog in known:
                    event.update(status="duplicate", duplicate_kind="source")
                else:
                    ev.smoke(prog, seed)
                    cand = _measure(prog, slot.index, ev, dev_iters, seed)
                    known.add(prog)
                    event.update(dev_total_tour=cand.total)
                    if cand.fingerprint in fingerprints:
                        event.update(status="duplicate", duplicate_kind="behavior")
                    else:
                        fingerprints.add(cand.fingerprint)
                        state.add(cand, inner_method, restarted=monitor.restarted)
                        event.update(status="accepted")
        except ProviderFailure as exc:
            lstate = "failed"
            usage.update(error_code=exc.error_code, status=exc.status)
            event.update(status="provider_error", error=exc.error_code)
        except OSError:
            lstate = "failed"
            usage.update(error_code="provider_io_error")
            event.update(status="provider_error", error="provider_io_error")
        except (ValueError, SyntaxError, KeyError, IndexError, TypeError, ArithmeticError) as exc:
            lstate = "unparsed" if content is None or "missing_tsp_program" in str(exc) else "invalid"
            usage.update(error_code=str(exc) if isinstance(exc, ValueError) else type(exc).__name__)
            event.update(status="invalid", error=usage["error_code"])
        finally:
            ledger.finish(slot, lstate, elapsed_seconds=time.perf_counter() - t_req, **usage)
        events.append(event)
        action = monitor.observe(slot.index, state.best.total, event["status"])
        if action == "early_stop":
            stopped = slot.index < request_cap
            break

    elites = sorted(state.archive, key=_cand_key)[:5]
    portfolio = [r.program for r in state.portfolio] if method == "eohs_tsp" else []
    complete = method != "eohs_tsp" or len(portfolio) == PORTFOLIO_SIZE
    report = {
        "schema_version": "tsp-quality-evolution/v1",
        "status": "complete" if complete else "insufficient_portfolio",
        "method": method, "seed": seed, "mode": mode, "template": list(TSP_QUALITY_TEMPLATE_KEY), "model": MODEL,
        "dev_suite": DEV_SUITE, "dev_iterations": dev_iters, "request_cap": request_cap,
        "api_calls_used": ledger.used, "live_api_calls": ledger.used if mode == "live" else 0,
        "request_ledger": ledger.summary(), "early_stopped": stopped, "windows": monitor.rows,
        "window_size": window_size, "racing": racing, "starting_program": CLASSIC_TSP_GLS_PROGRAM,
        "incumbent": {"program": state.best.program, "request": state.best.request, "dev_total_tour": state.best.total, "dev_tour_vector": list(state.best.costs)},
        "dev_elites": [{"program": e.program, "request": e.request, "dev_total_tour": e.total, "dev_tour_vector": list(e.costs)} for e in elites],
        "portfolio_members": [{"program": r.program, "request": r.request, "dev_total_tour": r.total, "dev_tour_vector": list(r.costs)} for r in state.portfolio] if portfolio else [],
        "events": events, "evolution_wall_ms": (time.perf_counter() - t0) * 1000.0,
    }
    atomic_write_text(cell / "evolution.json", json.dumps(report, indent=2, allow_nan=False) + "\n")
    return report


def select_tsp_runs(runs: Sequence[dict[str, Any]], output_dir: Path, *, select_iters: int = 100, workers: int = 4) -> dict[str, Any]:
    ev = TspSuiteEvaluator(SELECT_SUITE, workers)
    roster_list: list[dict[str, Any]] = []
    selected: dict[str, Any] = {}
    for run in runs:
        if run["status"] != "complete":
            raise ValueError(f"incomplete_tsp_run:{run['method']}_s{run['seed']}")
        cell = f"{run['method']}_s{run['seed']}"
        rows = {e["program"]: e for e in (*run["dev_elites"], run["incumbent"])}
        if run["method"] != "eohs_tsp":
            options = [(p,) for p in rows]
        else:
            for e in run["portfolio_members"]:
                rows[e["program"]] = e
            inc = tuple(e["program"] for e in run["portfolio_members"])
            ranked = sorted(rows, key=lambda p: (rows[p]["dev_total_tour"], rows[p]["request"]))
            combos = sorted(combinations(ranked, PORTFOLIO_SIZE), key=lambda m: float(np.min([rows[p]["dev_tour_vector"] for p in m], axis=0).sum()))[:5]
            options = list(dict.fromkeys([inc, *combos]))
        measured = []
        for progs in options:
            budgets = _split_budget(select_iters, len(progs))
            vecs = [[r[0] for r in ev.solve(p, b, run["seed"])] for p, b in zip(progs, budgets, strict=True)]
            measured.append({"selection_total_tour": float(np.min(vecs, axis=0).sum()), "programs": list(progs), "budgets": list(budgets)})
        w_idx = min(range(len(measured)), key=lambda i: measured[i]["selection_total_tour"])
        win = measured[w_idx]
        if len(win["programs"]) == 1:
            p = win["programs"][0]
            roster_list.append({"solver_id": cell, "hook_code": p, "hook_code_sha256": sha256_text(p)})
        else:
            roster_list.append({
                "solver_id": cell,
                "rules": [{"solver_id": f"{cell}_m{j+1}", "hook_code": p, "hook_code_sha256": sha256_text(p)} for j, p in enumerate(win["programs"])],
            })
        selected[cell] = {"winner_index": w_idx, "winner_selection_total": win["selection_total_tour"], "candidates": len(measured)}
    report = {"schema_version": "tsp-quality-selection/v1", "suite": SELECT_SUITE, "selection_iterations": select_iters, "cells": selected}
    atomic_write_text(output_dir / "selection.json", json.dumps(report, indent=2, allow_nan=False) + "\n")
    atomic_write_text(output_dir / "solvers.json", json.dumps({"solvers": roster_list}, indent=2, allow_nan=False) + "\n")
    return report


def build_tsp_mux_manifest(output_dir: Path, *, request_cap: int = 60, eval_workers: int = 4) -> dict[str, Any]:
    return {
        "panes": [
            {
                "id": f"{method}_s{seed}",
                "cwd": str(REPO),
                "command": [
                    sys.executable, str(REPO / "tools" / "run_tsp_quality_evolution.py"),
                    "--mode", "live", "--method", method, "--seed", str(seed),
                    "--request-cap", str(request_cap), "--eval-workers", str(eval_workers),
                    "--output-dir", str(output_dir.resolve()),
                ],
            }
            for seed in SEEDS for method in METHODS
        ]
    }


def main(argv: Sequence[str] | None = None) -> int:
    argv_list = list(sys.argv[1:] if argv is None else argv)
    action = argv_list.pop(0) if argv_list and argv_list[0] in {"select", "write-mux-manifest"} else "evolve"
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--eval-workers", type=int, default=4)
    if action == "write-mux-manifest":
        parser.add_argument("--output", type=Path, required=True)
        parser.add_argument("--request-cap", type=int, default=60)
        args = parser.parse_args(argv_list)
        atomic_write_text(args.output, json.dumps(build_tsp_mux_manifest(args.output_dir, request_cap=args.request_cap, eval_workers=args.eval_workers), indent=2) + "\n")
        return 0
    parser.add_argument("--mode", choices=("mock", "live"), default="mock")
    parser.add_argument("--select-iters", type=int)
    if action == "select":
        args = parser.parse_args(argv_list)
        runs = [json.loads(p.read_text(encoding="utf-8")) for p in sorted((args.output_dir / args.mode).glob("*/evolution.json"))]
        select_tsp_runs(runs, args.output_dir, select_iters=(6 if args.mode == "mock" else 100) if args.select_iters is None else args.select_iters, workers=args.eval_workers)
        return 0
    parser.add_argument("--method", choices=METHODS)
    parser.add_argument("--seed", type=int, default=SEEDS[0])
    parser.add_argument("--request-cap", type=int)
    parser.add_argument("--dev-iters", type=int)
    parser.add_argument("--pilot-iters", type=int)
    parser.add_argument("--window-size", type=int)
    parser.add_argument("--select-after", action="store_true")
    parser.add_argument("--smoke", action="store_true")
    args = parser.parse_args(argv_list)
    cap = (12 if args.smoke else 60) if args.request_cap is None else args.request_cap
    dev_iters = (4 if args.smoke else 60) if args.dev_iters is None else args.dev_iters
    pilot_iters = (4 if args.smoke else 25) if args.pilot_iters is None else args.pilot_iters
    wsize = (2 if args.smoke else 15) if args.window_size is None else args.window_size
    ev = TspSuiteEvaluator(DEV_SUITE, 1 if args.smoke else args.eval_workers)
    methods = (args.method,) if args.method else METHODS
    t0 = time.perf_counter()
    runs = [
        run_tsp_evolution(m, args.seed, args.mode, args.output_dir, request_cap=cap, dev_iters=dev_iters, window_size=wsize, eval_workers=args.eval_workers, pilot_iters=pilot_iters, evaluator=ev)
        for m in methods
    ]
    if args.select_after:
        select_tsp_runs(runs, args.output_dir, select_iters=(4 if args.smoke else 100) if args.select_iters is None else args.select_iters, workers=1 if args.smoke else args.eval_workers)
    print(json.dumps({"mode": args.mode, "wall_s": round(time.perf_counter() - t0, 2), "runs": [{k: r[k] for k in ("method", "seed", "status", "api_calls_used", "early_stopped")} for r in runs]}, indent=2))
    return int(any(r["status"] != "complete" for r in runs))


if __name__ == "__main__":
    raise SystemExit(main())
