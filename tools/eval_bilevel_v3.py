"""Select config-bound V3 candidates and compare each seed on public final suites."""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import sys
import tempfile
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
from contextlib import nullcontext
from functools import lru_cache
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

import numpy as np

from agent_skill_loop.bilevel_v3 import task_adapters
from agent_skill_loop.bilevel_v3.outer_orchestrator import archive_sha256
from agent_skill_loop.bilevel_v3.solver_spaces import SolverConfig, normalize_problem_family
from agent_skill_loop.cvrp_workbench.protocol import prepare_instance_arrays, verify_cvrp_solution
from agent_skill_loop.cvrp_workbench.tsp_obp import compute_tsp_distance_matrix, verify_tsp_solution
from agent_skill_loop.interface_design.blind_eval import paired_bootstrap_comparison
from agent_skill_loop.interface_design.blind_eval_m3 import holm_bonferroni_adjust
from agent_skill_loop.interface_design.obp_v2 import verify_obp_v2
from research_agent.contracts import atomic_write_text
from tools.eval_cvrp_v2 import load_cvrp_v2_suite
from tools.eval_obp_v2 import load_obp_v2_suite
from tools.eval_tsp_quality import load_tsp_quality_suite

DEV_SUITES = {
    "cvrp": "cvrp_v2_dev_30", "tsp": "tsp_m31_dev_36", "online_bin_packing": "obp_v2_dev_32",
}
SELECT_SUITES = {
    "cvrp": "cvrp_v2_select_36", "tsp": "tsp_m31_select_36", "online_bin_packing": "obp_v2_select_32",
}
_ABP_SUITE = "cvrp_ext_cvrplib_abp_74"
_PUBLIC_CVRP_ACCEPTANCE = "cvrp_final_accept_120"
_BPPLIB_SUITE = "obp_ext_bpplib"
_BASELINE_FILES = {
    "cvrp": {
        _ABP_SUITE: "cvrp_v2_final_abp_eohs.json",
        "cvrp_ext_cvrplib_x_100": "cvrp_v2_final_setx.json",
        "cvrp_ext_eohs_256": "cvrp_v2_final_abp_eohs.json",
        _PUBLIC_CVRP_ACCEPTANCE: "cvrp_v2_final_blind_hard.json",
        "cvrp_hard_large_60": "cvrp_v2_final_blind_hard.json",
    },
    "tsp": dict.fromkeys(
        ("tsp_ext_tsplib_euc2d", "tsp_ext_eohs_128", "tsp_quality_independent_72"),
        "tsp_v2_final_eval.json",
    ),
    "online_bin_packing": {
        "obp_stream_independent_60": "obp_v2_final_independent_60.json",
        "obp_ext_eoh_weibull": "obp_v2_final_weibull_173.json",
        _BPPLIB_SUITE: "obp_v2_final_bpplib_70.json",
    },
}
FINAL_SUITES = {task: tuple(files) for task, files in _BASELINE_FILES.items()}
_FINAL_TEST_LOCKS = {"cvrp_hard_large_60", "tsp_quality_independent_72", "obp_stream_independent_60"}
_SELECT_ITERATIONS = {"cvrp": 120, "tsp": 100, "online_bin_packing": None}
BASELINE_DIR = REPO / "experiments" / "quality_v2"
BOOTSTRAP_RESAMPLES = 10_000
_SOLVER_ERRORS = (ValueError, TypeError, ArithmeticError, RuntimeError, IndexError, SyntaxError)


def load_suite(task, suite_id):
    """Load a whitelisted V2 suite with the access flag its registry requires."""
    task = normalize_problem_family(task)
    if suite_id not in (DEV_SUITES[task], SELECT_SUITES[task], *FINAL_SUITES[task]):
        raise ValueError("suite_not_registered_for_task")
    allow_final = suite_id in _FINAL_TEST_LOCKS
    if task == "cvrp":
        return load_cvrp_v2_suite(
            suite_id, allow_blind_final=suite_id == _PUBLIC_CVRP_ACCEPTANCE,
            allow_final_test=allow_final,
        )
    if task == "tsp":
        return load_tsp_quality_suite(suite_id, allow_final_test=allow_final)
    return load_obp_v2_suite(suite_id, allow_final_test=allow_final)


def _suite_cases(suite, suite_id, phase):
    allowed = {"select", "selection"} if phase == "select" else {"heldout"}
    if phase == "final" and suite_id == "obp_stream_independent_60":
        allowed = {"independent"}
    if suite.get("suite_id") != suite_id or suite.get("split") not in allowed:
        raise ValueError(f"unexpected_{phase}_suite_protocol:{suite_id}")
    cases = suite["instances"]
    ids = [case["instance_id"] for case in cases]
    if not ids or not all(isinstance(i, str) and i for i in ids) or len(ids) != len(set(ids)):
        raise ValueError(f"invalid_suite_instance_ids:{suite_id}")
    return cases


def _evaluate_case(task, case, config, hook, *, convention, fleet_mode, iterations, seed, check_scale):
    if task == "cvrp":
        target = case["k_vehicles"] if fleet_mode == "exact_k" else None
        arrays = prepare_instance_arrays(case, convention)
        routes, metadata = task_adapters.run_cvrp_configured(
            *arrays, config=config, program=hook, max_iterations=iterations, seed=seed,
            fleet_mode=fleet_mode, target_k=target,
        )
        result = verify_cvrp_solution(
            case, routes, distance_convention=convention,
            vehicle_limit_policy="strict_max_vehicles" if target is not None else "unconstrained",
        )
        if not result["valid"] or (target is not None and result["route_count"] != target):
            raise ValueError("invalid_cvrp_solution")
        objective = result["tour_length"]
        if not math.isclose(objective, metadata["tour_length"], rel_tol=1e-12, abs_tol=1e-12):
            raise ValueError("cvrp_objective_mismatch")
        return {"objective": objective, "route_count": result["route_count"], "target_k": target}
    if task == "tsp":
        matrix = compute_tsp_distance_matrix(case["coordinates"], distance_convention=convention)
        tour, metadata = task_adapters.run_tsp_configured(
            matrix, hook, config=config, template_options={"max_iterations": iterations, "seed": seed},
        )
        result = verify_tsp_solution(case, tour, distance_convention=convention, expected_matrix=matrix)
        if not result["valid"]:
            raise ValueError("invalid_tsp_solution")
        objective = result["tour_length"]
        if not math.isclose(objective, metadata["best_cost"], rel_tol=1e-12, abs_tol=1e-12):
            raise ValueError("tsp_objective_mismatch")
        return {"objective": objective}
    items, capacity = case["items"], case["capacity"]
    assignments, metadata = task_adapters.run_obp_configured(items, capacity, hook, config=config)
    result = verify_obp_v2(items, capacity, assignments, action_space=metadata["action_space"])
    if not result["valid"]:
        raise ValueError("invalid_obp_solution")
    row = {"objective": result["bins_used"]}
    if check_scale:
        scaled_items, scaled_capacity = tuple(weight * 8 for weight in items), capacity * 8
        try:
            scaled, scaled_metadata = task_adapters.run_obp_configured(
                scaled_items, scaled_capacity, hook, config=config,
            )
            scaled_result = verify_obp_v2(
                scaled_items, scaled_capacity, scaled, action_space=scaled_metadata["action_space"],
            )
            row.update(
                scale_8x_valid=scaled_result["valid"],
                scale_8x_decision_invariant=assignments == scaled,
            )
        except _SOLVER_ERRORS as exc:
            row.update(scale_8x_valid=False, scale_8x_error_type=type(exc).__name__)
    return row


def _coverage(rows):
    completed = [row["objective"] for row in rows if row["status"] == "completed"]
    return {"instance_count": len(rows), "completed_count": len(completed),
            "total_objective": math.fsum(completed) if completed else None,
            "completion_rate": len(completed) / len(rows)}


@lru_cache(maxsize=32)
def _worker_compile(task, config_json, program):
    config = SolverConfig.from_dict(json.loads(config_json))
    return config, task_adapters.compile_configured_program(task, config, program)


def _eval_case_worker(payload):
    task, case, config_json, program, convention, fleet_mode, iterations, seed, check_scale = payload
    row = {"instance_id": case["instance_id"]}
    try:
        config, hook = _worker_compile(task, config_json, program)
        with np.errstate(all="ignore"):
            details = _evaluate_case(
                task, case, config, hook, convention=convention, fleet_mode=fleet_mode,
                iterations=iterations, seed=seed, check_scale=check_scale,
            )
        objective = details["objective"]
        if not math.isfinite(objective) or objective < 0:
            raise ValueError("invalid_objective")
    except _SOLVER_ERRORS as exc:
        return {**row, "status": "failed", "error_type": type(exc).__name__}
    return {**row, **details, "status": "completed"}


def _case_size(case):
    if "demands" in case:
        return len(case["demands"])
    if "coordinates" in case:
        return len(case["coordinates"])
    return len(case.get("items", ()))


def evaluate_candidate(task, candidate, suite, cases, *, seed, eval_workers, iterations, fleet_mode=None, pool=None):
    """Evaluate exactly the candidate's recorded program and configuration."""
    config = SolverConfig.from_dict(candidate["solver_config"])
    if config.problem_family != task:
        raise ValueError("candidate_task_mismatch")
    hook = task_adapters.compile_configured_program(task, config, candidate["program"])
    convention = suite.get("distance_convention", "euc_2d_float")
    check_scale = suite["suite_id"] == _BPPLIB_SUITE

    def run_case(case):
        row = {"instance_id": case["instance_id"]}
        try:
            with np.errstate(all="ignore"):
                details = _evaluate_case(
                    task, case, config, hook, convention=convention, fleet_mode=fleet_mode,
                    iterations=iterations, seed=seed, check_scale=check_scale,
                )
            objective = details["objective"]
            if not math.isfinite(objective) or objective < 0:
                raise ValueError("invalid_objective")
        except _SOLVER_ERRORS as exc:
            return {**row, "status": "failed", "error_type": type(exc).__name__}
        return {**row, **details, "status": "completed"}

    if pool is None and eval_workers == 1:
        rows = list(map(run_case, cases))
    elif pool is not None or (task in {"cvrp", "tsp"} and len(cases) >= 8 and (iterations or 0) >= 100):
        config_json = json.dumps(config.to_dict(), sort_keys=True)
        order = sorted(range(len(cases)), key=lambda i: _case_size(cases[i]), reverse=True)
        payloads = [
            (task, cases[i], config_json, candidate["program"], convention, fleet_mode, iterations, seed, check_scale)
            for i in order
        ]
        executor = nullcontext(pool) if pool is not None else ProcessPoolExecutor(max_workers=min(eval_workers, len(cases)))
        with executor as process_pool:
            computed = list(process_pool.map(_eval_case_worker, payloads))
        rows = [None] * len(cases)
        for idx, row in zip(order, computed, strict=True):
            rows[idx] = row
    else:
        with ThreadPoolExecutor(max_workers=eval_workers) as pool:
            rows = list(pool.map(run_case, cases))
    coverage = _coverage(rows)
    metrics = {**coverage, "score": coverage["total_objective"], "rows": rows}
    if check_scale:
        checked = [row["scale_8x_decision_invariant"] for row in rows if "scale_8x_decision_invariant" in row]
        passed = sum(row.get("scale_8x_valid") is True and row.get("scale_8x_decision_invariant") is True
                     for row in rows)
        metrics.update(
            scale_8x_checked=len(checked), scale_8x_exact_matches=sum(checked),
            scale_invariance_passed=passed, scale_invariance_total=len(cases),
            scale_invariance_ok=passed == len(cases),
        )
    return metrics


def _read_json(path):
    return json.loads(path.read_text(encoding="utf-8-sig"))


def _write_json(path, payload):
    atomic_write_text(path, json.dumps(payload, ensure_ascii=False, indent=2, allow_nan=False) + "\n")


def _write_selection(path, report):
    # Publish a complete report and fail atomically if another writer got there first.
    with tempfile.TemporaryDirectory(prefix=".select-", dir=path.parent) as temp_dir:
        staged = Path(temp_dir) / path.name
        _write_json(staged, report)
        os.link(staged, path)


def _candidate_key(row):
    return row["solver_config"]["config_id"], hashlib.sha256(row["program"].encode("utf-8")).hexdigest()


def _load_archive(run_dir, task):
    checkpoint = run_dir / "checkpoint_state.json"
    if not checkpoint.is_file():
        raise ValueError("run_search_incomplete")
    state = _read_json(checkpoint)
    if state.get("search_complete") is not True or state.get("pending_call") is not None:
        raise ValueError("run_search_incomplete")
    entries = state["archive"]
    digest = archive_sha256(entries)
    if state.get("archive_sha256") != digest:
        raise ValueError("archive_sha256_mismatch")
    identity = state["identity"]
    seed = identity["seed"]
    if identity["task"] != task or type(seed) is not int or seed < 0:
        raise ValueError("archive_identity_mismatch")
    return identity, entries, digest


def _shortlist(task, entries, top_k):
    rows = {}
    for entry in entries:
        config = SolverConfig.from_dict(entry["solver_config"])
        score = entry["dev_metrics"]["score"]
        program = entry["program"]
        if config.problem_family != task or not isinstance(program, str) or not program.strip():
            raise ValueError("invalid_archived_candidate")
        if not math.isfinite(score):
            continue
        key = _candidate_key(entry)
        if key not in rows or score < rows[key]["dev_metrics"]["score"]:
            rows[key] = entry
    return sorted(rows.values(), key=lambda row: (row["dev_metrics"]["score"], _candidate_key(row)))[:top_k]


def _selection_rank(row):
    metrics = row["select_metrics"]
    return (-metrics["completed_count"],
            metrics["score"] if metrics["score"] is not None else math.inf, _candidate_key(row))


def _suite_sha256(suite):
    return hashlib.sha256(
        json.dumps(suite, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")
    ).hexdigest()


def select_champion(task, run_dir, *, top_k=None, eval_workers, max_instances=None):
    """Rank archived candidates on the selection suite and persist the report."""
    path = run_dir / "select_evaluation.json"
    if path.exists():
        raise FileExistsError(path)
    identity, entries, archive_digest = _load_archive(run_dir, task)
    shortlist = _shortlist(task, entries, top_k)
    if not shortlist:
        raise ValueError("no_finite_archived_candidates")
    suite_id = SELECT_SUITES[task]
    suite = load_suite(task, suite_id)
    suite_digest = _suite_sha256(suite)
    full_cases = _suite_cases(suite, suite_id, "select")
    cases = full_cases[:max_instances]
    iterations = _SELECT_ITERATIONS[task]
    fleet_mode = suite.get("fleet_mode", "free_fleet") if task == "cvrp" else None
    executor = nullcontext()
    if task in {"cvrp", "tsp"} and eval_workers > 1 and len(cases) >= 8 and (iterations or 0) >= 100:
        executor = ProcessPoolExecutor(max_workers=min(eval_workers, len(cases)))
    with executor as pool:
        evaluated = [
            {**candidate, "select_metrics": evaluate_candidate(
                task, candidate, suite, cases, seed=identity["seed"], eval_workers=eval_workers,
                iterations=iterations, fleet_mode=fleet_mode, pool=pool,
            )}
            for candidate in shortlist
        ]
    evaluated.sort(key=_selection_rank)
    for rank, row in enumerate(evaluated, 1):
        row["rank"] = rank
    best = evaluated[0]
    report = {
        "phase": "select", "task": task, "seed": identity["seed"], "identity": identity,
        "archive_sha256": archive_digest, "select_suite_sha256": suite_digest,
        "suite": suite_id, "iterations": iterations, "fleet_mode": fleet_mode, "top_k": top_k,
        "instance_count": len(cases), "suite_instance_count": len(full_cases),
        "truncated": len(cases) < len(full_cases), "candidates": evaluated,
        "champion": best if best["select_metrics"]["completed_count"] == len(cases) else None,
    }
    _write_selection(path, report)
    if report["champion"] is None:
        raise ValueError("no_candidate_completed_selection_suite")
    return report


def _read_selection(task, run_dir):
    path = run_dir / "select_evaluation.json"
    if not path.is_file():
        raise FileNotFoundError(f"selection_required_before_final:{path}")
    report = _read_json(path)
    identity, entries, digest = _load_archive(run_dir, task)
    if report.get("archive_sha256") != digest:
        raise ValueError("selection_archive_changed")
    suite_id = SELECT_SUITES[task]
    suite_digest = _suite_sha256(load_suite(task, suite_id))
    if report.get("select_suite_sha256") != suite_digest:
        raise ValueError("selection_suite_changed")
    candidates = report["candidates"]
    champion = report["champion"]
    if (report["phase"] != "select" or report["task"] != task or report["identity"] != identity
            or report["seed"] != identity["seed"] or report["suite"] != suite_id
            or report["truncated"] or report["instance_count"] != report["suite_instance_count"]
            or not candidates or not champion or champion != min(candidates, key=_selection_rank)
            or champion["select_metrics"]["completed_count"] != report["suite_instance_count"]):
        raise ValueError("invalid_or_truncated_selection_report")
    expected = {_candidate_key(row) for row in _shortlist(task, entries, report["top_k"])}
    if expected != {_candidate_key(row) for row in candidates}:
        raise ValueError("selection_archive_changed")
    archive_row = next(row for row in entries if _candidate_key(row) == _candidate_key(champion))
    if champion["solver_config"] != archive_row["solver_config"] or champion["program"] != archive_row["program"]:
        raise ValueError("selection_champion_binding_mismatch")
    return report


def _baseline_data(task, suite_id, suite):
    path = BASELINE_DIR / _BASELINE_FILES[task][suite_id]
    raw = path.read_bytes()
    data = json.loads(raw.decode("utf-8-sig"))
    file_info = {"path": path.relative_to(REPO).as_posix(), "sha256": hashlib.sha256(raw).hexdigest(),
                 "evaluator_seed": data.get("seed")}
    entries, modes = {}, {}
    if task == "online_bin_packing":
        if data["suite"] != suite_id or data["split"] != suite["split"]:
            raise ValueError(f"baseline_suite_protocol_mismatch:{suite_id}")
        for solver in data["instances"]:
            name = solver["solver"]
            entries[name] = {row["instance_id"]: row["bins_used"] for row in solver["results"]
                             if row["bins_used"] is not None}
        return entries, modes, None, file_info

    reference = data["suites"][suite_id]
    for key in ("split", "distance_convention", "data_manifest_hash", "reference_manifest_hash", "content_hash"):
        if key in reference and reference[key] != suite.get(key):
            raise ValueError(f"baseline_suite_protocol_mismatch:{suite_id}:{key}")
    if task == "cvrp":
        (iterations,) = data["iterations"]
        modes = {name: summary["fleet_mode"] for name, summary in reference["methods"].items()}
        method_key = "results"
    else:
        iterations = data["max_iterations"]
        method_key = "solvers"
    for case in reference["instances"]:
        for method, row in case[method_key].items():
            if row["tour_length"] is not None:
                entries.setdefault(method, {})[case["instance_id"]] = row["tour_length"]
    return entries, modes, iterations, file_info


def _adjust_holm(contrasts):
    values = [row["wilcoxon_signed_rank"]["p_two_sided"] for row in contrasts]
    if values:
        for row, p in zip(contrasts, holm_bonferroni_adjust(values), strict=True):
            row["p_holm_wilcoxon"] = p


def compare_baselines(candidate_objectives, baseline_objectives, *, seed):
    """Pair by instance ID and adjust the supplied family of comparisons."""
    comparisons = {}
    for name, baseline in sorted(baseline_objectives.items()):
        common = sorted(candidate_objectives.keys() & baseline.keys())
        if not common:
            continue
        candidate = [candidate_objectives[case] for case in common]
        peer = [baseline[case] for case in common]
        if not all(math.isfinite(value) and value >= 0 for value in (*candidate, *peer)):
            raise ValueError(f"invalid_paired_objective:{name}")
        report = paired_bootstrap_comparison(candidate, peer, n_boot=BOOTSTRAP_RESAMPLES, seed=seed)
        baseline_run_seed = re.search(r"_s(\d+)$", name)
        comparisons[name] = {
            **report, "seed": seed, "baseline_run_seed": int(baseline_run_seed[1]) if baseline_run_seed else None,
            "bootstrap_resamples": BOOTSTRAP_RESAMPLES,
            "common_completed": {"count": len(common), "candidate_total": math.fsum(candidate),
                                 "baseline_total": math.fsum(peer)},
            "overall": {"candidate_completed": len(candidate_objectives), "baseline_completed": len(baseline),
                        "candidate_total": math.fsum(candidate_objectives.values()),
                        "baseline_total": math.fsum(baseline.values())},
        }
    _adjust_holm(list(comparisons.values()))
    return comparisons


def evaluate_final(task, run_dir, selection=None, *, eval_workers):
    """Replay only the recorded selection champion for one candidate seed."""
    stored_selection = _read_selection(task, run_dir)
    if selection is not None and stored_selection != selection:
        raise ValueError("selection_report_changed")
    selection = stored_selection
    seed, champion = selection["seed"], selection["champion"]
    suites, adjustment_family = {}, []
    for suite_id in FINAL_SUITES[task]:
        suite = load_suite(task, suite_id)
        cases = _suite_cases(suite, suite_id, "final")
        baselines, baseline_modes, iterations, file_info = _baseline_data(task, suite_id, suite)
        evaluator_seed = file_info["evaluator_seed"] if task in ("cvrp", "tsp") else seed
        if type(evaluator_seed) is not int or evaluator_seed < 0:
            raise ValueError(f"invalid_baseline_evaluator_seed:{suite_id}")
        primary_mode = suite.get("fleet_mode") if task == "cvrp" else None
        if suite_id == _ABP_SUITE and primary_mode != "exact_k":
            raise ValueError("cvrp_fixed_fleet_protocol_mismatch")
        modes = (primary_mode, "free_fleet") if suite_id == _ABP_SUITE else (primary_mode,)
        case_ids = {case["instance_id"] for case in cases}
        protocols = {}
        for fleet_mode in modes:
            metrics = evaluate_candidate(
                task, champion, suite, cases, seed=evaluator_seed, eval_workers=eval_workers,
                iterations=iterations, fleet_mode=fleet_mode,
            )
            objectives = {row["instance_id"]: row["objective"] for row in metrics["rows"]
                          if row["status"] == "completed"}
            comparable = {
                name: {case: value for case, value in baseline.items() if case in case_ids}
                for name, baseline in baselines.items()
                if fleet_mode is None or baseline_modes[name] == fleet_mode
            }
            comparisons = compare_baselines(objectives, comparable, seed=seed)
            adjustment_family.extend(comparisons.values())
            protocols[fleet_mode or "registered"] = {
                "fleet_mode": fleet_mode, "metrics": metrics, "comparisons": comparisons,
                "baselines_without_common_completed": sorted(comparable.keys() - comparisons.keys()),
            }
        suites[suite_id] = {
            "split": suite["split"], "role": suite.get("role", suite.get("suite_role")),
            "distance_convention": suite.get("distance_convention"), "iterations": iterations,
            "frozen_baseline": file_info, "primary_protocol": primary_mode or "registered",
            "protocols": protocols,
        }
        if task == "online_bin_packing" and suite_id == _BPPLIB_SUITE:
            suites[suite_id]["scale_invariance"] = {
                key: metrics[key]
                for key in ("scale_invariance_passed", "scale_invariance_total", "scale_invariance_ok")
            }
    _adjust_holm(adjustment_family)
    report = {
        "phase": "final", "task": task, "seed": seed, "identity": selection["identity"],
        "champion": champion, "bootstrap_resamples": BOOTSTRAP_RESAMPLES,
        "holm_family": "All final suite, protocol, and frozen baseline contrasts within this run seed",
        "holm_comparison_count": len(adjustment_family), "suites": suites,
    }
    _write_json(run_dir / "final_evaluation.json", report)
    return report


def _map_runs(jobs, evaluate, workers):
    # Divide the worker budget between independent seeds and cases within each seed.
    seed_workers = min(len(jobs), workers)
    if seed_workers == 1:
        return [evaluate(job, workers) for job in jobs]
    case_workers = workers // seed_workers
    with ThreadPoolExecutor(max_workers=seed_workers) as pool:
        return list(pool.map(lambda job: evaluate(job, case_workers), jobs))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--task", required=True, choices=("cvrp", "tsp", "obp", "online_bin_packing"))
    parser.add_argument("--run-dir", type=Path, action="extend", nargs="+", required=True)
    parser.add_argument("--phase", choices=("select", "final", "all"), default="select")
    parser.add_argument("--top-k", type=int, help="Limit selection to the top N dev candidates")
    parser.add_argument("--eval-workers", type=int, default=1)
    parser.add_argument("--max-instances", type=int, help="Limit the selection suite for a smoke check")
    parser.add_argument("--output-json", type=Path)
    args = parser.parse_args(argv)
    if (args.top_k is not None and args.top_k < 1) or args.eval_workers < 1:
        parser.error("--top-k and --eval-workers must be positive")
    if args.max_instances is not None and (args.phase != "select" or args.max_instances < 1):
        parser.error("--max-instances requires --phase select and a positive value")

    task = normalize_problem_family(args.task)
    run_dirs = [path.resolve() for path in args.run_dir]
    if len(set(run_dirs)) != len(run_dirs):
        parser.error("--run-dir values must identify distinct runs")
    if args.output_json is not None and args.output_json.resolve() in {
        path / "select_evaluation.json" for path in run_dirs
    }:
        parser.error("--output-json must differ from each run's select_evaluation.json")
    if args.phase in ("select", "all"):
        def select_run(run_dir, workers):
            return select_champion(
                task, run_dir, top_k=args.top_k, eval_workers=workers, max_instances=args.max_instances,
            )

        selections = _map_runs(run_dirs, select_run, args.eval_workers)
    else:
        selections = [None] * len(run_dirs)
    if args.phase in ("final", "all"):
        def final_run(job, workers):
            run_dir, selection = job
            return evaluate_final(task, run_dir, selection, eval_workers=workers)

        reports = _map_runs(list(zip(run_dirs, selections, strict=True)), final_run, args.eval_workers)
    else:
        reports = selections
    if args.output_json is not None:
        payload = reports[0] if len(reports) == 1 else {
            "phase": args.phase, "task": task,
            "runs": [{"run_dir": str(path), "report": report}
                     for path, report in zip(run_dirs, reports, strict=True)],
        }
        _write_json(args.output_json, payload)
    for run_dir, report in zip(run_dirs, reports, strict=True):
        print(f"{report['phase']} seed={report['seed']} {run_dir / (report['phase'] + '_evaluation.json')}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
