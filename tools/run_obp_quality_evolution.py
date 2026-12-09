"""Matched-budget, strict-online OBP quality evolution with shared mechanisms A & B.

Shared Mechanism A: Reference-free Theorem C (O(1) online L2 lower bound + causal
empirical dead-zone fragmentation diagnostics across arrival regimes).
Shared Mechanism B: Zero-API outer short-pilot racing across explicit strict-online
action spaces (Any-Fit vs Open-Aware) plus windowed stagnation directed restart.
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
from pathlib import Path
from typing import Any, Callable, Sequence

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

import numpy as np

from agent_skill_loop.client import ProviderFailure, http_post_with_deadline, load_local_env
from agent_skill_loop.interface_design.contracts import sha256_text
from agent_skill_loop.interface_design.obp_quality import (
    ANYFIT,
    CLASSIC_BEST_FIT_PROGRAM,
    DEV_SUITE,
    HOOK_ARGS,
    OPEN_AWARE,
    SELECT_SUITE,
    TEMPLATE_IDS,
    compute_theorem_c_diagnostics,
    load_obp_stream_suite,
    run_obp_quality,
)
from agent_skill_loop.request_budget import PersistentRequestBudget
from research_agent.contracts import atomic_write_text
from tools.run_quality_evolution import (
    ENDPOINT,
    EOH_DIRECTIVES,
    MODEL,
    POPULATION_SIZE,
    SAFE_BUILTINS,
    SEEDS,
    WindowMonitor,
    _check_expression,
)

HOOK_NAME = "score_bins"
METHODS = (
    # Action Space A: Strict Any-Fit
    "eoh_obp_af",
    "reevo_obp_af",
    "ours_no_math_obp_af",
    "ours_math_obp_af",
    # Action Space B: Strict Online Open-Aware
    "eoh_obp_oa",
    "reevo_obp_oa",
    "ours_no_math_obp_oa",
    "ours_math_obp_oa",
    # Outer Bilevel Racing across BOTH strict-online action spaces
    "ours_bilevel_racing_obp",
)

# Zero-API pilot probes for outer action-space racing (both strictly online, dimensionless)
_PILOT_ANYFIT_USHAPE = (
    f"def {HOOK_NAME}({', '.join(HOOK_ARGS)}):\n"
    "    exact = 4.0 * np.exp(-50.0 * after_norm)\n"
    "    return exact - after_norm - 1.5 * np.maximum(0.0, surv_after - 0.70) * (1.0 - np.exp(-40.0 * after_norm)) - 1e6 * is_new_bin\n"
)
_PILOT_OPEN_AWARE_USHAPE = (
    f"def {HOOK_NAME}({', '.join(HOOK_ARGS)}):\n"
    "    exact = 6.0 * np.exp(-80.0 * after_norm)\n"
    "    narrow = np.where(std_seen < 0.20, 1.0, 0.0)\n"
    "    open_sc = exact - (1.0 + 3.0 * narrow) * (surv_after ** 4) * (1.0 - np.exp(-60.0 * after_norm)) - 0.8 * after_norm\n"
    "    new_sc = np.where(narrow > 0.5, -1.6 - 2.0 * (surv_after ** 4), -100.0)\n"
    "    return np.where(is_new_bin > 0.5, new_sc, open_sc)\n"
)


def validate_obp_program(program: str) -> ast.Module:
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
            raise ValueError("expected_only_obp_score_bins_hook")
        args = node.args
        if (
            tuple(a.arg for a in args.args) != HOOK_ARGS
            or any(a.annotation for a in args.args)
            or args.posonlyargs or args.kwonlyargs or args.vararg or args.kwarg or args.defaults
            or node.returns or node.decorator_list or getattr(node, "type_params", [])
            or not node.body or not isinstance(node.body[-1], ast.Return)
        ):
            raise ValueError("invalid_obp_hook_signature_or_body")
        body_stmts = list(node.body)
        if body_stmts and isinstance(body_stmts[0], ast.Expr) and isinstance(body_stmts[0].value, ast.Constant) and isinstance(body_stmts[0].value.value, str):
            body_stmts = body_stmts[1:]
        if not body_stmts or not isinstance(body_stmts[-1], ast.Return):
            raise ValueError("invalid_obp_hook_signature_or_body")
        defined = set(HOOK_ARGS)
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
        raise ValueError("missing_obp_hook")
    tree.body = [n for n in tree.body if isinstance(n, ast.FunctionDef)]
    return tree


@lru_cache(maxsize=128)
def compile_obp_program_safe(program: str) -> Callable[..., Any]:
    ns: dict[str, Any] = {"__builtins__": SAFE_BUILTINS, "np": np, "numpy": np, "math": math}
    exec(compile(validate_obp_program(program), "<quality-obp>", "exec"), ns)
    return ns[HOOK_NAME]


def parse_obp_program(content: str) -> str:
    blocks = re.findall(r"```(?:python|py)?[ \t]*\r?\n([\s\S]*?)```", content, flags=re.IGNORECASE)
    for block in (*blocks, content):
        if re.search(rf"(?m)^def {HOOK_NAME}\s*\(", block):
            start = re.search(rf"(?m)^(?:import\s+|def {HOOK_NAME}\s*\()", block)
            return block[start.start():].strip() + "\n"
    raise ValueError("missing_obp_program_in_reply")


@dataclass
class ObpCandidate:
    program: str
    request: int
    bins: tuple[int, ...]
    total_bins: int
    action_space: str
    diagnostics: tuple[dict[str, Any], ...] = ()

    @property
    def fingerprint(self) -> tuple[int, ...]:
        return self.bins


def _cand_key(c: ObpCandidate) -> tuple[int, int]:
    return c.total_bins, c.request


class ObpSuiteEvaluator:
    def __init__(self, suite_id: str, workers: int = 4) -> None:
        self.suite = load_obp_stream_suite(suite_id)
        self.cases = self.suite["instances"]
        self.workers = max(1, workers)
        # Warm Numba kernels
        hook = compile_obp_program_safe(CLASSIC_BEST_FIT_PROGRAM)
        run_obp_quality((1, 2, 3), 5, hook, action_space=OPEN_AWARE)

    def solve(self, program: str, action_space: str) -> list[dict[str, Any]]:
        hook = compile_obp_program_safe(program)

        def _one(idx: int) -> dict[str, Any]:
            inst = self.cases[idx]
            with np.errstate(all="ignore"):
                asgn, _ = run_obp_quality(inst["items"], inst["capacity"], hook, action_space=action_space)
            return compute_theorem_c_diagnostics(inst["items"], inst["capacity"], asgn, action_space=action_space)

        if self.workers == 1:
            return [_one(i) for i in range(len(self.cases))]
        with ThreadPoolExecutor(max_workers=self.workers) as pool:
            return list(pool.map(_one, range(len(self.cases))))

    def smoke(self, program: str, action_space: str) -> None:
        hook = compile_obp_program_safe(program)
        varied = False

        def checked(*cols):
            nonlocal varied
            before = tuple(c.tobytes() for c in cols)
            if any(c.flags.writeable for c in cols):
                raise ValueError("writable_obp_hook_inputs")
            scores = np.asarray(hook(*cols))
            if scores.shape != cols[0].shape or scores.dtype.kind not in "iuf" or not np.isfinite(scores).all():
                raise ValueError("invalid_obp_hook_output")
            if any(c.tobytes() != b for c, b in zip(cols, before, strict=True)):
                raise ValueError("mutated_obp_hook_inputs")
            varied = varied or (len(scores) > 1 and bool(np.any(scores != scores[0])))
            return scores

        t0 = time.perf_counter()
        for inst in self.cases[:2]:
            run_obp_quality(inst["items"][:120], inst["capacity"], checked, action_space=action_space)
        if time.perf_counter() - t0 >= 3.0:
            raise ValueError("obp_candidate_smoke_timeout")
        if not varied:
            raise ValueError("constant_obp_hook_scores")


def race_obp_action_spaces(evaluator: ObpSuiteEvaluator) -> dict[str, Any]:
    """Zero-API outer short-pilot racing across Any-Fit and Open-Aware strict-online templates."""
    scorecard: dict[str, Any] = {}
    for space, probe_prog in ((ANYFIT, _PILOT_ANYFIT_USHAPE), (OPEN_AWARE, _PILOT_OPEN_AWARE_USHAPE)):
        t0 = time.perf_counter()
        diags = evaluator.solve(probe_prog, space)
        tot_bins = sum(d["bins_used"] for d in diags)
        tot_l2 = sum(d["L2_online_lb"] for d in diags)
        scorecard[TEMPLATE_IDS[space]] = {
            "action_space": space,
            "total_bins": tot_bins,
            "excess_over_L2_pct": 100.0 * (tot_bins - tot_l2) / tot_l2,
            "wall_ms": (time.perf_counter() - t0) * 1000.0,
            "api_calls": 0,
            "format_fallbacks": 0,
        }
    winner_tpl = min(scorecard, key=lambda k: (scorecard[k]["total_bins"], k))
    return {
        "suite": DEV_SUITE,
        "scorecard": scorecard,
        "winner_by_pilot_bins": winner_tpl,
        "selected_mechanism": winner_tpl,
        "selected_action_space": scorecard[winner_tpl]["action_space"],
        "selection_rule": "zero_api_short_pilot_racing",
        "api_calls": 0,
        "format_fallbacks": 0,
    }


def theorem_c_feedback(program: str, evaluator: ObpSuiteEvaluator, cand: ObpCandidate) -> str:
    """Compact reference-free Theorem C diagnostic feedback (<= 780 chars)."""
    tot_l2 = sum(d["L2_online_lb"] for d in cand.diagnostics)
    ex_pct = 100.0 * (cand.total_bins - tot_l2) / tot_l2
    by_reg: dict[str, list[tuple[int, int, float]]] = {}
    for inst, d in zip(evaluator.cases, cand.diagnostics, strict=True):
        reg = str(inst.get("obp_regime", "all"))
        by_reg.setdefault(reg, []).append((d["bins_used"], d["L2_online_lb"], d["deadzone_slack_ratio"]))
    reg_str = ", ".join(
        f"{k[:7]}:+{100*(sum(x[0] for x in v)-sum(x[1] for x in v))/sum(x[1] for x in v):.1f}%(dz={np.mean([x[2] for x in v]):.2f})"
        for k, v in sorted(by_reg.items())
    )
    used = {n.id for n in ast.walk(ast.parse(program)) if isinstance(n, ast.Name)} & set(HOOK_ARGS)
    unused = [a for a in HOOK_ARGS if a not in used]
    space_tip = (
        "Open-Aware: last candidate has is_new_bin=1, rem_norm=1; proactively open a fresh bin ONLY on narrow/skewed streams (small std_seen) when all open fits leave high-survival dead-zones, avoiding over-opening on uniform streams (large std_seen)."
        if cand.action_space == OPEN_AWARE
        else "Any-Fit: combine a sharp exact-fit peak np.exp(-c*after_norm) with a non-monotonic dead-zone penalty on high surv_after/delta_deadzone residuals, modulated by std_seen so uniform streams stay close to Best-Fit (always use np.exp, never math.exp)."
    )
    text = (
        f"Theorem C Online Diagnostics ({cand.action_space}, dev_24): bins={cand.total_bins} (+{ex_pct:.2f}% over L2_online={tot_l2}); "
        f"regimes: {reg_str}. {space_tip} Unused args: {', '.join(unused) if unused else 'none'}."
    )
    return text[:780]


@dataclass
class ObpSearchState:
    population: list[ObpCandidate]
    archive: list[ObpCandidate]
    short_reflection: str = ""
    long_reflection: str = ""
    reflection_parents: list[ObpCandidate] = field(default_factory=list)

    @property
    def best(self) -> ObpCandidate:
        return min(self.archive, key=_cand_key)

    def add(self, cand: ObpCandidate, *, restarted: bool) -> None:
        self.archive.append(cand)
        pool = [*self.population, cand]
        if restarted:
            sel = [self.best]
            rem = [c for c in pool if c is not self.best]
            while rem and len(sel) < POPULATION_SIZE:
                nxt = min(rem, key=lambda c: (-min(sum(abs(a - b) for a, b in zip(c.bins, e.bins)) for e in sel), *_cand_key(c)))
                sel.append(nxt)
                rem.remove(nxt)
            self.population = sel
        else:
            self.population = sorted(pool, key=_cand_key)[:POPULATION_SIZE]


def _obp_prompt(family: str, space: str, state: ObpSearchState, monitor: WindowMonitor, calls: int, seed: int, feedback: str) -> tuple[str, str, list[ObpCandidate]]:
    rng = random.Random((seed << 16) + calls)
    return_clause = "Return the complete Python function `score_bins` in one Python code block."
    parents = [state.best]
    context = ""
    if family == "eoh":
        ops = ("E1", "E2", "M1", "M2", "M3")
        operator = "I1" if calls <= POPULATION_SIZE else ops[(calls - POPULATION_SIZE - 1) % len(ops)]
        directive = EOH_DIRECTIVES[operator]
        if operator != "I1":
            avail = sorted(state.population, key=_cand_key)
            k = min(4 if operator.startswith("E") else 1, len(avail))
            weights = [1.0 / (len(avail) + i + 1) for i in range(len(avail))]
            parents = []
            for _ in range(k):
                idx = rng.choices(range(len(avail)), weights=weights, k=1)[0]
                parents.append(avail.pop(idx))
                weights.pop(idx)
    elif family == "reevo":
        step = (calls - 1) % 4
        if step == 0:
            state.reflection_parents = [state.best, max(state.population, key=_cand_key)]
        parents = [state.best] if step == 3 else state.reflection_parents
        operator, directive = (
            ("reflect_short", "Compare the better and worse online bin-packing rules. Give one concise actionable insight."),
            ("crossover", "Combine the parents using the short-term reflection."),
            ("reflect_long", "Accumulate durable guidance from short-term and prior long-term reflections."),
            ("mutation", "Mutate the best online bin-packing rule using the accumulated long-term guidance."),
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
            "Directed structural restart: redesign `score_bins` around a new distribution-adaptive non-monotonic residual potential."
            if monitor.restarted
            else "Mutate and refine `score_bins` to reduce total bins used on dev_24."
        )
        context = feedback

    parent_text = "\n".join(f"Parent req {p.request}: dev_24 bins={p.total_bins}\n{p.program}" for p in parents)
    space_desc = (
        "Strict Online Open-Aware: candidates are all feasible open bins PLUS one canonical empty bin (is_new_bin=1, rem_norm=1, after_norm=1-item_norm)."
        if space == OPEN_AWARE
        else "Strict Online Any-Fit: candidates are all feasible open bins (is_new_bin is always 0)."
    )
    prompt = (
        f"Online 1D Bin Packing ({space}). Operator {operator}. {directive}\n"
        f"Signature: def {HOOK_NAME}({', '.join(HOOK_ARGS)}):\n"
        f"{space_desc} All inputs are read-only dimensionless 1D float64 arrays normalized by capacity C. "
        "Higher score wins (ties favor earliest opened bin). Use ONLY local variable assignments and one final return statement with positional numpy/math calls (no if/for blocks, no keyword arguments like a_min=, no helper functions).\n"
        f"Neutral starting program (Best-Fit):\n{CLASSIC_BEST_FIT_PROGRAM}\n{parent_text}\n{context}\n{return_clause}"
    )
    return prompt, operator, parents


MOCK_OBP_PROGRAMS = (
    CLASSIC_BEST_FIT_PROGRAM,
    _PILOT_ANYFIT_USHAPE,
    _PILOT_OPEN_AWARE_USHAPE,
    f"def {HOOK_NAME}({', '.join(HOOK_ARGS)}):\n    return 5.0 * np.exp(-60.0 * after_norm) - after_norm - 2.0 * (surv_after ** 4) * (1.0 - np.exp(-50.0 * after_norm)) - 1e6 * is_new_bin\n",
)


def _mock_obp_reply(family: str, space: str, operator: str, calls: int) -> str:
    if operator.startswith("reflect"):
        return "Combine sharp exact-fit bonus with causal survival dead-zone repulsion gated by std_seen."
    if calls % 5 == 0:
        return f"```python\ndef {HOOK_NAME}({', '.join(HOOK_ARGS)}):\n    return open('bad')\n```"
    if family.startswith("ours"):
        prog = (_PILOT_OPEN_AWARE_USHAPE if space == OPEN_AWARE else _PILOT_ANYFIT_USHAPE) if calls == 2 else CLASSIC_BEST_FIT_PROGRAM
    else:
        prog = MOCK_OBP_PROGRAMS[(calls - 1) % len(MOCK_OBP_PROGRAMS)]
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


def _parse_method(method: str) -> tuple[str, str | None]:
    if method == "ours_bilevel_racing_obp":
        return "ours_math", None
    space = ANYFIT if method.endswith("_af") else OPEN_AWARE
    if method.startswith("eoh_"):
        return "eoh", space
    if method.startswith("reevo_"):
        return "reevo", space
    if method.startswith("ours_no_math_"):
        return "ours_no_math", space
    return "ours_math", space


def _measure(program: str, req: int, evaluator: ObpSuiteEvaluator, action_space: str) -> ObpCandidate:
    diags = evaluator.solve(program, action_space)
    bins = tuple(int(d["bins_used"]) for d in diags)
    return ObpCandidate(program, req, bins, sum(bins), action_space, tuple(diags))


def run_obp_evolution(
    method: str, seed: int, mode: str, output_dir: Path, *,
    request_cap: int = 60, window_size: int = 15, eval_workers: int = 4,
    evaluator: ObpSuiteEvaluator | None = None,
) -> dict[str, Any]:
    if method not in METHODS or mode not in {"mock", "live"}:
        raise ValueError("invalid_obp_method_or_mode")
    ev = evaluator or ObpSuiteEvaluator(DEV_SUITE, eval_workers)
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

    family, space = _parse_method(method)
    racing = None
    if space is None:
        racing = race_obp_action_spaces(ev)
        space = racing["selected_action_space"]
    math_guided = family == "ours_math"

    ev.smoke(CLASSIC_BEST_FIT_PROGRAM, space)
    neutral = _measure(CLASSIC_BEST_FIT_PROGRAM, 0, ev, space)
    state = ObpSearchState([neutral], [neutral])
    monitor = WindowMonitor(window_size, float(neutral.total_bins), math_guided)
    fingerprints = {neutral.fingerprint}
    known = {CLASSIC_BEST_FIT_PROGRAM}
    events = []
    stopped = False
    t0 = time.perf_counter()

    while ledger.used < request_cap:
        next_call = ledger.used + 1
        fb = theorem_c_feedback(state.best.program, ev, state.best) if math_guided else ""
        prompt, op, parents = _obp_prompt(family, space, state, monitor, next_call, seed, fb)
        slot = ledger.reserve(purpose=op, problem=TEMPLATE_IDS[space], attempt=next_call, model=MODEL)
        if slot is None:
            raise RuntimeError(f"obp_budget_denied:{ledger.denial_reason}")
        ledger.mark_sent(slot)
        t_req = time.perf_counter()
        usage: dict[str, Any] = {}
        event: dict[str, Any] = {"api_call": slot.index, "operator": op, "parents": [p.request for p in parents], "directed_restart": monitor.restarted}
        if fb:
            event["theorem_feedback"] = fb
        lstate = "response"
        content = None
        try:
            content = _live_reply(prompt, seed * 1009 + slot.index, key, usage) if key else _mock_obp_reply(family, space, op, slot.index)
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
                prog = parse_obp_program(content)
                if prog in known:
                    event.update(status="duplicate", duplicate_kind="source")
                else:
                    ev.smoke(prog, space)
                    cand = _measure(prog, slot.index, ev, space)
                    known.add(prog)
                    event.update(dev_total_bins=cand.total_bins)
                    if cand.fingerprint in fingerprints:
                        event.update(status="duplicate", duplicate_kind="behavior")
                    else:
                        fingerprints.add(cand.fingerprint)
                        state.add(cand, restarted=monitor.restarted)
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
            lstate = "unparsed" if content is None or "missing_obp_program" in str(exc) else "invalid"
            usage.update(error_code=str(exc) if isinstance(exc, ValueError) else type(exc).__name__)
            event.update(status="invalid", error=usage["error_code"])
        finally:
            ledger.finish(slot, lstate, elapsed_seconds=time.perf_counter() - t_req, **usage)
        events.append(event)
        action = monitor.observe(slot.index, float(state.best.total_bins), event["status"])
        if action == "early_stop":
            stopped = slot.index < request_cap
            break

    elites = sorted(state.archive, key=_cand_key)[:5]
    report = {
        "schema_version": "obp-quality-evolution/v1",
        "status": "complete",
        "method": method, "seed": seed, "mode": mode, "action_space": space,
        "template": [TEMPLATE_IDS[space], "v1"], "model": MODEL,
        "dev_suite": DEV_SUITE, "request_cap": request_cap,
        "api_calls_used": ledger.used, "live_api_calls": ledger.used if mode == "live" else 0,
        "request_ledger": ledger.summary(), "early_stopped": stopped, "windows": monitor.rows,
        "window_size": window_size, "racing": racing, "starting_program": CLASSIC_BEST_FIT_PROGRAM,
        "incumbent": {"program": state.best.program, "request": state.best.request, "dev_total_bins": state.best.total_bins, "dev_bins_vector": list(state.best.bins)},
        "dev_elites": [{"program": e.program, "request": e.request, "dev_total_bins": e.total_bins, "dev_bins_vector": list(e.bins)} for e in elites],
        "events": events, "evolution_wall_ms": (time.perf_counter() - t0) * 1000.0,
    }
    atomic_write_text(cell / "evolution.json", json.dumps(report, indent=2, allow_nan=False) + "\n")
    return report


def select_obp_runs(runs: Sequence[dict[str, Any]], output_dir: Path, *, workers: int = 4) -> dict[str, Any]:
    ev = ObpSuiteEvaluator(SELECT_SUITE, workers)
    rosters: dict[str, list[dict[str, Any]]] = {ANYFIT: [], OPEN_AWARE: []}
    selected: dict[str, Any] = {}
    for run in runs:
        cell = f"{run['method']}_s{run['seed']}"
        space = run["action_space"]
        unique_progs = list(dict.fromkeys([e["program"] for e in (*run["dev_elites"], run["incumbent"])]))
        measured = []
        for p in unique_progs:
            diags = ev.solve(p, space)
            measured.append({"selection_total_bins": sum(d["bins_used"] for d in diags), "program": p})
        w_idx = min(range(len(measured)), key=lambda i: measured[i]["selection_total_bins"])
        win = measured[w_idx]
        rosters[space].append({
            "solver_id": cell,
            "action_space": space,
            "program": win["program"],
            "hook_code_sha256": sha256_text(win["program"]),
        })
        selected[cell] = {"action_space": space, "winner_index": w_idx, "winner_selection_bins": win["selection_total_bins"], "candidates": len(measured)}
    report = {"schema_version": "obp-quality-selection/v1", "suite": SELECT_SUITE, "cells": selected}
    atomic_write_text(output_dir / "selection.json", json.dumps(report, indent=2, allow_nan=False) + "\n")
    for space, rows in rosters.items():
        if rows:
            atomic_write_text(output_dir / f"solvers_{space}.json", json.dumps({"solvers": rows}, indent=2, allow_nan=False) + "\n")
    return report


def build_obp_mux_manifest(output_dir: Path, *, request_cap: int = 60, eval_workers: int = 4) -> dict[str, Any]:
    return {
        "panes": [
            {
                "id": f"{method}_s{seed}",
                "cwd": str(REPO),
                "command": [
                    sys.executable, str(REPO / "tools" / "run_obp_quality_evolution.py"),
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
        atomic_write_text(args.output, json.dumps(build_obp_mux_manifest(args.output_dir, request_cap=args.request_cap, eval_workers=args.eval_workers), indent=2) + "\n")
        return 0
    parser.add_argument("--mode", choices=("mock", "live"), default="mock")
    if action == "select":
        args = parser.parse_args(argv_list)
        runs = [json.loads(p.read_text(encoding="utf-8")) for p in sorted((args.output_dir / args.mode).glob("*/evolution.json"))]
        select_obp_runs(runs, args.output_dir, workers=args.eval_workers)
        return 0
    parser.add_argument("--method", choices=METHODS)
    parser.add_argument("--seed", type=int, default=SEEDS[0])
    parser.add_argument("--request-cap", type=int)
    parser.add_argument("--window-size", type=int)
    parser.add_argument("--select-after", action="store_true")
    parser.add_argument("--smoke", action="store_true")
    args = parser.parse_args(argv_list)
    cap = (12 if args.smoke else 60) if args.request_cap is None else args.request_cap
    wsize = (2 if args.smoke else 15) if args.window_size is None else args.window_size
    ev = ObpSuiteEvaluator(DEV_SUITE, 1 if args.smoke else args.eval_workers)
    methods = (args.method,) if args.method else METHODS
    t0 = time.perf_counter()
    runs = [
        run_obp_evolution(m, args.seed, args.mode, args.output_dir, request_cap=cap, window_size=wsize, eval_workers=args.eval_workers, evaluator=ev)
        for m in methods
    ]
    if args.select_after:
        select_obp_runs(runs, args.output_dir, workers=1 if args.smoke else args.eval_workers)
    print(json.dumps({"mode": args.mode, "wall_s": round(time.perf_counter() - t0, 2), "runs": [{k: r[k] for k in ("method", "seed", "action_space", "status", "api_calls_used", "early_stopped")} for r in runs]}, indent=2))
    return int(any(r["status"] != "complete" for r in runs))


if __name__ == "__main__":
    raise SystemExit(main())
