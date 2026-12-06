"""Matched-budget evolution and public evaluation for TSP and online bin packing."""

from __future__ import annotations

import json
import statistics
import time
from dataclasses import replace
from pathlib import Path

import numpy as np

from agent_skill_loop.client import load_local_env
from agent_skill_loop.cvrp_workbench.tsp_obp import (
    compute_tsp_distance_matrix,
    evaluate_obp_algorithm_on_instance,
    solve_tsp_nn_2opt,
    verify_tsp_solution,
)
from agent_skill_loop.interface_design.blind_eval_m3 import holm_bonferroni_adjust
from agent_skill_loop.interface_design.blind_eval_m32 import _public_record
from agent_skill_loop.interface_design.contracts import FrozenInterfaceSolver
from agent_skill_loop.interface_design.dynamic_eoh import run_dynamic_eoh_evolution
from agent_skill_loop.interface_design.planner import build_design_for_template
from agent_skill_loop.interface_design.runtime import evaluate_frozen_interface_solver
from agent_skill_loop.interface_design.session_baseline import load_dev_or_public_suite
from agent_skill_loop.interface_design.templates import get_template_spec
from agent_skill_loop.request_budget import PersistentRequestBudget
from research_agent.contracts import atomic_write_json, sha256_file, sha256_text
from tools.multi_task_mux import _session_lock
from tools.run_m31_cross_problem import _pair_metrics

BUDGET_MS = 500
REQUEST_CAP = 36
MODEL = "DeepSeek-V4.1-Flash"
SEEDS = (20261124, 20261125, 20261126)
TSP_KNN = "tsp_guided_insertion_knn_2opt"
OBP_DIMENSIONLESS = "obp_online_priority_v2"
ARMS = {
    "tsp_knn": ("tsp", TSP_KNN, "v2"),
    "tsp_blackbox_eoh": ("tsp", "tsp_constructive_step", "v1"),
    "obp_dimensionless": ("obp", OBP_DIMENSIONLESS, "v2"),
    "obp_blackbox_eoh": ("obp", "obp_online_priority", "v1"),
}
PUBLIC = {"tsp": {"tsp_ext_tsplib_euc2d": 18},
          "obp": {"obp_ext_eoh_weibull": 173, "obp_ext_bpplib": 70}}
BASELINES = {"tsp": ("tsp_nn_2opt",), "obp": ("obp_best_fit", "obp_first_fit")}
OUTPUT_DIRS = {"tsp": "exp2_tsp_knn", "obp": "exp3_obp_dimensionless"}


def _read(path: Path) -> dict:
    return json.loads(path.read_bytes())


def _public_suite(suite_id: str, expected: int, *, mock: bool = False) -> dict:
    suite = load_dev_or_public_suite(suite_id, split="heldout", role="diagnostic_interactive")
    instances = suite["instances"]
    if len(instances) != expected or len({row["instance_id"] for row in instances}) != expected:
        raise ValueError(f"unexpected_public_suite_coverage:{suite_id}")
    return {**suite, "instances": instances[:2]} if mock else suite


def cell_dir(output: Path, mode: str, arm: str, seed: int) -> Path:
    family = ARMS[arm][0]
    return output / OUTPUT_DIRS[family] / mode / "runs" / f"{arm}_s{seed}"


def run_cell(output: Path, arm: str, seed: int, *, mock: bool, endpoint: str, api_key_env: str) -> dict:
    family, template, version = ARMS[arm]
    mode = "mock" if mock else "live"
    directory = cell_dir(output, mode, arm, seed)
    directory.mkdir(parents=True, exist_ok=True)
    cap = 4 if mock else REQUEST_CAP
    run_id = f"supplement_{arm}_s{seed}_{mode}"
    binding = {"cell": run_id, "mode": mode, "cap": cap, "template": [template, version],
               "model": None if mock else MODEL, "endpoint": None if mock else endpoint,
               "operators": ["e1", "e2", "m1", "m2", "m3"], "solve_deadline_ms": BUDGET_MS,
               "template_source_sha256": get_template_spec(template, version).template_source_sha256}
    with _session_lock(directory):
        provenance = directory / "binding.json"
        if provenance.is_file() and _read(provenance) != binding:
            raise ValueError(f"evolution_binding_mismatch:{run_id}")
        atomic_write_json(provenance, binding)
        result_path = directory / "result.json"
        if result_path.is_file():
            return _read(result_path)
        task_dir = directory / "eoh"
        if (task_dir / "run.started").is_file():
            raise RuntimeError(f"unfinished_evolution_preserved_for_review:{run_id}")
        if not mock:
            load_local_env()
        budget = PersistentRequestBudget(directory / "requests.sqlite3", cap, run_id=run_id)
        result = run_dynamic_eoh_evolution(
            design=build_design_for_template(template, version, postprocess_mode="none", rationale="Matched supplement trial"),
            output_dir=task_dir, suite_id=f"{family}_m31_dev_36", max_instances=2 if mock else None,
            pop_size=2, n_pop=2 if mock else 100, max_sample_nums=cap, operators=tuple(binding["operators"]),
            search_seed=seed, instance_time_budget_ms=BUDGET_MS, solver_id=run_id, kb_release_id="disabled",
            display_name=arm, mode=mode, endpoint=endpoint, model=MODEL, api_key_env=api_key_env, max_requests=cap,
            request_timeout_s=90.0, wall_seconds=600.0 if mock else 14400.0, require_evolved=False,
            request_budget=budget,
        )
        usage = budget.summary()
        records = budget.request_records()
        measured = sum(row.get("input_tokens") is not None and row.get("output_tokens") is not None for row in records)
        spend = {"requests": usage["attempted_requests"], "sent_requests": sum(bool(r["sent_at_utc"]) for r in records),
                 "by_state": usage["by_state"], "by_purpose": usage["by_purpose"], "token_records": measured,
                 "known_prompt_tokens": usage["input_tokens"] if measured else None,
                 "known_completion_tokens": usage["output_tokens"] if measured else None}
        if not mock and spend["requests"] != REQUEST_CAP:
            raise RuntimeError(f"live_request_budget_not_exhausted:{run_id}:{spend['requests']}")
        report = {"binding": binding, "frozen_solver": result["frozen_solver"],
                  "winner_origin": "generated" if result["evolved_count"] else "stock_fallback",
                  "dev": {
            key: result[key] for key in ("baseline_objective", "best_objective", "evaluations_total",
                                         "evaluations_valid", "evolved_count", "eoh_status")},
                  "search_cost": spend, "artifacts": {"frozen_solver_sha256": sha256_file(Path(result["frozen_manifest_path"])),
                                                       "resource_ledger_sha256": sha256_file(Path(result["resource_ledger_path"]))}}
        atomic_write_json(result_path, report)
        return report


def _tsp_nn(instance: dict, distance_convention: str) -> dict:
    distances = compute_tsp_distance_matrix(instance["coordinates"], distance_convention=distance_convention)
    start = time.perf_counter()
    tour, meta = solve_tsp_nn_2opt(distances, time_budget_ms=BUDGET_MS)
    duration = (time.perf_counter() - start) * 1000
    result = verify_tsp_solution(instance, tour, distance_convention=distance_convention, expected_matrix=distances)
    return {**result, "objective": result["tour_length"], "solve_ms": duration,
            "completed": result["valid"] and not meta["budget_exhausted"],
            "budget_exhausted": meta["budget_exhausted"]}


def _evaluate(solver: str | FrozenInterfaceSolver, instance: dict, family: str, suite: dict) -> dict:
    distance = suite.get("distance_convention", "not_applicable")
    if isinstance(solver, FrozenInterfaceSolver):
        return evaluate_frozen_interface_solver(
            solver, instance, distance_convention=distance, vehicle_limit_policy="not_applicable",
            solve_deadline_ms=BUDGET_MS, outer_timeout_s=5.0, protocol_id=suite.get("protocol_id"),
        )
    if family == "tsp":
        return _tsp_nn(instance, distance)
    return evaluate_obp_algorithm_on_instance(solver, instance, time_budget_ms=BUDGET_MS)


def _row(instance: dict, result: dict, *, family: str) -> dict:
    if result.get("error_code") in {"worker_protocol", "worker_crash", "worker_start_failed"}:
        raise RuntimeError(f"benchmark_worker_failed:{instance['instance_id']}:{result['error_code']}")
    row = _public_record(instance, result)
    feasible = row["feasible"]
    returned = feasible and row["solve_ms"] is not None and row["solve_ms"] <= BUDGET_MS
    objective = row["objective"]
    row.update(
        strict_return=returned,
        natural_completion=row["completed"] and result.get("voluntary_anytime_return") is not True,
        voluntary_anytime_return=result.get("voluntary_anytime_return") is True,
        stop_reason=result.get("stop_reason"),
        feasible_incumbent_objective=objective,
        completed=returned,
        objective=objective if returned else None,
        penalized_objective=objective if returned else 2.0 * row["reference_objective"],
    )
    if family == "obp":
        row["capacity"] = instance["capacity"]
        if feasible and "item_to_bin" in result:
            row["assignment_sha256"] = sha256_text(json.dumps(result["item_to_bin"], separators=(",", ":")))
    return row


def _summary(rows: list[dict]) -> dict:
    completed = [row for row in rows if row["completed"]]
    latency = [row["solve_ms"] for row in rows if row["solve_ms"] is not None]
    return {"count": len(rows), "completion_rate": len(completed) / len(rows),
            "natural_completion_rate": sum(row["natural_completion"] for row in rows) / len(rows),
            "feasible_incumbent_rate": sum(row["feasible"] for row in rows) / len(rows),
            "mean_penalized_gap_pct": statistics.mean(100 * (row["penalized_objective"] / row["reference_objective"] - 1)
                                                      for row in rows),
            "mean_completed_gap_pct": statistics.mean(100 * (row["objective"] / row["reference_objective"] - 1)
                                                      for row in completed) if completed else None,
            "solve_ms_p50": float(np.percentile(latency, 50)) if latency else None,
            "solve_ms_p95": float(np.percentile(latency, 95)) if latency else None}


def _normalized_rows(rows: list[dict]) -> list[dict]:
    return [{**r, "objective": r["objective"] / r["reference_objective"] if r["completed"] else None,
             "penalized_objective": r["penalized_objective"] / r["reference_objective"]} for r in rows]


def _common_summary(rows: dict[str, list[dict]]) -> tuple[int, dict]:
    shared = [idx for idx, records in enumerate(zip(*rows.values(), strict=True))
              if all(r["completed"] for r in records)]
    return len(shared), {arm: _summary([values[idx] for idx in shared]) if shared else None
                         for arm, values in rows.items()}


def _capacity_check(solver: FrozenInterfaceSolver, suite: dict, rows: list[dict]) -> dict:
    results = {}
    for instance, row in zip(suite["instances"], rows, strict=True):
        capacity = instance["capacity"]
        per_capacity = results.setdefault(str(capacity), {"instances": 0, "feasible": 0,
                                                          "strict_returns": 0, "same_assignment_under_scaling": 0})
        per_capacity["instances"] += 1
        per_capacity["feasible"] += int(row["feasible"])
        per_capacity["strict_returns"] += int(row["strict_return"])
        if row["feasible"]:
            scaled = {**instance, "capacity": float(capacity) * 8, "items": [float(item) * 8 for item in instance["items"]]}
            rescaled = _row(scaled, _evaluate(solver, scaled, "obp", suite), family="obp")
            per_capacity["same_assignment_under_scaling"] += int(
                rescaled["strict_return"] and rescaled.get("assignment_sha256") == row["assignment_sha256"])
    return {"scale_factor": 8, "by_original_capacity": results, "all_feasible_and_scale_consistent": all(
        r["instances"] == r["strict_returns"] == r["same_assignment_under_scaling"] for r in results.values())}


def benchmark(output: Path, family: str, *, mock: bool) -> dict:
    mode = "mock" if mock else "live"
    seeds = SEEDS[:1] if mock else SEEDS
    arms = [arm for arm, (problem, _, _) in ARMS.items() if problem == family]
    solvers = {seed: {arm: _read(cell_dir(output, mode, arm, seed) / "result.json") for arm in arms} for seed in seeds}
    reports = {}
    for suite_id, expected in PUBLIC[family].items():
        suite = _public_suite(suite_id, expected, mock=mock)

        def rows_for(solver):
            return [_row(inst, _evaluate(solver, inst, family, suite), family=family) for inst in suite["instances"]]

        baselines = {name: rows_for(name) for name in BASELINES[family]}
        per_seed = {}
        for seed, cells in solvers.items():
            frozen = {arm: FrozenInterfaceSolver.from_dict(cell["frozen_solver"]) for arm, cell in cells.items()}
            rows = {**baselines, **{arm: rows_for(solver) for arm, solver in frozen.items()}}
            common_count, common = _common_summary(rows)
            stats = {arm: _summary(values) for arm, values in rows.items()}
            proposed = _normalized_rows(rows[arms[0]])
            comparisons = {other: _pair_metrics(proposed, _normalized_rows(records)) for other, records in rows.items()
                           if other != arms[0]}
            adjusted = holm_bonferroni_adjust([value["wilcoxon_p_two_sided"] for value in comparisons.values()])
            for value, p_value in zip(comparisons.values(), adjusted, strict=True):
                value["wilcoxon_p_holm"] = p_value
            per_seed[str(seed)] = {
                "overall": stats, "common_completed_count": common_count, "common_completed": common,
                "proposed_vs_comparator_on_normalized_objectives": comparisons,
                "search_cost": {arm: cell["search_cost"] for arm, cell in cells.items()},
                "records": rows,
            }
            if suite_id == "obp_ext_bpplib":
                per_seed[str(seed)]["capacity_check"] = _capacity_check(frozen[arms[0]], suite, rows[arms[0]])
                per_seed[str(seed)]["metrics_by_capacity"] = {
                    str(capacity): {name: _summary([r for r in records if r["capacity"] == capacity])
                                    for name, records in rows.items()}
                    for capacity in sorted({inst["capacity"] for inst in suite["instances"]})
                }
        aggregate = {}
        for arm in (*BASELINES[family], *arms):
            aggregate[arm] = {}
            for key in ("mean_penalized_gap_pct", "mean_completed_gap_pct", "completion_rate", "solve_ms_p50", "solve_ms_p95"):
                values = [row["overall"][arm][key] for row in per_seed.values() if row["overall"][arm][key] is not None]
                aggregate[arm][key] = {"mean": statistics.mean(values) if values else None,
                                       "sd": statistics.stdev(values) if len(values) > 1 else None}
        reports[suite_id] = {"instance_count": len(suite["instances"]), "per_seed": per_seed, "cross_seed": aggregate}
    result = {"schema_version": "supplement-cross-problem/v1", "mode": mode, "solve_deadline_ms": BUDGET_MS,
              "comparison_convention": "feasible strict solve-time return with preprocessing and verification excluded; failed returns scored at twice reference",
              "suites": reports}
    atomic_write_json(output / OUTPUT_DIRS[family] / mode / "benchmark.json", result)
    return result


def offline_tsp(root: Path, output: Path) -> dict:
    history = root / "experiments/milestone3_1"
    selection = _read(history / "m31_selection_report.json")
    winner = FrozenInterfaceSolver.from_dict(selection["lane_results"]["tsp_l2"]["winner"]["frozen_solver"])
    suite = _public_suite("tsp_ext_tsplib_euc2d", 18)
    template = get_template_spec(TSP_KNN, "v2")
    design = build_design_for_template(TSP_KNN, "v2", postprocess_mode="none", rationale="Frozen hook transfer")
    transferred = replace(winner, solver_id=f"{winner.solver_id}_knn_transfer", template_id=TSP_KNN,
                          template_version="v2", template_source_sha256=template.template_source_sha256,
                          design_sha256=design.design_sha256, hook_specs=template.hook_specs,
                          template_options=design.template_options)
    if winner.hook_code_sha256 != sha256_text(transferred.hook_code):
        raise ValueError("tsp_transfer_hook_source_mismatch")
    rows = {label: [_row(inst, _evaluate(solver, inst, "tsp", suite), family="tsp") for inst in suite["instances"]]
            for label, solver in (("historical_hook_original_template", winner), ("same_hook_knn_template", transferred),
                                  ("tsp_nn_2opt", "tsp_nn_2opt"))}
    index = _read(history / "m31_blind_unseal_index.json")["blind_runs"]["tsp"]
    old_report = history / "blind_72_tsp/m31_blind_evaluation.json"
    blind = _read(old_report)
    if (index["primary_solver_id"] != winner.solver_id or index["report_sha256"] != sha256_file(old_report)
            or index["suite_id"] != blind["suite_id"] or len(blind["records"]) != 72):
        raise ValueError("blind_tsp_record_identity_or_coverage_mismatch")
    common_count, common = _common_summary(rows)
    result = {"schema_version": "supplement-tsp-offline/v1", "api_calls": 0, "winner_solver_id": winner.solver_id,
              "winner_hook_sha256": winner.hook_code_sha256, "solve_deadline_ms": BUDGET_MS,
              "tsplib_18": {"metrics": {k: _summary(v) for k, v in rows.items()}, "records": rows,
                            "common_completed_count": common_count, "common_completed": common},
              "blind_72": {"status": "verified_previously_consumed_evaluation", "new_evaluation": False,
                           "report_sha256": sha256_file(old_report), "instance_count": 72,
                           "completed_count": sum(row["completed"] for row in blind["records"]),
                           "feasible_count": sum(row["feasible"] for row in blind["records"]),
                           "mean_completed_gap_pct": statistics.mean(
                               100 * (row["objective"] / row["reference_objective"] - 1) for row in blind["records"]
                               if row["completed"] and row["reference_objective"]),
                           "solve_ms_p50": float(np.percentile([r["solve_ms"] for r in blind["records"] if r["solve_ms"] is not None], 50)),
                           "solve_ms_p95": float(np.percentile([r["solve_ms"] for r in blind["records"] if r["solve_ms"] is not None], 95))}}
    atomic_write_json(output / OUTPUT_DIRS["tsp"] / "offline.json", result)
    return result


def offline_obp_check(output: Path) -> dict:
    """Exercise the dimensionless feature and deadline path with a fixed Best Fit hook."""
    spec = get_template_spec(OBP_DIMENSIONLESS, "v2")
    design = build_design_for_template(OBP_DIMENSIONLESS, "v2", postprocess_mode="none", rationale="Stock Best Fit check")
    code = spec.default_baseline_hook_code
    stock = FrozenInterfaceSolver(
        solver_id="supplement_dimensionless_stock_best_fit", display_name="Dimensionless Best Fit",
        problem_family="obp", paradigm=spec.paradigm, template_id=spec.template_id, template_version=spec.template_version,
        template_source_sha256=spec.template_source_sha256, postprocess_mode=design.postprocess_mode,
        template_options=dict(design.template_options), hook_name=spec.hook_name, hook_code=code,
        hook_code_sha256=sha256_text(code), design_sha256=design.design_sha256, origin_run="registered_stock_hook",
        kb_release_id="disabled", default_budget_ms=BUDGET_MS, protocol_id=spec.protocol_id, hook_specs=spec.hook_specs,
        hook_implementations={spec.hook_name: code},
    )
    path = output / OUTPUT_DIRS["obp"] / "offline_stock_check.json"
    result = {"schema_version": "supplement-obp-stock-check/v1", "api_calls": 0, "solve_deadline_ms": BUDGET_MS,
              "method": "fixed normalized Best Fit without evolution", "suites": {}}
    if path.is_file():
        prior = _read(path)
        if all(prior.get(k) == v for k, v in result.items() if k != "suites"):
            result["suites"] = prior["suites"]
    result["stock_hook_sha256"] = stock.hook_code_sha256
    result["dimensionless_template_sha256"] = stock.template_source_sha256
    result["published_eoh_comparator"] = "archived published rule, without supplement evolution"
    for suite_id, expected in PUBLIC["obp"].items():
        suite = _public_suite(suite_id, expected)
        evidence = result["suites"].get(suite_id)
        if evidence is None:
            rows = [_row(inst, _evaluate(stock, inst, "obp", suite), family="obp") for inst in suite["instances"]]
            evidence = {"overall": _summary(rows), "records": rows}
            if suite_id == "obp_ext_bpplib":
                evidence["capacity_check"] = _capacity_check(stock, suite, rows)
        elif [row["instance_id"] for row in evidence["records"]] != [row["instance_id"] for row in suite["instances"]]:
            raise ValueError(f"stock_check_coverage_mismatch:{suite_id}")
        if "controls" not in evidence:
            controls = {arm: [_row(inst, _evaluate(arm, inst, "obp", suite), family="obp") for inst in suite["instances"]]
                        for arm in (*BASELINES["obp"], "eoh_obp_f1")}
            n_common, common = _common_summary({"fixed_dimensionless_best_fit": evidence["records"], **controls})
            evidence.update(controls={arm: {"records": rows, "overall": _summary(rows)} for arm, rows in controls.items()},
                            common_completed_count=n_common, common_completed=common)
        result["suites"][suite_id] = evidence
    atomic_write_json(path, result)
    return result
