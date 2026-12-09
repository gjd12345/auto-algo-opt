"""Evaluate CVRP v2 with the registered distance, fleet and access protocols."""

from __future__ import annotations

import argparse
import json
import math
import sys
import time
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

import numpy as np

from agent_skill_loop.cvrp_workbench.protocol import prepare_instance_arrays
from agent_skill_loop.cvrp_workbench.solvers import solve_cw_relocate_2opt
from agent_skill_loop.interface_design._sisr_kernels import repair_exact_k
from agent_skill_loop.interface_design.blind_eval import paired_bootstrap_comparison
from agent_skill_loop.interface_design.cvrp_sisr_v2 import (
    CLASSIC_SISR_V2_PROGRAM,
    DEV_SUITE,
    GENERATED_SUITES,
    HARD_LARGE_SUITE,
    THEOREM_A2_ANALYTICAL_PROGRAM,
    compile_program,
    load_generated_suite,
    run_sisr_v2,
)
from tools.eval_quality_benchmark import (
    ABP_SUITE,
    BOOTSTRAP_RESAMPLES,
    DEFAULT_SEED,
    DEFAULT_WORKERS,
    FINAL_SUITE,
    X_SUITE,
    _gaps,
    _solver_names,
    _verify,
    load_quality_suite,
    split_iterations,
    write_quality_report,
)

_BUILTINS = (
    ("classic_sisr_v2", (CLASSIC_SISR_V2_PROGRAM,)),
    ("theorem_a2_sisr_v2", (THEOREM_A2_ANALYTICAL_PROGRAM,)),
)
_EXTERNAL = frozenset((ABP_SUITE, X_SUITE, "cvrp_ext_eohs_256", FINAL_SUITE))


@dataclass(frozen=True)
class _ParallelMergeStatic:
    programs: tuple[str, ...]


def load_cvrp_v2_suite(suite_id, *, allow_blind_final=False, allow_final_test=False):
    if suite_id in GENERATED_SUITES:
        return load_generated_suite(suite_id, allow_final_test=allow_final_test)
    if suite_id not in _EXTERNAL:
        raise ValueError(f"unknown_cvrp_v2_suite:{suite_id}")
    return load_quality_suite(suite_id, allow_blind_final=allow_blind_final is True)


def _roster(solvers):
    if solvers is None:
        return _BUILTINS
    if not isinstance(solvers, dict):
        raise ValueError("solvers_json_must_be_an_object")
    result = list(_BUILTINS)
    for name, entry in solvers.items():
        if not isinstance(name, str) or not name.strip() or name in {"cw_ls", "cw_ls_raw"}:
            raise ValueError(f"invalid_solver_name:{name}")
        if isinstance(entry, dict) and entry.get("kind") == "parallel_merge_static":
            from tools.run_cvrp_v2_evolution import compile_native

            programs = entry.get("programs", [entry.get("program")])
            if (not isinstance(programs, list) or len(programs) not in (1, 3)
                    or any(not isinstance(program, str) for program in programs)
                    or len(set(programs)) != len(programs)):
                raise ValueError(f"invalid_frozen_solver:{name}")
            for program in programs:
                compile_native(program)
            result.append((name, _ParallelMergeStatic(tuple(programs))))
            continue
        if isinstance(entry, str):
            programs = (entry,)
        elif isinstance(entry, dict) and entry.get("kind") == "single":
            programs = (entry.get("program"),)
        elif (isinstance(entry, dict) and entry.get("kind") == "portfolio"
              and isinstance(entry.get("programs"), list) and len(entry["programs"]) == 3):
            programs = tuple(entry["programs"])
        else:
            raise ValueError(f"invalid_frozen_solver:{name}")
        for program in programs:
            if not isinstance(program, str):
                raise ValueError(f"invalid_frozen_solver:{name}")
            compile_program(program)
        result.append((name, programs))
    return tuple(result)


@dataclass(frozen=True)
class _Job:
    instance: dict
    convention: str
    fleet_mode: str
    roster: tuple
    iterations: tuple
    seed: int
    time_budget_ms: float | None


def _evaluate(job):
    item = job.instance
    arrays = prepare_instance_arrays(item, job.convention)
    exact = job.fleet_mode == "exact_k"
    target = int(item["k_vehicles"]) if exact else None
    reference = item.get("reference_objective")
    if exact and item.get("bks_routes") is not None:
        bks = _verify(item, item["bks_routes"], job.convention, target, "bks")
        if bks["tour_length"] != reference:
            raise ValueError(f"quality_official_bks_cost_mismatch:{item['instance_id']}")

    def result(routes, method, elapsed_ms, target_k, **details):
        verified = _verify(item, routes, job.convention, target_k, method)
        return {"tour_length": verified["tour_length"], "route_count": verified["route_count"],
                "solve_ms": elapsed_ms, **details}

    started = time.perf_counter()
    routes, cw_stats = solve_cw_relocate_2opt(*arrays, time_budget_ms=job.time_budget_ms)
    elapsed = (time.perf_counter() - started) * 1000
    results = {}
    if exact:
        results["cw_ls_raw"] = result(routes, "cw_ls_raw", elapsed, None)
        started = time.perf_counter()
        if len(routes) != target:
            routes = repair_exact_k(routes, *arrays, target)
        elapsed += (time.perf_counter() - started) * 1000
    results["cw_ls"] = result(routes, "cw_ls", elapsed, target,
                              budget_exhausted=cw_stats["budget_exhausted"])
    for name, programs in job.roster:
        if isinstance(programs, _ParallelMergeStatic):
            from agent_skill_loop.interface_design.templates import run_cvrp_parallel_merge_static_v1
            from tools.run_cvrp_v2_evolution import compile_native, run_native

            for method in _solver_names(name, job.iterations):
                members = []
                solve_ms = 0.0
                timed_out = False
                sanitized_nonfinite = False
                for program in programs.programs:
                    remaining_ms = None if job.time_budget_ms is None else max(0.0, job.time_budget_ms - solve_ms)
                    if members and remaining_ms == 0:
                        timed_out = True
                        break
                    started = time.perf_counter()
                    try:
                        with np.errstate(all="ignore"):
                            routes, stats = run_native(*arrays, program=program, time_budget_ms=remaining_ms)
                    except ValueError as exc:
                        if "nonfinite_hook_scores" not in str(exc):
                            raise
                        sanitized_nonfinite = True
                        raw_hook = compile_native(program)

                        def _safe_native_hook(*hook_args, _fn=raw_hook):
                            with np.errstate(all="ignore"):
                                vals = np.asarray(_fn(*hook_args), dtype=np.float64)
                            return np.nan_to_num(vals, nan=-1e30, neginf=-1e30, posinf=1e30)

                        routes, stats = run_cvrp_parallel_merge_static_v1(
                            *arrays, _safe_native_hook, time_budget_ms=remaining_ms,
                        )
                    # Apply the same external exact-fleet projection as for the CW baseline.
                    if exact and len(routes) != target:
                        routes = repair_exact_k(routes, *arrays, target)
                    elapsed = (time.perf_counter() - started) * 1000
                    solve_ms += elapsed
                    timed_out |= stats["budget_exhausted"]
                    members.append(result(routes, method, elapsed, target))
                winner = min(range(len(members)), key=lambda i: members[i]["tour_length"])
                results[method] = {**members[winner], "solve_ms": solve_ms,
                                   "construction_passes": len(members), "iterations_completed": 0,
                                   "budget_exhausted": timed_out, "winning_member": winner,
                                   "sanitized_nonfinite": sanitized_nonfinite}
            continue
        for method, iterations in zip(_solver_names(name, job.iterations), job.iterations, strict=True):
            members = []
            solve_ms = 0.0
            total_iterations = 0
            timed_out = False
            budgets = split_iterations(iterations, len(programs))
            for i, (program, count) in enumerate(zip(programs, budgets, strict=True)):
                remaining_ms = None if job.time_budget_ms is None else max(0.0, job.time_budget_ms - solve_ms)
                if i and remaining_ms == 0:
                    timed_out = True
                    break
                started = time.perf_counter()
                routes, stats = run_sisr_v2(
                    *arrays, program=program, max_iterations=count, fleet_mode=job.fleet_mode,
                    target_k=target, seed=job.seed, time_budget_ms=remaining_ms,
                )
                elapsed = (time.perf_counter() - started) * 1000
                solve_ms += elapsed
                total_iterations += stats["iterations_completed"]
                timed_out |= stats["budget_exhausted"]
                members.append(result(routes, method, elapsed, target))
            winner = min(range(len(members)), key=lambda i: members[i]["tour_length"])
            results[method] = {**members[winner], "solve_ms": solve_ms, "iteration_budget": iterations,
                               "iterations_completed": total_iterations, "budget_exhausted": timed_out,
                               "winning_member": winner}
    return {"instance_id": item["instance_id"], "size": len(item["demands"]),
            "target_k": target, "reference_kind": item.get("reference_kind"),
            "reference_objective": reference, "results": results}


def _warm():
    arrays = prepare_instance_arrays({
        "depot": [0, 0], "customer_coordinates": [[1, 0], [2, 1], [0, 1], [1, 2], [1, 1]],
        "demands": [1, 2, 1, 2, 2], "capacity": 4,
    })
    run_sisr_v2(*arrays, max_iterations=1)
    compile_program(THEOREM_A2_ANALYTICAL_PROGRAM)


def _summary(suite, rows, seed):
    reference = np.asarray([row["reference_objective"] for row in rows], dtype=float)
    bks = np.where([row["reference_kind"] == "best_known" for row in rows], reference, np.nan)
    has_bks = np.isfinite(bks)
    methods, timing, costs, budgets = {}, {}, {}, {}
    for method in rows[0]["results"]:
        values = [row["results"][method] for row in rows]
        costs[method] = np.asarray([value["tour_length"] for value in values])
        budgets[method] = values[0].get("iteration_budget")
        eq_gap, weighted_gap = _gaps(costs[method], bks)
        latency = [value["solve_ms"] for value in values]
        is_exact = suite["fleet_mode"] == "exact_k" and method != "cw_ls_raw"
        methods[method] = {
            "fleet_mode": "exact_k" if is_exact else "free_fleet",
            "total_tour_length": float(costs[method].sum()),
            "mean_instance_gap_pct": eq_gap,
            "weighted_gap_pct": weighted_gap,
            "exact_opt_hits": int(np.count_nonzero(costs[method] == bks)) if has_bks.any() else None,
            "exact_k_count": sum(v["route_count"] == row["target_k"] for v, row in zip(values, rows))
            if suite["fleet_mode"] == "exact_k" else None,
            "feasible_count": len(values),
            "iterations_completed": sum(v.get("iterations_completed", 0) for v in values),
            "budget_exhausted_count": sum(v.get("budget_exhausted", False) for v in values),
        }
        timing[method] = {"solve_ms_p50": float(np.median(latency)),
                          "solve_ms_p95": float(np.percentile(latency, 95))}
    comparisons = []
    names = [name for name in methods if name != "cw_ls_raw"]
    for i, method in enumerate(names):
        for baseline in names[:i]:
            if (baseline != "cw_ls" and budgets[method] is not None and budgets[baseline] is not None
                    and budgets[method] != budgets[baseline]):
                continue
            paired = paired_bootstrap_comparison(costs[method], costs[baseline],
                                                 n_boot=BOOTSTRAP_RESAMPLES, seed=seed)
            methods[method][f"paired_vs_{baseline}"] = paired
            comparisons.append(paired)
    comparisons.sort(key=lambda item: item["wilcoxon_signed_rank"]["p_two_sided"])
    adjusted = 0.0
    for i, comparison in enumerate(comparisons):
        raw_p = comparison["wilcoxon_signed_rank"]["p_two_sided"]
        adjusted = min(1.0, max(adjusted, (len(comparisons) - i) * raw_p))
        comparison["p_holm_wilcoxon"] = adjusted
    return {
        **{key: suite.get(key) for key in ("split", "role", "distance_convention", "fleet_mode",
                                         "data_manifest_hash", "reference_manifest_hash")},
        "n_instances": len(rows), "n_instances_with_bks": int(has_bks.sum()),
        "methods": methods, "timing_appendix": timing, "instances": rows,
    }


def evaluate_cvrp_v2(suites=(DEV_SUITE,), iterations=(500,), *, workers=DEFAULT_WORKERS,
                     seed=DEFAULT_SEED, time_budget_ms=None, allow_blind_final=False,
                     allow_final_test=False, solvers=None):
    if not suites or len(set(suites)) != len(suites):
        raise ValueError("cvrp_v2_suites_must_be_nonempty_and_unique")
    iterations = tuple(iterations)
    if not iterations or min(iterations) < 0 or len(set(iterations)) != len(iterations):
        raise ValueError("cvrp_v2_iteration_counts_must_be_unique_nonnegative")
    if workers < 1 or (time_budget_ms is not None and (not math.isfinite(time_budget_ms) or time_budget_ms < 0)):
        raise ValueError("invalid_cvrp_v2_evaluation_budget")
    # Apply every access lock before loading any suite or starting a worker.
    if FINAL_SUITE in suites and allow_blind_final is not True:
        raise PermissionError("blind_suite_locked")
    if HARD_LARGE_SUITE in suites and allow_final_test is not True:
        raise PermissionError("hard_large_suite_locked")
    loaded = {name: load_cvrp_v2_suite(name, allow_blind_final=allow_blind_final,
                                      allow_final_test=allow_final_test) for name in suites}
    roster = _roster(solvers)
    names = [method for name, _ in roster for method in _solver_names(name, iterations)]
    if len(set(names)) != len(names) or set(names) & {"cw_ls", "cw_ls_raw"}:
        raise ValueError("duplicate_cvrp_v2_solver_names")
    started = time.perf_counter()
    jobs = [_Job(item, suite["distance_convention"], suite["fleet_mode"], roster, iterations,
                 seed, time_budget_ms)
            for suite in loaded.values() for item in suite["instances"]]
    schedule = sorted(range(len(jobs)), key=lambda i: -len(jobs[i].instance["demands"]))
    worker_count = min(workers, len(jobs))
    _warm()
    if worker_count == 1:
        output = [_evaluate(jobs[i]) for i in schedule]
    else:
        with ProcessPoolExecutor(max_workers=worker_count, initializer=_warm) as pool:
            output = list(pool.map(_evaluate, (jobs[i] for i in schedule)))
    by_index = dict(zip(schedule, output, strict=True))
    rows = iter(by_index[i] for i in range(len(jobs)))
    summaries = {name: _summary(suite, [next(rows) for _ in suite["instances"]], seed)
                 for name, suite in loaded.items()}
    return {
        "schema_version": "cvrp-quality-benchmark/v2", "iterations": list(iterations),
        "seed": seed, "workers": worker_count, "time_budget_ms": time_budget_ms, "api_requests": 0,
        "bootstrap_resamples": BOOTSTRAP_RESAMPLES,
        "holm_family": "Unique solver pairs at matched iteration budgets or against CW within each suite",
        "exact_opt_hits_definition": "Exact objective matches to the published best-known value",
        "suites": summaries, "benchmark_wall_ms": (time.perf_counter() - started) * 1000,
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--suites", "--suite", nargs="+", default=[DEV_SUITE])
    parser.add_argument("--iters", nargs="+", type=int, default=[500])
    parser.add_argument("--workers", type=int, default=DEFAULT_WORKERS)
    parser.add_argument("--seed", type=int, default=DEFAULT_SEED)
    parser.add_argument("--time-budget-ms", type=float)
    parser.add_argument("--allow-blind-final", action="store_true")
    parser.add_argument("--allow-final-test", action="store_true")
    parser.add_argument("--solvers-json", type=Path)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args(argv)
    report = evaluate_cvrp_v2(
        args.suites, args.iters, workers=args.workers, seed=args.seed, time_budget_ms=args.time_budget_ms,
        allow_blind_final=args.allow_blind_final, allow_final_test=args.allow_final_test,
        solvers=json.loads(args.solvers_json.read_text(encoding="utf-8")) if args.solvers_json else None,
    )
    if args.output is None:
        print(json.dumps(report, indent=2, allow_nan=False))
    else:
        write_quality_report(args.output, report)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
