"""Evaluate CVRP solution quality under each suite's registered protocol."""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any, Mapping, Sequence

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

import numpy as np

from agent_skill_loop.cvrp_workbench.protocol import prepare_instance_arrays, verify_cvrp_solution
from agent_skill_loop.cvrp_workbench.solvers import solve_cw_relocate_2opt
from agent_skill_loop.interface_design.blind_eval import paired_bootstrap_comparison
from agent_skill_loop.interface_design.blind_eval_m32 import ALL_BLIND_SUITE_IDS
from agent_skill_loop.interface_design.session_baseline import load_dev_or_public_suite
from research_agent.contracts import atomic_write_text


ABP_SUITE = "cvrp_ext_cvrplib_abp_74"
X_SUITE = "cvrp_ext_cvrplib_x_100"
DEV_SUITE = "cvrp_dev_hetero_24"
FINAL_SUITE = "cvrp_final_accept_120"
DEFAULT_SEED = 20261124
DEFAULT_WORKERS = min(8, os.cpu_count() or 1)
BOOTSTRAP_RESAMPLES = 10_000
QUALITY_TARGET_PCT = 3.0


@dataclass(frozen=True)
class SuiteProtocol:
    split: str
    role: str
    n_instances: int
    distance_convention: str = "euc_2d_float"
    fleet_mode: str = "free_fleet"


SUITE_PROTOCOLS = {
    ABP_SUITE: SuiteProtocol("heldout", "external_evaluation", 74, "euc_2d_nint", "exact_k"),
    X_SUITE: SuiteProtocol("heldout", "external_evaluation", 100, "euc_2d_nint"),
    "cvrp_ext_eohs_256": SuiteProtocol("heldout", "training_distribution_ref", 256),
    DEV_SUITE: SuiteProtocol("dev_train", "diagnostic_interactive", 24),
    "cvrp_select_multiscale_64": SuiteProtocol("selection", "selection_tuning", 64),
    FINAL_SUITE: SuiteProtocol("heldout", "final_acceptance", 120),
}


def load_quality_suite(suite_id: str, *, allow_blind_final: bool = False) -> dict[str, Any]:
    """Load a registered CVRP suite only after checking the final-use lock."""
    if suite_id == FINAL_SUITE or "blind" in suite_id.casefold() or suite_id in ALL_BLIND_SUITE_IDS:
        if not allow_blind_final:
            raise PermissionError("blind_suite_locked")
        if suite_id != FINAL_SUITE:
            raise PermissionError("sealed_blind_requires_custody_evaluator")
    protocol = SUITE_PROTOCOLS.get(suite_id)
    if protocol is None:
        raise ValueError(f"unknown_quality_suite:{suite_id}")
    suite = load_dev_or_public_suite(suite_id, split=protocol.split, role=protocol.role)
    if suite["distance_convention"] != protocol.distance_convention:
        raise ValueError(f"quality_suite_distance_convention_mismatch:{suite_id}")
    if len(suite["instances"]) != protocol.n_instances:
        raise ValueError(f"quality_suite_instance_count_mismatch:{suite_id}")
    return {**suite, "role": protocol.role, "fleet_mode": protocol.fleet_mode}


def _verify(
    instance: dict[str, Any],
    routes: Sequence[Sequence[int]],
    convention: str,
    target_k: int | None,
    method: str,
) -> dict[str, Any]:
    verified = verify_cvrp_solution(
        instance,
        routes,
        distance_convention=convention,
        vehicle_limit_policy="strict_max_vehicles" if target_k is not None else "unconstrained",
    )
    if not verified["valid"]:
        raise ValueError(f"quality_invalid_solution:{instance['instance_id']}:{method}:{verified['error_code']}")
    if target_k is not None and verified["route_count"] != target_k:
        raise ValueError(f"quality_exact_k_mismatch:{instance['instance_id']}:{method}")
    return verified


@dataclass(frozen=True)
class EvaluationJob:
    suite_id: str
    instance: dict[str, Any]
    iterations: tuple[int, ...]
    seed: int
    use_numba: bool
    frozen: tuple[tuple[str, tuple[str, ...]], ...] = ()


def split_iterations(iterations: int, members: int = 3) -> tuple[int, ...]:
    if iterations < 0 or members < 1:
        raise ValueError("invalid_portfolio_iteration_budget")
    quotient, remainder = divmod(iterations, members)
    return tuple(quotient + (index < remainder) for index in range(members))


def _solver_names(name: str, iterations: Sequence[int]) -> list[str]:
    return [name] if len(iterations) == 1 else [f"{name}_t{count}" for count in iterations]


def normalize_frozen_solvers(
    solvers: Mapping[str, Any],
) -> tuple[tuple[str, tuple[str, ...]], ...]:
    from tools.run_quality_evolution import validate_program

    if not isinstance(solvers, dict):
        raise ValueError("solvers_json_must_be_an_object")
    normalized = []
    for name, solver in solvers.items():
        if (not isinstance(name, str) or not name.strip() or name in {"cw_ls", "cw_ls_raw"}
                or name.startswith(("classic_sisr", "manual_sisr"))):
            raise ValueError(f"reserved_or_invalid_solver_name:{name}")
        if not isinstance(solver, dict):
            raise ValueError(f"invalid_frozen_solver:{name}")
        if solver.get("kind") == "single":
            programs = (solver.get("program"),)
        elif (solver.get("kind") == "portfolio" and isinstance(solver.get("programs"), list)
              and len(solver["programs"]) == 3):
            programs = tuple(solver["programs"])
        else:
            raise ValueError(f"invalid_frozen_solver:{name}")
        for program in programs:
            validate_program(program)
        normalized.append((name, programs))
    return tuple(normalized)


@lru_cache(maxsize=128)
def _frozen_hooks(program: str):
    from tools.run_quality_evolution import compile_program

    return compile_program(program)


def _evaluate_frozen(
    instance: dict[str, Any], arrays: tuple, convention: str, target_k: int | None,
    method: str, programs: tuple[str, ...], iterations: int, seed: int, use_numba: bool,
) -> tuple[dict[str, Any], float]:
    from agent_skill_loop.interface_design.cvrp_sisr import MANUAL_SISR_PROGRAM, solve_sisr

    hooks = [program if program == MANUAL_SISR_PROGRAM else _frozen_hooks(program) for program in programs]
    budget = split_iterations(iterations, len(programs))
    verified = []
    elapsed_ms = 0.0
    for member, count in zip(hooks, budget, strict=True):
        started = time.perf_counter()
        routes = solve_sisr(
            *arrays, program=member, max_iterations=count,
            fleet_mode="exact_k" if target_k is not None else "free_fleet", target_k=target_k,
            seed=seed, use_numba=use_numba,
        )
        elapsed_ms += (time.perf_counter() - started) * 1000
        verified.append(_verify(instance, routes, convention, target_k, method))
    winner = min(range(len(verified)), key=lambda index: verified[index]["tour_length"])
    return {
        **verified[winner], "iteration_budget": iterations,
        "member_iteration_budgets": list(budget), "winning_member": winner,
    }, elapsed_ms


def _evaluate_instance(job: EvaluationJob) -> dict[str, Any]:
    from agent_skill_loop.interface_design._sisr_kernels import repair_exact_k
    from agent_skill_loop.interface_design.cvrp_sisr import MANUAL_SISR_PROGRAM
    from tools.run_quality_evolution import CLASSIC_SISR_PROGRAM

    instance = job.instance
    protocol = SUITE_PROTOCOLS[job.suite_id]
    convention = protocol.distance_convention
    dmat, demands, capacity = prepare_instance_arrays(instance, convention)
    target_k = int(instance["k_vehicles"]) if protocol.fleet_mode == "exact_k" else None
    reference_cost = instance.get("reference_objective")
    if target_k is not None:
        reference = _verify(instance, instance["bks_routes"], convention, target_k, "bks")
        if reference["tour_length"] != reference_cost:
            raise ValueError(f"quality_official_bks_cost_mismatch:{instance['instance_id']}")

    started = time.perf_counter()
    raw_routes, _ = solve_cw_relocate_2opt(dmat, demands, capacity, time_budget_ms=None)
    raw_ms = (time.perf_counter() - started) * 1000
    raw = _verify(instance, raw_routes, convention, None, "cw_ls_raw")
    results = {}
    if target_k is None:
        results["cw_ls"] = (raw, raw_ms)
    else:
        started = time.perf_counter()
        repaired = repair_exact_k(raw_routes, dmat, demands, capacity, target_k)
        repair_ms = (time.perf_counter() - started) * 1000
        results["cw_ls"] = (_verify(instance, repaired, convention, target_k, "cw_ls"), raw_ms + repair_ms)
        results["cw_ls_raw"] = (raw, raw_ms)

    roster = (("classic_sisr", (CLASSIC_SISR_PROGRAM,)), ("manual_sisr", (MANUAL_SISR_PROGRAM,)), *job.frozen)
    for name, programs in roster:
        for method, count in zip(_solver_names(name, job.iterations), job.iterations, strict=True):
            results[method] = _evaluate_frozen(
                instance, (dmat, demands, capacity), convention, target_k, method,
                programs, count, job.seed, job.use_numba,
            )
    if len(job.iterations) == 1:
        # Preserve the Phase 2.1 manual solver key for existing report readers.
        results[f"manual_sisr_t{job.iterations[0]}"] = results["manual_sisr"]

    return {
        "instance_id": instance["instance_id"],
        "reference_kind": instance.get("reference_kind"),
        "reference_objective": reference_cost,
        "target_k": raw["target_vehicles"],
        "results": {
            method: {
                "tour_length": verified["tour_length"],
                "route_count": verified["route_count"],
                "solve_ms": solve_ms,
                **{key: verified[key] for key in ("iteration_budget", "member_iteration_budgets",
                                                 "winning_member") if key in verified},
            }
            for method, (verified, solve_ms) in results.items()
        },
    }


def _warm_solver(use_numba: bool) -> None:
    if use_numba:
        from agent_skill_loop.interface_design.cvrp_sisr import solve_sisr

        arrays = prepare_instance_arrays({
            "depot": [0, 0],
            "customer_coordinates": [[1, 0], [2, 1], [0, 1], [1, 2], [1, 1]],
            "demands": [1, 2, 1, 2, 2],
            "capacity": 4,
        })
        solve_sisr(*arrays, max_iterations=1, use_numba=True)


def _gaps(costs: np.ndarray, reference: np.ndarray) -> tuple[float | None, float | None]:
    valid = np.isfinite(reference) & (reference > 0.0)
    if not np.any(valid):
        return None, None
    delta = costs[valid] - reference[valid]
    return float(100 * np.mean(delta / reference[valid])), float(100 * delta.sum() / reference[valid].sum())


def _summarize_suite(
    suite: dict[str, Any], rows: list[dict[str, Any]], seed: int,
    iterations: tuple[int, ...], reference_solver: str | None,
) -> dict[str, Any]:
    baseline = np.asarray([row["results"]["cw_ls"]["tour_length"] for row in rows])
    reference = np.asarray([row["reference_objective"] for row in rows], dtype=float)
    bks = np.where([row["reference_kind"] == "best_known" for row in rows], reference, np.nan)
    targets = [row["target_k"] for row in rows]
    known_targets = sum(k is not None for k in targets)
    methods = {}
    timing = {}
    comparisons: dict[frozenset[str], list[dict[str, Any]]] = {}
    reference_names = ["cw_ls", *_solver_names("classic_sisr", iterations)]
    if reference_solver is not None:
        reference_names.extend(
            [reference_solver] if reference_solver in rows[0]["results"]
            else _solver_names(reference_solver, iterations)
        )
    references = {name: rows[0]["results"][name] for name in dict.fromkeys(reference_names)}
    for method in rows[0]["results"]:
        results = [row["results"][method] for row in rows]
        costs = np.asarray([result["tour_length"] for result in results])
        mean_bks_gap, weighted_bks_gap = _gaps(costs, bks)
        mean_ref_gap, weighted_ref_gap = _gaps(costs, reference)
        exact_count = sum(result["route_count"] == k for result, k in zip(results, targets, strict=True))
        methods[method] = {
            "fleet_mode": "free_fleet" if method == "cw_ls_raw" else suite["fleet_mode"],
            "total_tour_length": float(costs.sum()),
            "mean_instance_gap_pct": mean_bks_gap,
            "weighted_gap_pct": weighted_bks_gap,
            "mean_instance_reference_gap_pct": mean_ref_gap,
            "weighted_reference_gap_pct": weighted_ref_gap,
            "exact_k_count": exact_count,
            "exact_k_rate": exact_count / len(rows) if known_targets else None,
        }
        solve_ms = [result["solve_ms"] for result in results]
        timing[method] = {
            "solve_ms_p50": float(np.median(solve_ms)),
            "solve_ms_p95": float(np.percentile(solve_ms, 95)),
        }
        alias = len(iterations) == 1 and method == f"manual_sisr_t{iterations[0]}"
        if alias:
            methods[method] = methods["manual_sisr"]
            continue
        if method not in {"cw_ls", "cw_ls_raw"}:
            gain = (100 * float((baseline - costs).sum()) / float(baseline.sum())) if baseline.sum() else None
            methods[method].update(
                reduction_vs_cw_ls_pct=gain,
                meets_quality_target=gain is not None and gain >= QUALITY_TARGET_PCT,
            )
        for name, ref in references.items():
            if method == name or "cw_ls_raw" in {method, name}:
                continue
            count, ref_count = results[0].get("iteration_budget"), ref.get("iteration_budget")
            if count is not None and ref_count is not None and count != ref_count:
                continue
            ref_costs = [row["results"][name]["tour_length"] for row in rows]
            paired = paired_bootstrap_comparison(costs, ref_costs, n_boot=BOOTSTRAP_RESAMPLES, seed=seed)
            methods[method][f"paired_vs_{name}"] = paired
            comparisons.setdefault(frozenset((method, name)), []).append(paired)

    ranked = sorted(comparisons.values(), key=lambda pair: pair[0]["wilcoxon_signed_rank"]["p_two_sided"])
    running = 0.0
    for remaining, pair in zip(range(len(ranked), 0, -1), ranked, strict=True):
        running = min(1.0, max(running, remaining * pair[0]["wilcoxon_signed_rank"]["p_two_sided"]))
        for paired in pair:
            paired["p_holm_wilcoxon"] = running

    return {
        "split": suite["split"],
        "role": suite["role"],
        "distance_convention": suite["distance_convention"],
        "fleet_mode": suite["fleet_mode"],
        "data_manifest_hash": suite["data_manifest_hash"],
        "reference_manifest_hash": suite["reference_manifest_hash"],
        "reference_kind": rows[0]["reference_kind"],
        "n_instances": len(rows),
        "n_instances_with_target_k": known_targets,
        "methods": methods,
        "timing_appendix": timing,
        "instances": rows,
    }


def evaluate_quality_benchmark(
    suites: Sequence[str],
    iterations: Sequence[int],
    *,
    seed: int = DEFAULT_SEED,
    workers: int = DEFAULT_WORKERS,
    use_numba: bool = True,
    allow_blind_final: bool = False,
    solvers: Mapping[str, Any] | None = None,
    reference_solver: str | None = None,
) -> dict[str, Any]:
    """Evaluate CW+LS once per instance and every requested SISR iteration budget."""
    if not suites or len(set(suites)) != len(suites):
        raise ValueError("quality_suites_must_be_nonempty_and_unique")
    iteration_counts = tuple(iterations)
    if not iteration_counts or min(iteration_counts) < 0 or len(set(iteration_counts)) != len(iteration_counts):
        raise ValueError("quality_iteration_counts_must_be_unique_nonnegative")
    if workers < 1:
        raise ValueError("quality_workers_must_be_positive")
    started = time.perf_counter()
    loaded = {suite_id: load_quality_suite(suite_id, allow_blind_final=allow_blind_final) for suite_id in suites}
    frozen = normalize_frozen_solvers(solvers) if solvers is not None else ()
    bases = ("classic_sisr", "manual_sisr", *(name for name, _ in frozen))
    names = [name for base in bases for name in _solver_names(base, iteration_counts)]
    if len(set(names)) != len(names):
        raise ValueError("duplicate_quality_solver_names")
    if reference_solver is not None and reference_solver not in {*bases, *names, "cw_ls"}:
        raise ValueError(f"unknown_quality_reference_solver:{reference_solver}")
    jobs = [
        EvaluationJob(suite_id, instance, iteration_counts, seed, use_numba, frozen)
        for suite_id, suite in loaded.items()
        for instance in suite["instances"]
    ]
    # Schedule the longest jobs first to keep large Set X instances off the critical tail.
    schedule = sorted(range(len(jobs)), key=lambda idx: len(jobs[idx].instance["demands"]), reverse=True)
    worker_count = min(workers, len(jobs))
    _warm_solver(use_numba)
    if worker_count == 1:
        results = [_evaluate_instance(jobs[idx]) for idx in schedule]
    else:
        with ProcessPoolExecutor(
            max_workers=worker_count,
            initializer=_warm_solver,
            initargs=(use_numba,),
        ) as pool:
            results = list(pool.map(_evaluate_instance, (jobs[idx] for idx in schedule)))
    results_by_index = dict(zip(schedule, results, strict=True))
    rows_by_suite: dict[str, list[dict[str, Any]]] = {suite_id: [] for suite_id in suites}
    for idx, job in enumerate(jobs):
        rows_by_suite[job.suite_id].append(results_by_index[idx])

    return {
        "schema_version": "cvrp-quality-benchmark/v1",
        "iterations": list(iteration_counts),
        "seed": seed,
        "bootstrap_resamples": BOOTSTRAP_RESAMPLES,
        "holm_family": "Unique matched-work solver pairs against all references within each suite",
        "reference_solver": reference_solver,
        "quality_target_pct": QUALITY_TARGET_PCT,
        "baseline_solver": "cw_relocate_2opt",
        "baseline_time_budget_ms": None,
        "workers": worker_count,
        "use_numba": use_numba,
        "api_requests": 0,
        "suites": {
            suite_id: _summarize_suite(suite, rows_by_suite[suite_id], seed, iteration_counts, reference_solver)
            for suite_id, suite in loaded.items()
        },
        "benchmark_wall_ms": (time.perf_counter() - started) * 1000,
    }


def write_quality_report(path: Path, report: dict[str, Any]) -> None:
    atomic_write_text(path, json.dumps(report, indent=2, allow_nan=False) + "\n")


def add_benchmark_arguments(
    parser: argparse.ArgumentParser,
    *,
    suites: Sequence[str],
    iterations: Sequence[int],
) -> None:
    parser.add_argument("--suites", nargs="+", default=list(suites), metavar="SUITE")
    parser.add_argument("--iters", nargs="+", type=int, default=list(iterations), metavar="T")
    parser.add_argument("--seed", type=int, default=DEFAULT_SEED)
    parser.add_argument("--workers", type=int, default=DEFAULT_WORKERS)
    parser.add_argument("--no-numba", action="store_true")


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    add_benchmark_arguments(parser, suites=(ABP_SUITE, X_SUITE), iterations=(500,))
    parser.add_argument("--allow-blind-final", action="store_true")
    parser.add_argument("--solvers-json", type=Path)
    parser.add_argument("--reference-solver")
    parser.add_argument("--output", type=Path, help="Write JSON to this path instead of stdout.")
    args = parser.parse_args(argv)
    report = evaluate_quality_benchmark(
        args.suites,
        args.iters,
        seed=args.seed,
        workers=args.workers,
        use_numba=not args.no_numba,
        allow_blind_final=args.allow_blind_final,
        solvers=json.loads(args.solvers_json.read_text(encoding="utf-8")) if args.solvers_json else None,
        reference_solver=args.reference_solver,
    )
    if args.output is None:
        print(json.dumps(report, indent=2, allow_nan=False))
    else:
        write_quality_report(args.output, report)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
