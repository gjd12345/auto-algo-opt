"""Evaluate OBP-v2 and the frozen raw-unit peers without API calls."""
from __future__ import annotations

import argparse
import json
import sys
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

import numpy as np

from agent_skill_loop.cvrp_workbench.tsp_obp import OBP_SOLVER_CATALOG, _compile_obp_rule
from agent_skill_loop.interface_design.blind_eval import paired_bootstrap_comparison
from agent_skill_loop.interface_design.blind_eval_m3 import holm_bonferroni_adjust
from agent_skill_loop.interface_design.contracts import FrozenInterfaceSolver, sha256_text
from agent_skill_loop.interface_design.obp_quality import CLASSIC_HARMONIC_ONLINE_PROGRAM
from agent_skill_loop.interface_design.obp_v2 import (
    ANYFIT, CLASSIC_BEST_FIT_V2, CLASSIC_FIRST_FIT_V2, DEV_SUITE,
    GUARDED_OPEN_AWARE, INDEPENDENT_SUITE, NATIVE_RAW, OPEN_AWARE, SELECT_SUITE,
    TEMPLATE_IDS, TEMPLATE_VERSIONS, THEOREM_C2_ANALYTICAL_AF, THEOREM_C2_GUARDED_OA,
    compile_obp_v2_program, load_obp_v2_stream_suite, run_obp_v2, verify_obp_v2,
)
from agent_skill_loop.interface_design.templates import get_template_spec
from tools.eval_obp_quality import (
    BPPLIB, EXTERNAL_COUNTS, UPSTREAM_IDS, WEIBULL, _strata, _UpstreamNumpy, load_obp_quality_suite,
)

SUITES = (DEV_SUITE, SELECT_SUITE, INDEPENDENT_SUITE, *EXTERNAL_COUNTS)
BOOTSTRAP_SAMPLES = 10000

_BUILTINS = {
    "Best-Fit": CLASSIC_BEST_FIT_V2,
    "First-Fit": CLASSIC_FIRST_FIT_V2,
    "Harmonic": CLASSIC_HARMONIC_ONLINE_PROGRAM,
    "THEOREM_C2_ANALYTICAL_AF": THEOREM_C2_ANALYTICAL_AF,
    "THEOREM_C2_GUARDED_OA": THEOREM_C2_GUARDED_OA,
}


@dataclass(frozen=True)
class Solver:
    name: str
    action_space: str
    kind: str = "builtin"
    source: str | None = None
    provenance: str | None = None
    b0: int = 1
    eps: float = 0.005


def load_obp_v2_suite(suite_id, *, allow_final_test=False):
    if suite_id in EXTERNAL_COUNTS:
        return load_obp_quality_suite(suite_id, allow_final_test=allow_final_test)
    return load_obp_v2_stream_suite(suite_id, allow_final_test=allow_final_test)


def default_solvers(*, probe=False, guard_b0=1, guard_eps=0.005):
    solvers = [Solver("Best-Fit", ANYFIT)]
    if not probe:
        solvers.extend((Solver("First-Fit", ANYFIT), Solver("Harmonic", OPEN_AWARE)))
    for name, source_id in UPSTREAM_IDS.items():
        published = OBP_SOLVER_CATALOG[source_id]
        solvers.append(Solver(name, NATIVE_RAW, "published", published.code_source, published.code_path))
    solvers.extend((
        Solver("THEOREM_C2_ANALYTICAL_AF", ANYFIT),
        Solver("THEOREM_C2_GUARDED_OA", GUARDED_OPEN_AWARE, b0=guard_b0, eps=guard_eps),
    ))
    return solvers


def load_solvers(path, *, default_b0=1, default_eps=0.005):
    """Load frozen interface manifests or records with solver_id, action_space and program."""
    payload = json.loads(Path(path).read_text(encoding="utf-8-sig"))
    if isinstance(payload, dict):
        payload = payload.get("solvers", [payload])
    if not isinstance(payload, list):
        raise ValueError("expected_solver_list")
    spaces = {template_id: space for space, template_id in TEMPLATE_IDS.items()}
    solvers = []
    for row in payload:
        row = row.get("frozen_solver", row)
        if "template_id" in row:
            frozen = FrozenInterfaceSolver.from_dict(row)
            space = spaces.get(frozen.template_id)
            if space is None:
                raise ValueError(f"incompatible_frozen_obp_v2_solver:{frozen.solver_id}")
            template = get_template_spec(frozen.template_id, TEMPLATE_VERSIONS[space])
            if (frozen.problem_family != "obp" or frozen.template_version != template.template_version
                    or frozen.paradigm != template.paradigm or frozen.postprocess_mode != "none"
                    or frozen.template_source_sha256 != template.template_source_sha256
                    or frozen.hook_name != template.hook_name or frozen.template_options
                    or frozen.protocol_id not in (None, template.protocol_id)
                    or (frozen.hook_specs and frozen.hook_specs != template.effective_hook_specs)):
                raise ValueError(f"incompatible_frozen_obp_v2_solver:{frozen.solver_id}")
            name, source = frozen.solver_id, frozen.hook_code
        else:
            name, space, source = row["solver_id"], row["action_space"], row["program"]
            if row.get("hook_code_sha256", sha256_text(source)) != sha256_text(source):
                raise ValueError(f"frozen_solver_hook_sha256_mismatch:{name}")
        if not isinstance(name, str) or not name.strip():
            raise ValueError("invalid_obp_solver_id")
        compile_obp_v2_program(source, action_space=space)
        guard = row.get("guard") if isinstance(row.get("guard"), dict) else {}
        b0 = int(guard.get("b0", default_b0))
        eps = float(guard.get("eps", default_eps))
        solvers.append(Solver(name, space, "frozen", source, str(path), b0=b0, eps=eps))
    return solvers


def _hook_factory(solver):
    if solver.kind == "published":
        published = _compile_obp_rule(solver.source, solver.name)

        def reset():
            published.__globals__["np"] = _UpstreamNumpy()
            published.__globals__["numpy"] = published.__globals__["np"]

            def score(item_raw, rem_raw, cap_raw):
                with np.errstate(all="ignore"):
                    scores = np.asarray(published(item_raw, rem_raw), dtype=np.float64)
                return np.nan_to_num(scores, nan=-np.finfo(np.float64).max)

            return score

        return reset
    hook = (_BUILTINS[solver.name] if solver.kind == "builtin"
            else compile_obp_v2_program(solver.source, action_space=solver.action_space))
    return lambda: hook


_WORKER_ROSTER = ()
_CHECK_SCALE = False


def _initialize_worker(solvers, check_scale):
    global _WORKER_ROSTER, _CHECK_SCALE
    _WORKER_ROSTER = tuple((solver, _hook_factory(solver)) for solver in solvers)
    _CHECK_SCALE = check_scale


def _evaluate_instance(instance, roster, check_scale):
    items, capacity = instance["items"], instance["capacity"]
    scaled = tuple(w * 8 for w in items) if check_scale else None
    rows = []
    for solver, factory in roster:
        space = solver.action_space
        assignments, _ = run_obp_v2(items, capacity, factory(), action_space=space, b0=solver.b0, eps=solver.eps)
        verified = verify_obp_v2(items, capacity, assignments, action_space=space)
        if not verified["valid"]:
            raise RuntimeError(f"{solver.name}/{instance['instance_id']}:{verified['error_code']}")
        scale_match = None
        if check_scale:
            scaled_assignments, _ = run_obp_v2(scaled, capacity * 8, factory(), action_space=space, b0=solver.b0, eps=solver.eps)
            scale_match = assignments == scaled_assignments
            if space != NATIVE_RAW and not scale_match:
                raise RuntimeError(f"obp_v2_scale_invariance_failure:{solver.name}/{instance['instance_id']}")
        rows.append({
            "instance_id": instance["instance_id"], "size": len(items), "capacity": capacity,
            "source_tag": instance.get("source_tag"), "regime": instance.get("obp_regime"),
            "weibull_shape": instance.get("weibull_shape"), "bins_used": verified["bins_used"],
            "scale_8x_decision_invariant": scale_match,
        })
    return rows


def _worker_evaluate(instance):
    return _evaluate_instance(instance, _WORKER_ROSTER, _CHECK_SCALE)


def _summarize(solvers, per_solver, *, seed):
    baseline_index = next(i for i, solver in enumerate(solvers) if solver.name == "Best-Fit")
    baseline = [row["bins_used"] for row in per_solver[baseline_index]]
    summaries = []
    for solver, rows in zip(solvers, per_solver, strict=True):
        bins = [row["bins_used"] for row in rows]
        checked = [row["scale_8x_decision_invariant"] for row in rows if row["scale_8x_decision_invariant"] is not None]
        summaries.append({
            "solver": solver.name, "action_space": solver.action_space,
            "rule_kind": solver.kind, "provenance": solver.provenance,
            "source_sha256": sha256_text(solver.source) if solver.source is not None else None,
            "total_bins_used": sum(bins), "scale_8x_checked": len(checked),
            "scale_8x_exact_matches": sum(checked), "p_holm_bonferroni": None,
            **paired_bootstrap_comparison(bins, baseline, n_boot=BOOTSTRAP_SAMPLES, seed=seed),
        })
    contrasts = [row for i, row in enumerate(summaries) if i != baseline_index]
    adjusted = holm_bonferroni_adjust([row["wilcoxon_signed_rank"]["p_two_sided"] for row in contrasts])
    for row, p in zip(contrasts, adjusted, strict=True):
        row["p_holm_bonferroni"] = p
    return summaries


def _groups(suite_id, rows):
    if suite_id == WEIBULL:
        yield from _strata(suite_id, rows)
        return
    groups = {}
    for i, row in enumerate(rows):
        group = row["regime"] or row["source_tag"]
        if group:
            groups.setdefault(group, []).append(i)
    yield from groups.items()


def evaluate_suite(suite, solvers, *, workers=1, seed=42003):
    names = [s.name for s in solvers]
    if not names or len(names) != len(set(names)) or "Best-Fit" not in names:
        raise ValueError("expected_unique_obp_solver_ids_and_best_fit_reference")
    if workers < 1 or not suite["instances"]:
        raise ValueError("expected_nonempty_suite_and_positive_workers")
    if suite["suite_id"] == INDEPENDENT_SUITE and suite["split"] != "independent":
        raise ValueError("invalid_independent_obp_split")
    scale_check = suite["suite_id"] == BPPLIB
    if workers == 1:
        roster = [(solver, _hook_factory(solver)) for solver in solvers]
        rows = [_evaluate_instance(instance, roster, scale_check) for instance in suite["instances"]]
    else:
        with ProcessPoolExecutor(max_workers=workers, initializer=_initialize_worker,
                                 initargs=(solvers, scale_check)) as pool:
            rows = list(pool.map(_worker_evaluate, suite["instances"]))
    per_solver = list(zip(*rows, strict=True))
    return {
        "suite": suite["suite_id"], "split": suite["split"], "bootstrap_samples": BOOTSTRAP_SAMPLES,
        "bootstrap_seed": seed, "comparison": "Paired against classic Best-Fit on the same streams",
        "multiple_testing": "Holm-Bonferroni across solver contrasts within each group",
        "summary": _summarize(solvers, per_solver, seed=seed),
        "strata": {
            name: _summarize(solvers, [[solver_rows[i] for i in indices] for solver_rows in per_solver], seed=seed)
            for name, indices in _groups(suite["suite_id"], per_solver[0]) if indices
        },
        "instances": [{"solver": solver.name, "action_space": solver.action_space, "results": solver_rows}
                      for solver, solver_rows in zip(solvers, per_solver, strict=True)],
    }


def _print_table(report):
    print(f"{report['suite']} ({report['split']}) | {report['bootstrap_samples']:,} paired bootstrap draws")
    for group, rows in {"overall": report["summary"], **report["strata"]}.items():
        print(f"\n{group} ({rows[0]['n_instances']} streams)")
        print(f"{'Solver':26} {'Action space':20} {'Bins':>7} {'W/T/L':>11} "
              f"{'BF gain % [95% CI]':>27} {'Wilcoxon p':>11} {'Holm p':>11} {'Exact 8x':>9}")
        for row in rows:
            lo, hi = row["rel_gain_ci95_pct"]
            gain = f"{row['rel_gain_vs_baseline_pct']:.4f} [{lo:.4f}, {hi:.4f}]"
            wtl = "/".join(str(row["wtl_candidate_vs_baseline"][key]) for key in ("wins", "ties", "losses"))
            holm = row["p_holm_bonferroni"]
            holm_display = "-" if holm is None else f"{holm:.6g}"
            scale = (f"{row['scale_8x_exact_matches']}/{row['scale_8x_checked']}" if row["scale_8x_checked"] else "-")
            print(f"{row['solver']:26} {row['action_space']:20} {row['total_bins_used']:7d} {wtl:>11} "
                  f"{gain:>27} {row['wilcoxon_signed_rank']['p_two_sided']:11.6g} {holm_display:>11} {scale:>9}")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--suite", default=DEV_SUITE, choices=SUITES)
    parser.add_argument("--probe", action="store_true", help="run the fixed development probe roster")
    parser.add_argument("--allow-final-test", action="store_true", help=f"unlock {INDEPENDENT_SUITE}")
    parser.add_argument("--solvers-json", type=Path)
    parser.add_argument("--guard-b0", type=int, default=1)
    parser.add_argument("--guard-eps", type=float, default=0.005)
    parser.add_argument("--workers", type=int, default=1)
    parser.add_argument("--json", action="store_true", help="emit the full report as JSON")
    args = parser.parse_args(argv)
    if args.probe and (args.suite != DEV_SUITE or args.solvers_json):
        parser.error("--probe requires the development suite with its fixed roster")
    if args.suite == INDEPENDENT_SUITE and not args.allow_final_test:
        parser.error(f"{INDEPENDENT_SUITE} requires --allow-final-test")
    if args.workers < 1:
        parser.error("--workers must be positive")
    suite = load_obp_v2_suite(args.suite, allow_final_test=args.allow_final_test)
    solvers = default_solvers(probe=args.probe, guard_b0=args.guard_b0, guard_eps=args.guard_eps)
    if args.solvers_json:
        solvers.extend(load_solvers(args.solvers_json, default_b0=args.guard_b0, default_eps=args.guard_eps))
    report = evaluate_suite(suite, solvers, workers=args.workers)
    if args.json:
        print(json.dumps(report, indent=2, allow_nan=False))
    else:
        _print_table(report)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
