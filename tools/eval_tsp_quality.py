"""Run the local TSP quality probe without API calls.

Pass --solvers-json a frozen solver manifest, or a roster such as
{"solvers": [{"solver_id": "rule_a", "hook_code": "def score_penalize_edges(...): ..."},
             {"solver_id": "portfolio", "rules": ["rule_a", "classic_gls_ils", "theorem_b_gls_ils"]}]}.
Portfolio members may also be inline manifests. Each uses the dual template's
penalty hook contract and receives a near-equal share of the iteration budget.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import Any

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

import numpy as np

from agent_skill_loop.cvrp_workbench.tsp_obp import (
    compute_tsp_distance_matrix,
    solve_tsp_farthest_insertion,
    solve_tsp_nn_2opt,
    verify_tsp_solution,
)
from agent_skill_loop.interface_design.blind_eval import paired_bootstrap_comparison
from agent_skill_loop.interface_design.blind_eval_m3 import holm_bonferroni_adjust
from agent_skill_loop.interface_design.contracts import FrozenInterfaceSolver, sha256_text
from agent_skill_loop.interface_design.runtime import compile_hook_function
from agent_skill_loop.interface_design.session_baseline import load_dev_or_public_suite
from agent_skill_loop.interface_design.templates import get_template_spec
from agent_skill_loop.interface_design.tsp_quality import (
    CLASSIC_TSP_GLS_PROGRAM,
    THEOREM_B_TSP_GLS_PROGRAM,
    TSP_QUALITY_TEMPLATE_KEY,
    run_tsp_gls_ils_dual_v1,
)
from agent_skill_loop.interface_design.tsp_templates import TSP_GUIDED_INSERTION_KNN, _two_opt
from research_agent.contracts import atomic_write_text


DEV_SUITE = "tsp_m31_dev_36"
FINAL_SUITE = "tsp_quality_independent_72"
SUITES = {
    DEV_SUITE: ("dev_train", "diagnostic_interactive", 36, "euc_2d_float"),
    "tsp_m31_select_36": ("select", "selection_tuning", 36, "euc_2d_float"),
    "tsp_ext_tsplib_euc2d": ("heldout", "external_evaluation", 18, "euc_2d_nint"),
    "tsp_ext_eohs_128": ("heldout", "external_evaluation", 128, "euc_2d_float"),
    FINAL_SUITE: ("heldout", "final_acceptance", 72, "euc_2d_float"),
}
NN_BASELINE = "tsp_nn_2opt"
FI_BASELINE = "tsp_farthest_insertion_2opt"
REPO_CHAMPION = "tsp_repo_best_knn"
CLASSIC_GLS = "classic_gls_ils"
THEOREM_B_GLS = "theorem_b_gls_ils"
BUILTIN_SOLVERS = (NN_BASELINE, FI_BASELINE, REPO_CHAMPION, CLASSIC_GLS, THEOREM_B_GLS)
DEFAULT_SEED = 20261124
BOOTSTRAP_RESAMPLES = 10_000


def _independent_suite() -> list[dict[str, Any]]:
    """Generate eight separately seeded instances in each fixed size/regime cell."""
    instances = []
    for n in (100, 200, 400):
        for regime_index, regime in enumerate(("uniform", "clustered", "grid")):
            for rep in range(8):
                rng = np.random.default_rng(np.random.SeedSequence([0x75D3F449, n, regime_index, rep]))
                if regime == "uniform":
                    coordinates = rng.random((n, 2))
                elif regime == "clustered":
                    centers = rng.uniform(0.15, 0.85, size=(6, 2))
                    coordinates = centers[rng.integers(len(centers), size=n)] + rng.normal(0, 0.035, size=(n, 2))
                else:
                    side = math.isqrt(n - 1) + 1
                    indices = rng.choice(side * side, size=n, replace=False)
                    lattice = np.column_stack((indices % side, indices // side))
                    coordinates = (lattice + 0.5 + rng.uniform(-0.2, 0.2, size=(n, 2))) / side
                cell = f"{regime}_n{n}"
                instances.append({
                    "instance_id": f"{FINAL_SUITE}_{cell}_{rep:02d}",
                    "cell": cell,
                    "size": n,
                    "coordinates": coordinates.tolist(),
                })
    return instances


def _check_suite_access(suite_id: str, allow_final_test: bool) -> None:
    if suite_id == FINAL_SUITE and not allow_final_test:
        raise PermissionError(f"{FINAL_SUITE} requires --allow-final-test")
    if "blind" in suite_id.casefold():
        raise PermissionError("sealed_blind_requires_custody_evaluator")
    if suite_id not in SUITES:
        raise ValueError(f"unknown_tsp_quality_suite:{suite_id}")


def load_tsp_quality_suite(suite_id: str, *, allow_final_test: bool = False) -> dict[str, Any]:
    """Load a repository suite or generate the explicitly unlocked independent suite."""
    _check_suite_access(suite_id, allow_final_test)
    split, role, expected_count, convention = SUITES[suite_id]
    if suite_id == FINAL_SUITE:
        instances = _independent_suite()
        content = json.dumps(instances, sort_keys=True, separators=(",", ":")).encode()
        suite = {
            "suite_id": suite_id,
            "split": split,
            "suite_role": role,
            "distance_convention": convention,
            "content_hash": hashlib.sha256(content).hexdigest(),
            "instances": instances,
        }
    else:
        suite = load_dev_or_public_suite(suite_id, split=split, role=role)
    instances = suite["instances"]
    if len(instances) != expected_count or len({row["instance_id"] for row in instances}) != expected_count:
        raise ValueError(f"tsp_quality_suite_coverage_mismatch:{suite_id}")
    if suite["split"] != split or suite["distance_convention"] != convention:
        raise ValueError(f"tsp_quality_suite_protocol_mismatch:{suite_id}")
    return {**suite, "role": role}


@dataclass(frozen=True)
class Rule:
    solver_id: str
    hook: Callable[..., np.ndarray]
    code_sha256: str


@dataclass(frozen=True)
class Solver:
    run: Callable[[np.ndarray], tuple[list[int], dict[str, Any]]]
    provenance: dict[str, Any]
    uses_gls: bool = False


def _compile_rule(solver_id: str, manifest: Mapping[str, Any]) -> Rule:
    tpl = get_template_spec(*TSP_QUALITY_TEMPLATE_KEY)
    for key, expected in (
        ("template_id", tpl.template_id),
        ("template_version", tpl.template_version),
        ("template_source_sha256", tpl.template_source_sha256),
        ("hook_name", tpl.hook_name),
        ("problem_family", "tsp"),
    ):
        if key in manifest and manifest[key] != expected:
            raise ValueError(f"tsp_rule_contract_mismatch:{solver_id}:{key}")
    code = manifest.get("hook_code")
    if not isinstance(code, str):
        raise ValueError(f"tsp_rule_hook_code_required:{solver_id}")
    code_hash = sha256_text(code)
    if "hook_code_sha256" in manifest and manifest["hook_code_sha256"] != code_hash:
        raise ValueError(f"tsp_rule_hook_sha256_mismatch:{solver_id}")
    hook = compile_hook_function(code, hook_name=tpl.hook_name, expected_args=tpl.hook_signature)
    return Rule(solver_id, hook, code_hash)


def _run_gls_portfolio(
    dmat: np.ndarray, *, rules: tuple[Rule, ...], budgets: tuple[int, ...], options: dict[str, Any],
) -> tuple[list[int], dict[str, Any]]:
    best = None
    best_cost = math.inf
    for rule, budget in zip(rules, budgets, strict=True):
        tour, meta = run_tsp_gls_ils_dual_v1(dmat, rule.hook, template_options={**options, "max_iterations": budget})
        cost = float(meta["best_cost"])
        if cost < best_cost:
            best = (tour, {**meta, "winning_rule": rule.solver_id})
            best_cost = cost
    if best is None:
        raise ValueError("tsp_portfolio_has_no_finite_tour")
    return best


def _farthest_2opt(dmat: np.ndarray) -> tuple[list[int], dict[str, Any]]:
    tour, meta = solve_tsp_farthest_insertion(dmat)
    moves = _two_opt(dmat, tour, time.perf_counter(), None, [])
    return tour, {**meta, "two_opt_moves": moves}


def _repo_champion() -> Solver:
    path = REPO / "experiments/milestone3_1/m31_selection_report.json"
    selection = json.loads(path.read_bytes())
    winner = FrozenInterfaceSolver.from_dict(selection["lane_results"]["tsp_l2"]["winner"]["frozen_solver"])
    template = get_template_spec(TSP_GUIDED_INSERTION_KNN, "v2")
    if winner.problem_family != "tsp" or winner.hook_name != template.hook_name:
        raise ValueError("tsp_repo_champion_contract_mismatch")
    hook = compile_hook_function(winner.hook_code, hook_name=template.hook_name, expected_args=template.hook_signature)
    return Solver(
        partial(template.runner, hook=hook, time_budget_ms=None),
        {"frozen_solver_id": winner.solver_id, "hook_code_sha256": winner.hook_code_sha256,
         "template_id": template.template_id, "template_version": template.template_version},
    )


def _read_roster(path: Path | None) -> dict[str, Mapping[str, Any]]:
    if path is None:
        return {}
    payload = json.loads(path.read_bytes())
    if isinstance(payload, dict):
        payload = payload["solvers"] if "solvers" in payload else [payload]
    if not isinstance(payload, list):
        raise ValueError("tsp_solvers_json_requires_a_roster")
    roster = {}
    for row in payload:
        if not isinstance(row, dict):
            raise ValueError("tsp_solver_manifest_requires_an_object")
        manifest = row.get("frozen_solver", row)
        solver_id = row.get("solver_id", manifest.get("solver_id") if isinstance(manifest, dict) else None)
        if not isinstance(manifest, dict) or not isinstance(solver_id, str) or not solver_id:
            raise ValueError("tsp_solver_manifest_requires_solver_id")
        if solver_id in (*BUILTIN_SOLVERS, "tsp_fi_2opt") or solver_id in roster:
            raise ValueError(f"duplicate_tsp_solver_id:{solver_id}")
        roster[solver_id] = manifest
    return roster


def _solver_roster(
    selected: Sequence[str] | None, path: Path | None, *, max_iterations: int, options: dict[str, Any],
) -> dict[str, Solver]:
    manifests = _read_roster(path)
    programs = {
        CLASSIC_GLS: {"hook_code": CLASSIC_TSP_GLS_PROGRAM},
        THEOREM_B_GLS: {"hook_code": THEOREM_B_TSP_GLS_PROGRAM},
        **manifests,
    }
    selection = tuple(selected) if selected else (*BUILTIN_SOLVERS, *manifests)
    ids = dict.fromkeys((NN_BASELINE, *(FI_BASELINE if name == "tsp_fi_2opt" else name for name in selection)))
    rules: dict[str, Rule] = {}

    def load_rule(name: str) -> Rule:
        if name not in rules:
            if name not in programs or "rules" in programs[name]:
                raise ValueError(f"unknown_or_nested_tsp_rule:{name}")
            rules[name] = _compile_rule(name, programs[name])
        return rules[name]

    solvers = {}
    for name in ids:
        if name == NN_BASELINE:
            solvers[name] = Solver(solve_tsp_nn_2opt, {"max_2opt_passes": 200})
        elif name == FI_BASELINE:
            solvers[name] = Solver(_farthest_2opt, {"max_2opt_moves": 64})
        elif name == REPO_CHAMPION:
            solvers[name] = _repo_champion()
        else:
            if name not in programs:
                raise ValueError(f"unknown_tsp_solver:{name}")
            program = programs[name]
            if "rules" in program:
                members = program["rules"]
                if not isinstance(members, list) or not members:
                    raise ValueError(f"empty_or_invalid_tsp_portfolio:{name}")
                portfolio = []
                for index, member in enumerate(members):
                    if isinstance(member, str):
                        portfolio.append(load_rule(member))
                    elif isinstance(member, dict):
                        member_id = member.get("solver_id", f"{name}/{index + 1}")
                        if not isinstance(member_id, str) or not member_id or "rules" in member:
                            raise ValueError(f"invalid_tsp_portfolio_member:{name}:{index}")
                        portfolio.append(_compile_rule(member_id, member))
                    else:
                        raise ValueError(f"invalid_tsp_portfolio_member:{name}:{index}")
            else:
                portfolio = [load_rule(name)]
            share, remainder = divmod(max_iterations, len(portfolio))
            budgets = tuple(share + int(index < remainder) for index in range(len(portfolio)))
            template = get_template_spec(*TSP_QUALITY_TEMPLATE_KEY)
            solvers[name] = Solver(
                partial(_run_gls_portfolio, rules=tuple(portfolio), budgets=budgets, options=options),
                {
                    "template_id": template.template_id,
                    "template_version": template.template_version,
                    "template_source_sha256": template.template_source_sha256,
                    "members": [
                        {"solver_id": rule.solver_id, "hook_code_sha256": rule.code_sha256, "max_iterations": budget}
                        for rule, budget in zip(portfolio, budgets, strict=True)
                    ],
                },
                uses_gls=True,
            )
    return solvers


def _evaluate_instance(
    instance: dict[str, Any], *, convention: str, solvers: dict[str, Solver],
) -> dict[str, Any]:
    dmat = compute_tsp_distance_matrix(instance["coordinates"], distance_convention=convention)
    results = {}
    for name, solver in solvers.items():
        started = time.perf_counter()
        tour, meta = solver.run(dmat)
        solve_ms = (time.perf_counter() - started) * 1000.0
        verified = verify_tsp_solution(instance, tour, distance_convention=convention, expected_matrix=dmat)
        if not verified["valid"]:
            raise ValueError(f"tsp_quality_invalid_tour:{instance['instance_id']}:{name}:{verified['error_code']}")
        objective = float(verified["tour_length"])
        if solver.uses_gls and not math.isclose(objective, meta["best_cost"], rel_tol=1e-12):
            raise ValueError(f"tsp_quality_objective_mismatch:{instance['instance_id']}:{name}")
        result = {"tour_length": objective, "solve_ms": solve_ms}
        if solver.uses_gls:
            result.update(winning_rule=meta["winning_rule"], diagnostics=meta["diagnostics"])
        results[name] = result
    return {
        "instance_id": instance["instance_id"],
        "size": len(dmat),
        "cell": instance.get("cell"),
        "reference_objective": instance.get("reference_objective"),
        "reference_kind": instance.get("reference_kind"),
        "solvers": results,
    }


def _summarize(rows: list[dict[str, Any]], solvers: dict[str, Solver], seed: int) -> dict[str, Any]:
    costs = {name: np.array([row["solvers"][name]["tour_length"] for row in rows]) for name in solvers}
    reference = np.array([row["reference_objective"] for row in rows], dtype=np.float64)
    has_reference = np.isfinite(reference) & (reference > 0.0)
    kinds = sorted({row["reference_kind"] for row, present in zip(rows, has_reference, strict=True) if present})
    bks_lkh = has_reference & np.array([row["reference_kind"] in {"best_known", "lkh_reference"} for row in rows])
    reference_count = int(has_reference.sum())
    bks_lkh_count = int(bks_lkh.sum())
    base_total = float(costs[NN_BASELINE].sum())
    metrics = {}
    for name, values in costs.items():
        durations = [row["solvers"][name]["solve_ms"] for row in rows]
        total = float(values.sum())
        metrics[name] = {
            "total_tour_length": total,
            "reduction_vs_nn_2opt_pct": 100.0 * (base_total - total) / base_total if base_total > 0.0 else None,
            "reference_count": reference_count,
            "reference_equal_gap_pct": float(np.mean(values[has_reference] / reference[has_reference] - 1) * 100) if reference_count else None,
            "reference_weighted_gap_pct": float((values[has_reference].sum() / reference[has_reference].sum() - 1) * 100) if reference_count else None,
            "bks_lkh_count": bks_lkh_count,
            "bks_lkh_equal_gap_pct": float(np.mean(values[bks_lkh] / reference[bks_lkh] - 1) * 100) if bks_lkh_count else None,
            "bks_lkh_weighted_gap_pct": float((values[bks_lkh].sum() / reference[bks_lkh].sum() - 1) * 100) if bks_lkh_count else None,
            "solve_ms_p50": float(np.median(durations)),
            "solve_ms_p95": float(np.percentile(durations, 95)),
        }

    pairs = [(name, NN_BASELINE) for name in solvers if name != NN_BASELINE]
    if CLASSIC_GLS in solvers and THEOREM_B_GLS in solvers:
        pairs.append((THEOREM_B_GLS, CLASSIC_GLS))
    comparisons = {
        f"{name}_vs_{baseline}": paired_bootstrap_comparison(
            costs[name], costs[baseline], n_boot=BOOTSTRAP_RESAMPLES, seed=seed,
        )
        for name, baseline in pairs
    }
    p_values = [comparison["wilcoxon_signed_rank"]["p_two_sided"] for comparison in comparisons.values()]
    for comparison, adjusted in zip(comparisons.values(), holm_bonferroni_adjust(p_values), strict=True):
        comparison["p_holm_wilcoxon"] = adjusted
    return {"reference_kinds": kinds, "solvers": metrics, "paired_comparisons": comparisons}


def evaluate_tsp_quality(
    suite_ids: Sequence[str] = (DEV_SUITE,), *, solver_ids: Sequence[str] | None = None,
    solvers_json: Path | None = None, max_iterations: int = 100, k_nn: int = 24,
    seed: int = DEFAULT_SEED, use_numba: bool = True, workers: int = 1,
    allow_final_test: bool = False, include_instances: bool = True,
) -> dict[str, Any]:
    """Evaluate verified tour lengths and per-suite paired statistics."""
    for suite_id in suite_ids:
        _check_suite_access(suite_id, allow_final_test)
    if max_iterations < 0 or k_nn < 1 or workers < 1 or seed < 0:
        raise ValueError("invalid_tsp_probe_budget_or_options")
    options = {"k_nn": k_nn, "seed": seed, "use_numba": use_numba}
    solvers = _solver_roster(solver_ids, solvers_json, max_iterations=max_iterations, options=options)
    if use_numba and any(solver.uses_gls for solver in solvers.values()):
        # Positive, equal edges force stagnation and exercise the kick before timing.
        warm = np.ones((12, 12), dtype=np.float64)
        np.fill_diagonal(warm, 0.0)
        run_tsp_gls_ils_dual_v1(warm, template_options={**options, "max_iterations": 8})

    suites = {}
    for suite_id in dict.fromkeys(suite_ids):
        suite = load_tsp_quality_suite(suite_id, allow_final_test=allow_final_test)
        convention = suite["distance_convention"]
        run = partial(_evaluate_instance, convention=convention, solvers=solvers)
        if workers == 1:
            rows = list(map(run, suite["instances"]))
        else:
            with ThreadPoolExecutor(max_workers=workers) as pool:
                rows = list(pool.map(run, suite["instances"]))
        summary = {
            "split": suite["split"],
            "role": suite["role"],
            "distance_convention": convention,
            "content_hash": suite["content_hash"],
            "instance_count": len(rows),
            **_summarize(rows, solvers, seed),
        }
        if include_instances:
            summary["instances"] = rows
        suites[suite_id] = summary
    return {
        "schema_version": "tsp-quality-eval/v1",
        "api_calls": 0,
        "max_iterations": max_iterations,
        "k_nn": k_nn,
        "seed": seed,
        "use_numba": use_numba,
        "workers": workers,
        "bootstrap_resamples": BOOTSTRAP_RESAMPLES,
        "solver_provenance": {name: solver.provenance for name, solver in solvers.items()},
        "suites": suites,
    }


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--suite", "--suites", nargs="+", default=[DEV_SUITE], choices=SUITES)
    parser.add_argument("--solvers", nargs="+", help="solver IDs (tsp_fi_2opt aliases tsp_farthest_insertion_2opt)")
    parser.add_argument("--solvers-json", type=Path, help="local JSON containing frozen GLS hooks and optional portfolios")
    parser.add_argument("--max-iterations", type=int, default=100)
    parser.add_argument("--k-nn", type=int, default=24)
    parser.add_argument("--seed", type=int, default=DEFAULT_SEED)
    parser.add_argument("--workers", type=int, default=1, help="instance workers; 1 gives isolated solve-time measurements")
    parser.add_argument("--no-numba", action="store_true")
    parser.add_argument("--allow-final-test", action="store_true")
    parser.add_argument("--summary", action="store_true", help="omit per-instance results")
    parser.add_argument("--out", type=Path, help="write the JSON report to this path")
    args = parser.parse_args(argv)
    report = evaluate_tsp_quality(
        args.suite, solver_ids=args.solvers, solvers_json=args.solvers_json,
        max_iterations=args.max_iterations, k_nn=args.k_nn, seed=args.seed,
        use_numba=not args.no_numba, workers=args.workers, allow_final_test=args.allow_final_test,
        include_instances=not args.summary,
    )
    document = json.dumps(report, indent=2, allow_nan=False) + "\n"
    if args.out is None:
        print(document, end="")
    else:
        atomic_write_text(args.out, document)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
