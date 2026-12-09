"""Run OBP-v2 development cells, select elites, or write a live mux manifest."""

from __future__ import annotations

import argparse
import ast
import json
import os
import random
import sys
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

import numpy as np

from agent_skill_loop.client import ProviderFailure, load_local_env
from agent_skill_loop.interface_design.contracts import sha256_text
from agent_skill_loop.interface_design.obp_v2 import (
    ANYFIT, DEV_SUITE, GUARDED_OPEN_AWARE, HOOK_ARGS, NATIVE_HOOK_ARGS, NATIVE_RAW,
    OPEN_AWARE, SELECT_SUITE, TEMPLATE_IDS, TEMPLATE_VERSIONS,
    compile_obp_v2_program, load_obp_v2_stream_suite, run_obp_v2, verify_obp_v2,
)
from agent_skill_loop.request_budget import PersistentRequestBudget
from research_agent.contracts import atomic_write_text
from tools.run_obp_quality_evolution import _live_reply, parse_obp_program
from tools.run_quality_evolution import (
    EOH_DIRECTIVES, MODEL, POPULATION_SIZE, SAFE_BUILTINS, _check_expression,
)

SEEDS = (20261124, 20261125, 20261126)
WINDOW_SIZE = 15
DEFAULT_OUTPUT_DIR = Path("experiments/quality_v2/obp_live")
DEFAULT_MANIFEST = Path("experiments/quality_v2/live_manifests/obp_v2_manifest.json")
RACING_METHOD = "ours_v2_bilevel_racing_obp"
RACE_SPACES = (ANYFIT, OPEN_AWARE, GUARDED_OPEN_AWARE)
GUARD = {"b0": 2, "eps": 0.01}
SCHEMA = "obp-v2-evolution/v1"


@dataclass(frozen=True)
class Method:
    family: str
    space: str | None
    feedback: bool = False
    restart: bool = False


METHODS = {
    "native_eoh_obp": Method("eoh", NATIVE_RAW),
    "native_reevo_obp": Method("reevo", NATIVE_RAW),
    "ours_v2_no_math_obp_af": Method("ours", ANYFIT),
    "ours_v2_math_obp_af": Method("ours", ANYFIT, feedback=True, restart=True),
    "ours_v2_math_obp_oa": Method("ours", OPEN_AWARE, feedback=True, restart=True),
    "ours_v2_math_obp_guarded": Method("ours", GUARDED_OPEN_AWARE, feedback=True),
    RACING_METHOD: Method("ours", None, feedback=True, restart=True),
}

NATIVE_HEADER = f"def score_bins({', '.join(NATIVE_HOOK_ARGS)}):"
V2_HEADER = f"def score_bins({', '.join(HOOK_ARGS)}):"
NATIVE_BASELINE = NATIVE_HEADER + "\n    return -rem_raw\n"
V2_BASELINE = V2_HEADER + "\n    return -rem_norm\n"
_PAIRING = """\n    exact = 3.0 * np.exp(-80.0 * after_norm)
    not_exact = 1.0 - np.exp(-80.0 * after_norm)
    comp_bonus = (0.35 * match_tight_after + 0.15 * match_wide_after - 0.25 * surv_after) * not_exact
"""
PILOT_ANYFIT = V2_HEADER + _PAIRING + "    return exact + comp_bonus - after_norm\n"
PILOT_OPEN_AWARE = V2_HEADER + _PAIRING + """    narrow = np.clip((0.22 - std_seen) / 0.12, 0.0, 1.0)
    near_half = np.clip(1.0 - 5.0 * np.abs(mean_seen - 0.47), 0.0, 1.0)
    gate = narrow * near_half * (0.5 + 0.5 * frac_large_seen)
    existing = exact + comp_bonus - after_norm - gate * surv_after ** 2 * not_exact
    opening = exact + comp_bonus - after_norm - 1.0 + gate
    return np.where(is_new_bin > 0.5, opening, existing)
"""


def _guard_options(space):
    return dict(GUARD) if space == GUARDED_OPEN_AWARE else {}


def _program_body(statements):
    first = statements[0] if statements else None
    if isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant) and isinstance(first.value.value, str):
        return statements[1:]
    return statements


def _normalize_program(program, space):
    """Accept bounded vector expressions and normalize numeric literals before export."""
    if not program.strip() or len(program) > 12_000:
        raise ValueError("invalid_obp_program_size")
    tree = ast.parse(program)
    if sum(1 for _ in ast.walk(tree)) > 450:
        raise ValueError("obp_program_too_complex")
    top = _program_body(tree.body)
    if top and isinstance(top[0], ast.Import) and [(a.name, a.asname) for a in top[0].names] == [("numpy", "np")]:
        top = top[1:]
    if len(top) != 1 or not isinstance(top[0], ast.FunctionDef):
        raise ValueError("expected_only_score_bins")
    fn = top[0]
    args = fn.args
    signature = NATIVE_HOOK_ARGS if space == NATIVE_RAW else HOOK_ARGS
    if (fn.name != "score_bins" or fn.decorator_list or fn.returns or getattr(fn, "type_params", [])
            or tuple(arg.arg for arg in args.args) != signature or any(arg.annotation for arg in args.args)
            or args.posonlyargs or args.kwonlyargs or args.vararg or args.kwarg or args.defaults):
        raise ValueError("invalid_obp_signature")
    body = _program_body(fn.body)
    if not body or not isinstance(body[-1], ast.Return) or body[-1].value is None:
        raise ValueError("expected_final_score_return")
    defined = set(signature)
    reserved = defined | {"np", "numpy", "math", "score_bins"} | SAFE_BUILTINS.keys()
    for stmt in body[:-1]:
        if not isinstance(stmt, ast.Assign) or len(stmt.targets) != 1:
            raise ValueError("expected_local_assignment")
        target = stmt.targets[0]
        if not isinstance(target, ast.Name) or target.id.startswith("_") or target.id in reserved:
            raise ValueError("unsafe_assignment_target")
        _validate_expression(stmt.value, defined)
        defined.add(target.id)
    _validate_expression(body[-1].value, defined)
    fn.body = body
    return ast.unparse(fn) + "\n"


def _validate_expression(expression, defined):
    for node in ast.walk(expression):
        if isinstance(node, ast.IfExp) or (isinstance(node, ast.Name) and node.id in {"math", "numpy"}):
            raise ValueError("use_positional_np_vector_expressions")
    _check_expression(expression, defined)


@dataclass(frozen=True)
class Candidate:
    program: str
    request: int
    bins: tuple[int, ...]
    diagnostics: tuple[tuple[float, ...], ...] = ()

    @property
    def total_bins(self):
        return sum(self.bins)

    def record(self):
        return {"program": self.program, "request": self.request,
                "dev_total_bins": self.total_bins, "dev_bins_vector": self.bins}


def _rank(candidate):
    return candidate.total_bins, candidate.request


class ObpV2SuiteEvaluator:
    def __init__(self, suite_id, workers=4):
        if suite_id not in (DEV_SUITE, SELECT_SUITE) or workers < 1:
            raise ValueError("expected_dev_or_select_suite_and_positive_workers")
        self.suite = load_obp_v2_stream_suite(suite_id)
        self.workers = workers

    def measure(self, program, space, *, request=0, feedback=False):
        if feedback and space == NATIVE_RAW:
            raise ValueError("native_obp_disallows_diagnostics")
        hook = compile_obp_v2_program(program, action_space=space)
        options = _guard_options(space)
        columns = tuple(HOOK_ARGS.index(arg) for arg in (
            "surv_after", "match_tight_after", "match_wide_after", "delta_comp_pot",
            "mean_seen", "std_seen", "frac_large_seen",
        ))

        def one(case):
            chosen = []

            def observe(*features):
                scores = hook(*features)
                idx = int(np.argmax(scores))
                chosen.append(tuple(features[col][idx] for col in columns))
                return scores

            items, cap = case["items"], case["capacity"]
            with np.errstate(all="ignore"):
                placements, _ = run_obp_v2(items, cap, observe if feedback else hook,
                                            action_space=space, **options)
            verified = verify_obp_v2(items, cap, placements, action_space=space)
            if not verified["valid"]:
                raise ValueError(f"obp_verification_failed:{verified['error_code']}")
            diag = tuple(np.mean(chosen, axis=0).tolist()) if feedback else ()
            return verified["bins_used"], diag

        cases = self.suite["instances"]
        if self.workers == 1:
            rows = list(map(one, cases))
        else:
            # Warm the JIT signatures before the remaining streams fan out.
            first = one(cases[0])
            with ThreadPoolExecutor(max_workers=self.workers) as pool:
                rows = [first, *pool.map(one, cases[1:])]
        bins, diagnostics = zip(*rows, strict=True)
        return Candidate(program, request, bins, diagnostics if feedback else ())


def race_obp_v2_action_spaces(evaluator):
    if evaluator.suite["suite_id"] != DEV_SUITE:
        raise ValueError("racing_requires_obp_v2_dev")
    scorecard = {}
    for space in RACE_SPACES:
        probe = PILOT_ANYFIT if space == ANYFIT else PILOT_OPEN_AWARE
        candidate = evaluator.measure(_normalize_program(probe, space), space)
        scorecard[space] = {"total_bins": candidate.total_bins, "bins_by_stream": candidate.bins,
                            "guard": _guard_options(space), "api_calls": 0}
    winner = min(RACE_SPACES, key=lambda space: scorecard[space]["total_bins"])
    return {"suite": DEV_SUITE, "selected_action_space": winner, "api_calls": 0,
            "selection_rule": "zero_api_complementary_pairing_pilots", "scorecard": scorecard}


def _feedback(evaluator, candidate, space):
    groups = defaultdict(list)
    for case, diag in zip(evaluator.suite["instances"], candidate.diagnostics, strict=True):
        groups[case["obp_regime"]].append(diag)
    gated = space in (OPEN_AWARE, GUARDED_OPEN_AWARE)
    labels = "surv_after/match_tight_after/match_wide_after/delta_comp_pot"
    tip = (
        "Theorem C2(a) boundary physics: "
        "(1) exact fits (after_norm == 0) have surv_after == 1.0 yet ZERO dead-zone waste, so always retain a strong "
        "Best-Fit/exact-fit anchor (e.g. -after_norm + c*np.exp(-80.0*after_norm)) and penalize survival ONLY on "
        "non-empty residuals (1 - np.exp(-80.0*after_norm))*surv_after or via -delta_deadzone; "
        "(2) delta_comp_pot = delta_deadzone - delta_match_tight is a COST (negative is better), while higher "
        "match_tight_after and match_wide_after preserve complementary pairs; "
        "(3) keep Theorem C2 adjustments bounded around -after_norm so unimodal/Weibull streams do not regress."
    )
    if gated:
        labels += "/mean_seen/std_seen/frac_large_seen"
        tip += (
            " (4) Penalize is_new_bin clearly (e.g. -0.35 to -0.80 * is_new_bin) and gate opening with "
            "mean_seen, std_seen and frac_large_seen so fresh bins open only when existing placements create a "
            "high-survival, low-match dead zone."
        )
    lines = []
    for regime, values in groups.items():
        means = np.mean(values, axis=0)
        lines.append(f"{regime}=" + "/".join(f"{v:.3f}" for v in means[:7 if gated else 4]))
    return f"Theorem C2(a), selected-candidate means ({labels}): {'; '.join(lines)}. {tip}"


def _prompt(config, space, population, slot, seed, feedback, restart, reflections):
    best = population[0]
    parents = [best]
    context = feedback
    if config.family == "eoh":
        ops = ("E1", "E2", "M1", "M2", "M3")
        op = "I1" if slot <= POPULATION_SIZE else ops[(slot - POPULATION_SIZE - 1) % len(ops)]
        directive = EOH_DIRECTIVES[op]
        if op != "I1":
            rng = random.Random((seed << 16) + slot)
            pool = population.copy()
            parents = []
            for _ in range(min(4 if op.startswith("E") else 1, len(pool))):
                weights = [1 / (len(population) + population.index(p) + 1) for p in pool]
                parents.append(pool.pop(rng.choices(range(len(pool)), weights=weights)[0]))
    elif config.family == "reevo":
        op, directive = (
            ("reflect_short", "Compare better and worse raw scoring rules and give one actionable insight."),
            ("crossover", "Combine the raw scoring rules using the short reflection."),
            ("reflect_long", "Accumulate durable guidance from the short and prior long reflections."),
            ("mutation", "Mutate the best raw scoring rule using the long reflection."),
        )[(slot - 1) % 4]
        if op == "reflect_short" or "parents" not in reflections:
            reflections["parents"] = list(dict.fromkeys((best, population[-1])))
        parents = [best] if op == "mutation" else reflections["parents"]
        context = f"Short: {reflections.get('reflect_short', '')}\nLong: {reflections.get('reflect_long', '')}"
    else:
        op = "directed_restart" if restart else "mutation"
        directive = ("Design a structurally different complement and survival potential from the parents."
                     if restart else "Refine the scoring rule to reduce total development bins.")
        if len(population) > 1:
            rng = random.Random((seed << 16) + slot)
            parents += rng.sample(population[1:], min(2 if restart else 1, len(population) - 1))

    if space == NATIVE_RAW:
        header = NATIVE_HEADER
        contract = ("item_raw and cap_raw are raw scalar weights. rem_raw is the read-only residual vector "
                    "of existing feasible bins. Opening is automatic when no existing bin fits.")
    else:
        header = V2_HEADER
        contract = ("Input vectors are read-only float64. Sizes are divided by capacity. surv_* are empirical "
                    "fractions above the residual. match_tight_* and match_wide_after count fractions in the "
                    "1/14 and 1/7 windows below the residual. delta_comp_pot is the change in residual "
                    "dead-zone weight minus tight match density. Prefix statistics include this arrival.")
        if space != ANYFIT:
            contract += " is_new_bin marks the optional fresh-bin candidate."
        if space == GUARDED_OPEN_AWARE:
            contract += " Candidates already satisfy the shadow Best-Fit reservation guard (b0=2, eps=0.01)."
    examples = "\n".join(f"Parent {p.request}, development bins={p.total_bins}\n{p.program}" for p in parents)
    response = ("Return one concise plain-text reflection." if op.startswith("reflect")
                else "Return the complete score_bins function in one Python code block.")
    return (
        f"Strict online bin packing ({space}). {directive}\n{header}\n{contract}\n"
        "Use only local assignments and one final return, positional arguments only, no if/for, "
        "no kwargs, and always use np.exp, never math.exp. Return one finite score per candidate. "
        f"Highest score wins, with ties in opening order.\n{examples}\n{context}\n{response}"
    ), op, parents


def _mock_reply(space, op):
    if op.startswith("reflect"):
        return "Prefer useful remaining capacity while prioritizing close fits."
    if space == NATIVE_RAW:
        return NATIVE_HEADER + (
            "\n    residual = (rem_raw - item_raw) / cap_raw\n"
            "    return np.exp(-20.0 * residual) + 0.25 * np.exp(-20.0 * np.abs(residual - 0.4))\n"
        )
    return PILOT_ANYFIT if space == ANYFIT else PILOT_OPEN_AWARE


def _restart_population(archive):
    population = [min(archive, key=_rank)]
    pool = [candidate for candidate in archive if candidate is not population[0]]
    while pool and len(population) < POPULATION_SIZE:
        def key(candidate):
            distance = min(sum(abs(a - b) for a, b in zip(candidate.bins, p.bins, strict=True))
                           for p in population)
            return -distance, _rank(candidate)

        chosen = min(pool, key=key)
        pool.remove(chosen)
        population.append(chosen)
    return population


def _write_json(path, payload):
    atomic_write_text(path, json.dumps(payload, indent=2, allow_nan=False) + "\n")


def run_obp_v2_evolution(method, seed, mode, output_dir, *, request_cap=60, eval_workers=4, evaluator=None):
    if method not in METHODS or seed not in SEEDS or mode not in ("mock", "live") or request_cap < 0:
        raise ValueError("invalid_obp_v2_cell")
    config = METHODS[method]
    ev = evaluator if evaluator is not None else ObpV2SuiteEvaluator(DEV_SUITE, eval_workers)
    if ev.suite["suite_id"] != DEV_SUITE:
        raise ValueError("evolution_requires_obp_v2_dev")
    key = None
    if mode == "live" and request_cap:
        load_local_env()
        key = os.environ.get("PARATERA_API_KEY")
        if not key:
            raise ValueError("PARATERA_API_KEY_missing")
    cell_id = f"{method}_s{seed}"
    cell = Path(output_dir) / mode / cell_id
    cell.mkdir(parents=True, exist_ok=False)
    ledger = PersistentRequestBudget(cell / "requests.sqlite3", request_cap, run_id=cell_id)
    racing = race_obp_v2_action_spaces(ev) if config.space is None else None
    space = racing["selected_action_space"] if racing is not None else config.space
    baseline = NATIVE_BASELINE if space == NATIVE_RAW else V2_BASELINE
    neutral = ev.measure(_normalize_program(baseline, space), space, feedback=config.feedback)
    archive = [neutral]
    population = [neutral]
    known, fingerprints = {neutral.program}, {neutral.bins}
    reflections, events, windows = {}, [], []
    previous_best, stagnant, restart = neutral.total_bins, 0, False
    while ledger.used < request_cap:
        attempt = ledger.used + 1
        best = population[0]
        feedback = _feedback(ev, best, space) if config.feedback else ""
        prompt, op, parents = _prompt(config, space, population, attempt, seed, feedback, restart, reflections)
        slot = ledger.reserve(purpose=op, problem=TEMPLATE_IDS[space], attempt=attempt, model=MODEL)
        if slot is None:
            raise RuntimeError(f"obp_v2_budget_denied:{ledger.denial_reason}")
        ledger.mark_sent(slot)
        call_seed = seed * 1009 + slot.index
        usage = {}
        terminal = "failed"
        event = {"api_call": slot.index, "provider_seed": call_seed, "operator": op,
                 "parents": [p.request for p in parents], "directed_restart": restart}
        if feedback:
            event["theorem_feedback"] = feedback
        try:
            content = _live_reply(prompt, call_seed, key, usage) if key else _mock_reply(space, op)
            terminal = "invalid"
            if op.startswith("reflect"):
                reflections[op] = content.strip()[:4000]
                event["status"] = "reflected"
            else:
                program = _normalize_program(parse_obp_program(content), space)
                event["status"] = "duplicate"
                if program not in known:
                    candidate = ev.measure(program, space, request=slot.index, feedback=config.feedback)
                    known.add(program)
                    event["dev_total_bins"] = candidate.total_bins
                    if candidate.bins not in fingerprints:
                        fingerprints.add(candidate.bins)
                        archive.append(candidate)
                        population = sorted([*population, candidate], key=_rank)[:POPULATION_SIZE]
                        event["status"] = "accepted"
            terminal = "response"
        except ProviderFailure as exc:
            usage.update(error_code=exc.error_code, status=exc.status)
            event.update(status="provider_error", error=exc.error_code)
        except OSError:
            usage.update(error_code="provider_io_error")
            event.update(status="provider_error", error=usage["error_code"])
        except (ValueError, SyntaxError, KeyError, IndexError, TypeError, ArithmeticError, NameError) as exc:
            usage["error_code"] = type(exc).__name__
            event.update(status="invalid", error=str(exc))
        finally:
            ledger.finish(slot, terminal, **usage)
        events.append(event)
        restart = False
        if config.restart and slot.index % WINDOW_SIZE == 0:
            best_bins = population[0].total_bins
            stagnant = stagnant + 1 if best_bins == previous_best else 0
            restart = stagnant >= 2 and slot.index < request_cap
            windows.append({"api_calls": slot.index, "best_bins": best_bins, "restart_next_call": restart})
            if restart:
                population = _restart_population(archive)
                stagnant = 0
            previous_best = best_bins

    elites = sorted(archive, key=_rank)[:5]
    report = {
        "schema_version": SCHEMA, "status": "complete", "method": method, "seed": seed, "mode": mode,
        "layer": "native" if space == NATIVE_RAW else "ours_v2",
        "action_space": space, "template": [TEMPLATE_IDS[space], TEMPLATE_VERSIONS[space]],
        "guard": _guard_options(space), "model": MODEL, "dev_suite": DEV_SUITE, "request_cap": request_cap,
        "api_calls_used": ledger.used, "live_api_calls": ledger.used if mode == "live" else 0,
        "request_ledger": ledger.summary(), "window_size": WINDOW_SIZE, "windows": windows, "racing": racing,
        "starting_program": neutral.program, "incumbent": elites[0].record(),
        "dev_elites": [elite.record() for elite in elites], "events": events,
    }
    _write_json(cell / "evolution.json", report)
    return report


def select_obp_v2_runs(runs, output_dir, *, workers=4):
    ev = ObpV2SuiteEvaluator(SELECT_SUITE, workers)
    rosters = {space: [] for space in (NATIVE_RAW, *RACE_SPACES)}
    cells = {}
    for run in runs:
        method, seed, space = run["method"], run["seed"], run["action_space"]
        config = METHODS[method]
        cell = f"{method}_s{seed}"
        expected_spaces = RACE_SPACES if config.space is None else (config.space,)
        if (run["schema_version"] != SCHEMA or run["dev_suite"] != DEV_SUITE or run["status"] != "complete"
                or seed not in SEEDS or space not in expected_spaces or cell in cells):
            raise ValueError(f"invalid_obp_v2_selection_cell:{cell}")
        programs = dict.fromkeys(row["program"] for row in (*run["dev_elites"], run["incumbent"]))
        candidates = [ev.measure(_normalize_program(program, space), space) for program in programs]
        winner = min(candidates, key=_rank)
        roster = {"solver_id": cell, "action_space": space, "program": winner.program,
                  "hook_code_sha256": sha256_text(winner.program)}
        rosters[space].append(roster)
        cells[cell] = {"action_space": space, "guard": _guard_options(space),
                       "winner_selection_bins": winner.total_bins, "candidates": len(candidates),
                       "hook_code_sha256": roster["hook_code_sha256"]}
    if not cells:
        raise ValueError("no_obp_v2_evolution_cells")
    report = {"schema_version": "obp-v2-selection/v1", "suite": SELECT_SUITE, "cells": cells}
    output_dir = Path(output_dir)
    for space, rows in rosters.items():
        suffix = "native_raw" if space == NATIVE_RAW else space
        _write_json(output_dir / f"solvers_{suffix}.json", {"solvers": rows})
    _write_json(output_dir / "selection.json", report)
    return report


def build_obp_v2_mux_manifest(output_dir=DEFAULT_OUTPUT_DIR, *, request_cap=60, eval_workers=4):
    return {"panes": [
        {"id": f"{method}_s{seed}", "cwd": str(REPO), "command": [
            sys.executable, str(Path(__file__).resolve()), "--mode", "live", "--method", method,
            "--seed", str(seed), "--request-cap", str(request_cap), "--eval-workers", str(eval_workers),
            "--output-dir", str(Path(output_dir).resolve()),
        ]}
        for seed in SEEDS for method in METHODS
    ]}


def main(argv=None):
    args_list = list(sys.argv[1:] if argv is None else argv)
    action = args_list.pop(0) if args_list and args_list[0] in ("select", "write-mux-manifest") else "evolve"
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", type=Path, default=DEFAULT_OUTPUT_DIR)
    parser.add_argument("--eval-workers", type=int, default=4)
    if action == "write-mux-manifest":
        parser.add_argument("--output", type=Path, default=DEFAULT_MANIFEST)
    else:
        parser.add_argument("--mode", choices=("mock", "live"), default="mock")
    if action != "select":
        parser.add_argument("--request-cap", type=int)
    if action == "evolve":
        parser.add_argument("--method", choices=METHODS)
        parser.add_argument("--seed", type=int, choices=SEEDS, default=SEEDS[0])
        parser.add_argument("--smoke", action="store_true")
    args = parser.parse_args(args_list)
    if args.eval_workers < 1:
        parser.error("--eval-workers must be positive")
    if action == "select":
        paths = sorted((args.output_dir / args.mode).glob("*/evolution.json"))
        if not paths:
            parser.error("no completed OBP-v2 cells in the requested mode and output directory")
        runs = [json.loads(path.read_text(encoding="utf-8")) for path in paths]
        select_obp_v2_runs(runs, args.output_dir, workers=args.eval_workers)
        return 0
    cap = args.request_cap
    if cap is None:
        cap = 4 if getattr(args, "smoke", False) else 60
    if cap < 0:
        parser.error("--request-cap must be nonnegative")
    if action == "write-mux-manifest":
        _write_json(args.output, build_obp_v2_mux_manifest(args.output_dir, request_cap=cap,
                                                          eval_workers=args.eval_workers))
        return 0
    if args.mode == "live" and args.method is None:
        parser.error("live evolution requires --method or a mux manifest")
    methods = (args.method,) if args.method else METHODS
    ev = ObpV2SuiteEvaluator(DEV_SUITE, args.eval_workers)
    for method in methods:
        report = run_obp_v2_evolution(method, args.seed, args.mode, args.output_dir,
                                      request_cap=cap, evaluator=ev)
        print(f"{method} {args.seed} {report['action_space']} {report['incumbent']['dev_total_bins']} bins")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
