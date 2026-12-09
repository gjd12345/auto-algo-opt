"""Zero-API Theorem C OBP evaluation using the public workbench manifests.

Use --action-space anyfit or open_aware for a single-space comparison.
--probe compares the preregistered development baselines with both spaces labeled.
--solvers-json accepts a list (or {"solvers": [...]}) of frozen interface solver
manifests or records with solver_id, action_space, and program source.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Any

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

import numpy as np

from agent_skill_loop.cvrp_workbench.tsp_obp import OBP_SOLVER_CATALOG, _compile_obp_rule
from agent_skill_loop.interface_design.blind_eval import paired_bootstrap_comparison
from agent_skill_loop.interface_design.blind_eval_m3 import holm_bonferroni_adjust
from agent_skill_loop.interface_design.contracts import FrozenInterfaceSolver, sha256_text
from agent_skill_loop.interface_design.obp_quality import (
    ANYFIT,
    CLASSIC_BEST_FIT_PROGRAM,
    CLASSIC_FIRST_FIT_PROGRAM,
    CLASSIC_HARMONIC_ONLINE_PROGRAM,
    DEV_SUITE,
    INDEPENDENT_SUITE,
    OPEN_AWARE,
    STREAM_SUITES,
    TEMPLATE_IDS,
    THEOREM_C_DEADZONE_ANYFIT_PROGRAM,
    THEOREM_C_DEADZONE_OPEN_AWARE_PROGRAM,
    compile_obp_program,
    compute_theorem_c_diagnostics,
    load_obp_stream_suite,
    run_obp_quality,
)
from agent_skill_loop.interface_design.session_baseline import load_dev_or_public_suite
from agent_skill_loop.interface_design.templates import get_template_spec

WEIBULL = "obp_ext_eoh_weibull"
BPPLIB = "obp_ext_bpplib"
EXTERNAL_COUNTS = {WEIBULL: 173, BPPLIB: 70}
UPSTREAM_IDS = {
    "FunSearch": "funsearch_obp_f1", "EoH": "eoh_obp_f1", "EoH-S": "eohs_obp_f1", "ReEvo": "reevo_obp_f1",
}


@dataclass(frozen=True)
class Solver:
    name: str
    action_space: str
    source: str
    kind: str = "dimensionless"
    provenance: str | None = None


def load_obp_quality_suite(suite_id, *, allow_final_test=False):
    if suite_id in STREAM_SUITES:
        return load_obp_stream_suite(suite_id, allow_final_test=allow_final_test)
    if suite_id not in EXTERNAL_COUNTS:
        raise ValueError(f"unknown_obp_quality_suite:{suite_id}")
    suite = load_dev_or_public_suite(suite_id, split="heldout", role="external_evaluation")
    if len(suite["instances"]) != EXTERNAL_COUNTS[suite_id]:
        raise ValueError(f"unexpected_instance_count:{suite_id}")
    return suite


def _roster(action_space, *, probe, include_upstream):
    spaces = (ANYFIT, OPEN_AWARE) if probe else (action_space,)
    solvers = []
    for space in spaces:
        solvers.append(Solver("Best-Fit", space, CLASSIC_BEST_FIT_PROGRAM))
        if not probe or space == ANYFIT:
            solvers.append(Solver("First-Fit", space, CLASSIC_FIRST_FIT_PROGRAM))
        if not probe or space == OPEN_AWARE:
            solvers.append(Solver("Harmonic", space, "", "harmonic_class_reservation"))
        if space == ANYFIT:
            solvers.append(Solver("Theorem-C DeadZone AnyFit", space, THEOREM_C_DEADZONE_ANYFIT_PROGRAM))
        else:
            solvers.append(Solver("Theorem-C DeadZone Open-Aware", space, THEOREM_C_DEADZONE_OPEN_AWARE_PROGRAM))
        if include_upstream and not probe:
            for name, source_id in UPSTREAM_IDS.items():
                published = OBP_SOLVER_CATALOG[source_id]
                solvers.append(Solver(name, space, published.code_source, "upstream_raw_units", published.code_path))
    return solvers


def _load_solvers(path, action_space):
    payload = json.loads(Path(path).read_text(encoding="utf-8-sig"))
    if isinstance(payload, dict):
        payload = payload["solvers"] if "solvers" in payload else [payload]
    if not isinstance(payload, list):
        raise ValueError("expected_solver_list")
    template = get_template_spec(TEMPLATE_IDS[action_space], "v1")
    solvers = []
    for row in payload:
        row = row.get("frozen_solver", row)
        if "template_id" in row:
            frozen = FrozenInterfaceSolver.from_dict(row)
            if (frozen.problem_family != "obp" or frozen.template_id != template.template_id
                    or frozen.template_version != template.template_version or frozen.postprocess_mode != "none"
                    or frozen.template_source_sha256 != template.template_source_sha256
                    or frozen.hook_name != template.hook_name or frozen.template_options
                    or frozen.protocol_id not in (None, template.protocol_id)
                    or (frozen.hook_specs and frozen.hook_specs != template.effective_hook_specs)):
                raise ValueError(f"incompatible_frozen_obp_solver:{frozen.solver_id}")
            name, source = frozen.solver_id, frozen.hook_code
        else:
            name = row["solver_id"]
            if row["action_space"] != action_space:
                raise ValueError(f"incompatible_obp_action_space:{name}")
            source = row["program"]
            if row.get("hook_code_sha256", sha256_text(source)) != sha256_text(source):
                raise ValueError(f"frozen_solver_hook_sha256_mismatch:{name}")
        if not isinstance(name, str) or not name.strip():
            raise ValueError("invalid_obp_solver_id")
        compile_obp_program(source)
        solvers.append(Solver(name, action_space, source, provenance=str(path)))
    return solvers


class _UpstreamNumpy:
    """Give the vendored ReEvo function its own reproducible legacy RNG."""

    def __init__(self):
        self.random = np.random.RandomState(20261122)

    def __getattr__(self, name):
        return getattr(np, name)


def _upstream_factory(solver):
    # Only repository-owned source reaches this compiler. Evolved programs use
    # the same restricted compiler as the interface runtime.
    fn = _compile_obp_rule(solver.source, solver.name)

    def for_capacity(capacity):
        fn.__globals__["np"] = _UpstreamNumpy()

        def score(item_norm, rem_norm, *_causal_features):
            with np.errstate(all="ignore"):
                scores = np.asarray(fn(item_norm[0] * capacity, rem_norm * capacity), dtype=np.float64)
            # Preserve score ordering at infinities and demote undefined scores.
            return np.nan_to_num(scores, nan=-np.finfo(np.float64).max)
        return score

    return for_capacity


def _solver_factory(solver):
    if solver.kind == "upstream_raw_units":
        return _upstream_factory(solver)
    hook = CLASSIC_HARMONIC_ONLINE_PROGRAM if solver.kind == "harmonic_class_reservation" else compile_obp_program(solver.source)
    return lambda _capacity: hook


_WORKER_SOLVERS = ()
_WORKER_SCALE = False


def _initialize_worker(solvers, scale_check):
    global _WORKER_SOLVERS, _WORKER_SCALE
    _WORKER_SOLVERS = tuple((solver, _solver_factory(solver)) for solver in solvers)
    _WORKER_SCALE = scale_check
    # Compile numeric kernels before recording solve times.
    hook = compile_obp_program(CLASSIC_BEST_FIT_PROGRAM)
    assignments, _ = run_obp_quality((1, 2, 3), 5, hook, action_space=OPEN_AWARE)
    compute_theorem_c_diagnostics((1, 2, 3), 5, assignments, action_space=ANYFIT)


def _evaluate_instance(instance):
    items, capacity = instance["items"], instance["capacity"]
    scaled = [weight * 8 for weight in items] if _WORKER_SCALE else ()
    rows = []
    for solver, factory in _WORKER_SOLVERS:
        hook = factory(capacity)
        started = time.perf_counter()
        assignments, meta = run_obp_quality(items, capacity, hook, action_space=solver.action_space)
        solve_ms = 1000 * (time.perf_counter() - started)
        diagnostics = compute_theorem_c_diagnostics(items, capacity, assignments, action_space=solver.action_space)
        if diagnostics["L2_online_lb"] != meta["L2_online_lb"] or diagnostics["L1_lb"] != meta["L1_lb"]:
            raise RuntimeError(f"inconsistent_obp_prefix_bound:{instance['instance_id']}")
        scale_invariant = None
        if _WORKER_SCALE:
            scaled_assignments, _ = run_obp_quality(scaled, capacity * 8, factory(capacity * 8), action_space=solver.action_space)
            scale_invariant = assignments == scaled_assignments
        rows.append({
            "instance_id": instance["instance_id"],
            "size": len(items),
            "capacity": capacity,
            "regime": instance.get("obp_regime"),
            "source_tag": instance.get("source_tag"),
            "solve_ms": solve_ms,
            "scale_8x_decision_invariant": scale_invariant,
            **diagnostics,
        })
    return rows


def _summarize(solvers, per_solver, *, bootstrap_samples, seed):
    references = {s.action_space: rows for s, rows in zip(solvers, per_solver) if s.name == "Best-Fit"}
    summaries = []
    compared = []
    for solver, rows in zip(solvers, per_solver):
        bins = [row["bins_used"] for row in rows]
        best_fit = [row["bins_used"] for row in references[solver.action_space]]
        l1 = sum(row["L1_lb"] for row in rows)
        l2 = sum(row["L2_online_lb"] for row in rows)
        total = sum(bins)
        timing = [row["solve_ms"] for row in rows]
        checked = [row["scale_8x_decision_invariant"] for row in rows if row["scale_8x_decision_invariant"] is not None]
        summary = {
            "solver": solver.name,
            "action_space": solver.action_space,
            "rule_kind": solver.kind,
            "provenance": solver.provenance,
            "source_sha256": sha256_text(solver.source) if solver.source else None,
            "instances": len(rows),
            "total_bins_used": total,
            "total_L1_lb": l1,
            "total_L2_online_lb": l2,
            "excess_over_L1_pct": 100 * (total - l1) / l1,
            "excess_over_L2_pct": 100 * (total - l2) / l2,
            "median_solve_ms": float(np.median(timing)),
            "p95_solve_ms": float(np.quantile(timing, 0.95)),
            "scale_8x_checked": len(checked),
            "scale_8x_exact_matches": sum(checked),
        }
        stats = paired_bootstrap_comparison(bins, best_fit, n_boot=bootstrap_samples, seed=seed)
        summary.update(stats)
        summary["p_holm_bonferroni"] = None
        if solver.name != "Best-Fit":
            compared.append(summary)
        summaries.append(summary)
    adjusted = holm_bonferroni_adjust([row["wilcoxon_signed_rank"]["p_two_sided"] for row in compared])
    for row, p_value in zip(compared, adjusted):
        row["p_holm_bonferroni"] = p_value
    return summaries


def _strata(suite_id, rows):
    if suite_id == WEIBULL:
        yield "upstream_train128", [i for i, row in enumerate(rows) if row["source_tag"] == "upstream_eohs_obp_train128"]
        for size in (1000, 5000, 10000):
            for capacity in (100, 200, 500):
                yield f"n={size}/C={capacity}", [
                    i for i, row in enumerate(rows) if (row["size"], row["capacity"]) == (size, capacity)
                    and row["source_tag"] != "upstream_eohs_obp_train128"
                ]


def evaluate_suite(suite, solvers, *, workers=1, bootstrap_samples=10000, seed=41004):
    names = [(solver.action_space, solver.name) for solver in solvers]
    if len(names) != len(set(names)):
        raise ValueError("duplicate_obp_solver_ids")
    if not solvers or workers < 1 or bootstrap_samples < 1:
        raise ValueError("expected_nonempty_roster_and_positive_worker_and_bootstrap_counts")
    suite_id = suite["suite_id"]
    instances = suite["instances"]
    scale_check = suite_id == BPPLIB
    started = time.perf_counter()
    if workers == 1:
        _initialize_worker(solvers, scale_check)
        rows = list(map(_evaluate_instance, instances))
    else:
        with ProcessPoolExecutor(max_workers=workers, initializer=_initialize_worker,
                                 initargs=(solvers, scale_check)) as pool:
            rows = list(pool.map(_evaluate_instance, instances))
    evaluation_wall_ms = 1000 * (time.perf_counter() - started)
    per_solver = list(zip(*rows, strict=True))
    summary_args = {"bootstrap_samples": bootstrap_samples, "seed": seed}
    return {
        "suite": suite_id,
        "split": suite["split"],
        "workers": workers,
        "bootstrap_samples": bootstrap_samples,
        "bootstrap_seed": seed,
        "evaluation_wall_ms": evaluation_wall_ms,
        "comparison": "paired against Best-Fit in the same action space",
        "multiple_testing": "Holm-Bonferroni across non-reference contrasts within each reported group",
        "summary": _summarize(solvers, per_solver, **summary_args),
        "strata": {
            key: _summarize(solvers, [[solver_rows[i] for i in indices] for solver_rows in per_solver], **summary_args)
            for key, indices in _strata(suite_id, per_solver[0]) if indices
        },
        "instances": [
            {"solver": solver.name, "action_space": solver.action_space, "results": solver_rows}
            for solver, solver_rows in zip(solvers, per_solver)
        ],
    }


def _print_table(report):
    print(f"{report['suite']} ({report['split']}) | {report['workers']} workers | {report['evaluation_wall_ms'] / 1000:.2f} s")
    groups = {"overall": report["summary"], **report["strata"]}
    for group, summaries in groups.items():
        print(f"\n{group}")
        print("Solver                           Action space   Bins    L1 +%    L2 +%   BF gain% [95% CI]"
              "                 W/T/L     Wilcoxon     Holm     median/P95 ms   Scale 8x")
        for row in summaries:
            lo, hi = row["rel_gain_ci95_pct"]
            wtl = row["wtl_candidate_vs_baseline"]
            adjusted = row["p_holm_bonferroni"]
            scale = (f"{row['scale_8x_exact_matches']}/{row['scale_8x_checked']}" if row["scale_8x_checked"] else "-")
            print(
                f"{row['solver']:32} {row['action_space']:12} {row['total_bins_used']:6d}"
                f" {row['excess_over_L1_pct']:8.2f} {row['excess_over_L2_pct']:8.2f}"
                f" {row['rel_gain_vs_baseline_pct']:9.2f} [{lo:7.2f}, {hi:7.2f}]"
                f" {wtl['wins']:3}/{wtl['ties']}/{wtl['losses']:<3}"
                f" {row['wilcoxon_signed_rank']['p_two_sided']:11.4g}"
                f" {format(adjusted, '.4g') if adjusted is not None else '-':>8}"
                f" {row['median_solve_ms']:8.2f}/{row['p95_solve_ms']:<8.2f}  {scale}"
            )


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--suite", default=DEV_SUITE, choices=(*STREAM_SUITES, *EXTERNAL_COUNTS))
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--action-space", choices=tuple(TEMPLATE_IDS))
    mode.add_argument("--probe", action="store_true", help="compare both action spaces on the development suite")
    parser.add_argument("--allow-final-test", action="store_true", help=f"unlock {INDEPENDENT_SUITE}")
    parser.add_argument("--solvers-json", type=Path)
    parser.add_argument("--no-upstream", action="store_true")
    parser.add_argument("--workers", type=int)
    parser.add_argument("--bootstrap-samples", type=int, default=10000)
    parser.add_argument("--json", action="store_true", help="write the complete report to stdout as JSON")
    args = parser.parse_args(argv)
    if args.probe and (args.suite != DEV_SUITE or args.solvers_json):
        parser.error("--probe is the fixed development-suite roster")
    if args.workers is not None and args.workers < 1 or args.bootstrap_samples < 1:
        parser.error("--workers and --bootstrap-samples must be positive")
    suite = load_obp_quality_suite(args.suite, allow_final_test=args.allow_final_test)
    solvers = _roster(args.action_space, probe=args.probe, include_upstream=not args.no_upstream)
    if args.solvers_json:
        solvers.extend(_load_solvers(args.solvers_json, args.action_space))
    default_workers = min(4, os.cpu_count() or 1) if args.suite in EXTERNAL_COUNTS else 1
    report = evaluate_suite(suite, solvers, workers=args.workers or default_workers, bootstrap_samples=args.bootstrap_samples)
    if args.json:
        print(json.dumps(report, indent=2, allow_nan=False))
    else:
        _print_table(report)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
