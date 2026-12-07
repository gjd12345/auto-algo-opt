"""Run the three preregistered policies and evaluate only frozen selections."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import random
import sqlite3
import statistics
import time
from dataclasses import replace
from pathlib import Path

from agent_skill_loop.cvrp_workbench.runner import evaluate_algorithm_on_instance
from agent_skill_loop.file_lock import exclusive_file_lock
from agent_skill_loop.interface_design.contracts import FrozenInterfaceSolver
from agent_skill_loop.interface_design.math_closed_loop import diagnose_bottlenecks
from agent_skill_loop.interface_design.planner import build_design_for_template
from agent_skill_loop.interface_design.runtime import evaluate_frozen_interface_solver, resolve_problem_adapter
from agent_skill_loop.interface_design.session_bridge import _summarize_records_for_checkpoint
from agent_skill_loop.interface_design.templates import get_template_spec
from agent_skill_loop.interface_design.timed_cvrp import bilevel_timed_options
from agent_skill_loop.milestone_checkpoint import (
    export_sealed_checkpoints,
    get_run_wall_offset_seconds,
    initialize_milestone_schedule,
    set_run_wall_offset_seconds,
    try_seal_draining_checkpoints,
)
from agent_skill_loop.request_budget import PersistentRequestBudget
from research_agent.contracts import AgentConfig
from research_agent.loop import plan_bilevel_round
from research_agent.tools.session_tools import SessionRunnerTool

from . import ARMS, PROTOCOL, PROTOCOL_SHA256, REPO, SEEDS, STATIC, TEMPLATES, cell_id, digest, publish_once, read_json, sha256_file
from . import analysis, custody

TIMING = PROTOCOL["timing"]
PROVIDER = PROTOCOL["provider"]
ELIGIBLE_STATES = {"eligible_champion", "underfilled_prefix"}
NEUTRAL_DIRECTION = "Evolve the selected scoring hook using the verified development feedback."


def arm_b_schedule(seed: int) -> list[str]:
    salted = hashlib.sha256(f"bilevel-v1:arm-b:{seed}".encode()).digest()
    rng = random.Random(int.from_bytes(salted, "big"))
    schedule = [TEMPLATES[rng.randrange(len(TEMPLATES))] for _ in range(PROTOCOL["live"]["rounds"])]
    if schedule != PROTOCOL["random_schedule"][str(seed)]:
        raise ValueError("arm_b_schedule_disagrees_with_protocol")
    return schedule


def load_provider_key(path: Path = REPO / ".env") -> None:
    """Import only the pinned key from .env, preserving the shell's value."""
    name = PROVIDER["api_key_env"]
    if name not in os.environ and path.is_file():
        for line in path.read_text(encoding="utf-8-sig").splitlines():
            key, separator, value = line.strip().removeprefix("export ").partition("=")
            if separator and key.strip() == name:
                stripped = value.strip()
                if len(stripped) >= 2 and stripped[0] == stripped[-1] and stripped[0] in {"'", '"'}:
                    stripped = stripped[1:-1]
                os.environ.setdefault(name, stripped)
                break
    if not os.environ.get(name, "").strip():
        raise RuntimeError(f"missing_model_credential:{name}")
    os.environ["AGENT_SKILL_SKIP_DOTENV"] = "1"
    os.environ.pop("AGENT_SKILL_M2_MOCK", None)


def offline_environment() -> None:
    os.environ["AGENT_SKILL_SKIP_DOTENV"] = "1"
    os.environ.pop(PROVIDER["api_key_env"], None)


def canonical_solver(template_id: str) -> FrozenInterfaceSolver:
    template = get_template_spec(template_id, PROTOCOL["template_version"])
    design = build_design_for_template(template_id, PROTOCOL["template_version"], postprocess_mode=TIMING["postprocess"])
    design = replace(design, template_options={**design.template_options, **bilevel_timed_options()})
    adapter = resolve_problem_adapter(template, problem_family=design.problem_family)
    return FrozenInterfaceSolver(
        solver_id=f"canonical_{template_id}", display_name=f"Canonical {template_id}",
        problem_family=design.problem_family, paradigm=design.paradigm, template_id=template_id,
        template_version=design.template_version, template_source_sha256=template.template_source_sha256,
        postprocess_mode=design.postprocess_mode, template_options=design.template_options,
        hook_name=design.hook_name, hook_code=design.baseline_hook_code, hook_code_sha256=design.baseline_hook_sha256,
        design_sha256=design.design_sha256, origin_run="bilevel_canonical", kb_release_id="",
        default_budget_ms=TIMING["training_ms"], protocol_id=adapter.protocol_id,
        hook_specs=template.hook_specs, hook_implementations=design.hook_implementations,
    )


def checked_solver(raw: dict) -> FrozenInterfaceSolver:
    solver = FrozenInterfaceSolver.from_dict(raw)
    if (solver.template_id not in TEMPLATES or solver.template_version != PROTOCOL["template_version"]
            or solver.postprocess_mode != TIMING["postprocess"]
            or solver.default_budget_ms != TIMING["training_ms"]
            or solver.problem_family != "cvrp"
            or any(solver.template_options.get(key) != value for key, value in bilevel_timed_options().items())):
        raise ValueError("frozen_solver_protocol_mismatch")
    return solver


def solve(solver: FrozenInterfaceSolver, instance: dict, suite: dict, deadline: int) -> dict:
    result = evaluate_frozen_interface_solver(
        solver, instance, distance_convention=suite["distance_convention"],
        vehicle_limit_policy="unconstrained", solve_deadline_ms=deadline,
        capture_timed_incumbents=True, enforce_wall_deadline=True,
    )
    if result.get("error_code") in {"worker_protocol", "worker_crash", "worker_start_failed"}:
        raise RuntimeError(f"bilevel_worker_failure:{result['error_code']}")
    if any(result.get(key) != value for key, value in bilevel_timed_options().items()):
        raise ValueError("timed_evaluation_receipt_mismatch")
    return result


def _project_dev(record: dict) -> dict:
    keys = ("instance_id", "status", "objective", "solve_ms", "solve_censored", "valid", "completed",
            "returned_before_deadline", "feasible_before_deadline", "feasible_before_deadline_objective",
            "feasible_before_deadline_ms", "first_feasible_before_deadline_ms", "postprocess_ms")
    return {key: record.get(key) for key in keys}


def _baseline_artifact(cell: Path, suite: dict, *, suite_sha: str) -> dict:
    path = cell / "canonical_dev.json"
    if path.exists():
        cached = read_json(path)
        if cached["suite_sha256"] != suite_sha:
            raise ValueError("canonical_dev_suite_mismatch")
        for template_id, row in cached["templates"].items():
            if checked_solver(row["solver"]).hook_code_sha256 != canonical_solver(template_id).hook_code_sha256:
                raise ValueError("canonical_hook_receipt_mismatch")
        return cached["templates"]
    templates = {}
    for template_id in TEMPLATES:
        solver = canonical_solver(template_id)
        records = [_project_dev(solve(solver, inst, suite, TIMING["training_ms"])) for inst in suite["instances"]]
        templates[template_id] = {
            "solver": solver.to_dict(), "records": records,
            "metrics": _summarize_records_for_checkpoint(
                suite["instances"], records, dev_suite_hash=suite_sha,
                solve_budget_ms=TIMING["training_ms"], timed_profile=True,
            ),
        }
    publish_once(path, {"suite_sha256": suite_sha, "templates": templates})
    return templates


def _settled_candidates(ledger: Path, run_id: str) -> list[dict]:
    with sqlite3.connect(ledger.as_uri() + "?mode=ro", uri=True) as conn:
        conn.row_factory = sqlite3.Row
        return [dict(row) for row in conn.execute(
            """SELECT global_ordinal, code_sha256, settled_at_utc, attempt_token, dev_all_feasible,
                      dev_completion_rate, dev_penalized_mean, solver_manifest_json, eval_id
               FROM candidate_provenance WHERE run_id=? AND eligible=1 AND solver_manifest_json IS NOT NULL
               ORDER BY global_ordinal""", (run_id,))]


def _fitness(row: dict):
    return -int(row["dev_all_feasible"]), -row["dev_completion_rate"], row["dev_penalized_mean"]


def _winner(candidates: list[dict], through: int, *, template_id: str | None = None) -> dict:
    eligible = [row for row in candidates if row["global_ordinal"] <= through and
                (template_id is None or json.loads(row["solver_manifest_json"])["template_id"] == template_id)]
    return min(eligible, key=lambda row: (*_fitness(row), row["global_ordinal"], row["code_sha256"]))


def _make_diagnostics(suite: dict, suite_sha: str, templates: dict, candidates: list[dict],
                      request_rows: list[dict]) -> dict:
    rows = []
    slots = {row["idx"]: row["round_slot"] for row in request_rows}
    refs = {inst["instance_id"]: inst["reference_objective"] for inst in suite["instances"]}
    for template_id in TEMPLATES:
        base = templates[template_id]
        best = [row for row in candidates if row["global_ordinal"] > 0 and
                json.loads(row["solver_manifest_json"])["template_id"] == template_id]
        base_metrics = base["metrics"]
        base_rank = (-int(base_metrics["all_feasible"]), -base_metrics["completion_rate"],
                     base_metrics["penalized_mean_objective"])
        candidate = min(best, key=lambda row: (*_fitness(row), row["global_ordinal"], row["code_sha256"])) if best else None
        if candidate is not None and _fitness(candidate) < base_rank:
            # Score the frozen candidate with the same dev-only timed evaluator. No model transport.
            solver = checked_solver(json.loads(candidate["solver_manifest_json"]))
            records = [_project_dev(solve(solver, inst, suite, TIMING["training_ms"])) for inst in suite["instances"]]
            source_slot = slots[candidate["global_ordinal"]]
        else:
            records, source_slot = base["records"], 0
        objectives = {r["instance_id"]: r["feasible_before_deadline_objective"] for r in records
                      if r["feasible_before_deadline"] is True and r["status"] in {"ok", "infeasible"}}
        latencies = analysis.quantiles(
            (r["solve_ms"] for r in records if r["solve_ms"] is not None and not r["solve_censored"]
             and r["solve_ms"] <= TIMING["training_ms"]), n=len(records), deadline=TIMING["training_ms"])
        slices = diagnose_bottlenecks(suite["instances"], objectives, distance_convention=suite["distance_convention"])
        gaps = [value / refs[key] - 1 for key, value in objectives.items() if value is not None]
        rows.append({"id": f"{template_id}:all", "template_id": template_id, "slice": "all", "n": len(records),
                     "valid_count": sum(r["valid"] is True for r in records),
                     "feasible_count": len(objectives), "strict_count": sum(r["returned_before_deadline"] is True for r in records),
                     "mean_relative_gap": statistics.mean(gaps) if gaps else None,
                     "p50_ms": latencies["p50_ms"], "p95_ms": latencies["p95_ms"], "source_slot": source_slot})
        rows.extend({"id": f"{template_id}:{row['cluster']}", "template_id": template_id,
                     "slice": row["cluster"], "n": row["count"], "mean_radial_gap": row["mean_gap_to_R_layer"],
                     "source_slot": source_slot} for row in slices["slices"][:3])
    return {"suite_id": custody.DEV, "suite_sha256": suite_sha, "rows": rows}


def _mock_plan(round_id: int) -> list[str | None]:
    template = (STATIC, TEMPLATES[3], STATIC, TEMPLATES[2], STATIC)[round_id - 1]
    response = json.dumps({"template_id": template, "direction": "Improve residual capacity fit.",
                           "hypothesis": "Capacity-aware scoring reduces distance on development slices.",
                           "rationale": "Use the supplied feasible incumbent and route cost counts.",
                           "cited_rows": [f"{template}:all"]})
    return [None, response] if round_id == 2 else [response]


def _config(mode: str, arm: str, seed: int, output: Path, suite_sha: str,
            rate_card: dict | None, template: str | None = None) -> AgentConfig:
    inner = PROTOCOL["inner"]
    return AgentConfig(
        run_id=f"{cell_id(arm, seed)}_{template}" if template else cell_id(arm, seed),
        output_dir=str(output), arm_id=f"bilevel_{arm}", mode=mode, bilevel_enabled=True,
        bilevel_dev_suite_sha256=suite_sha,
        max_rounds=PROTOCOL[mode]["rounds"], total_request_cap=PROTOCOL[mode]["total_requests"],
        outer_requests_per_round_cap=PROTOCOL["arms"][arm]["outer_per_round"], outer_reflect_cap=0,
        eoh_pop_size=inner["pop_size"], eoh_n_pop=inner["n_pop"], eoh_max_sample_nums=inner["max_sample_nums"],
        instance_time_budget_ms=TIMING["training_ms"], allowed_templates=TEMPLATES,
        allowed_postprocess_modes=(TIMING["postprocess"],), initial_template_id=template or STATIC,
        initial_postprocess_mode=TIMING["postprocess"], planner_model=PROVIDER["model"], eoh_model=PROVIDER["model"],
        endpoint=PROVIDER["endpoint"], api_key_env=PROVIDER["api_key_env"], search_seed=seed,
        dev_suite_id=custody.DEV, dev_instance_count=24, use_benchmark_dev_suite=True, eval_dev_suite=False,
        memory_enabled=False, kb_enabled=False, tools_enabled=False, inject_static_kb_clues=False,
        memory_online_writeback_enabled=False, archive_feedback_enabled=False,
        checkpoint_budgets=tuple(PROTOCOL[mode]["checkpoints"]), strict_checkpoint_barriers=True,
        request_timeout_s=inner["request_timeout_s"], wall_seconds=inner["wall_seconds"],
        candidate_timeout_s=inner["candidate_timeout_s"], rate_card=rate_card["rates"] if rate_card else None,
        rate_card_version=rate_card["version"] if rate_card else None,
    )


def _round_choice(cell: Path, arm: str, seed: int, round_id: int, *, decision_config: AgentConfig,
                  budget: PersistentRequestBudget, suite: dict, suite_sha: str, templates: dict,
                  candidates: list[dict], prior: list[dict]) -> dict:
    fixed = STATIC if arm == "A" else arm_b_schedule(seed)[round_id - 1]
    if arm != "C":
        return {"template_id": fixed, "direction": NEUTRAL_DIRECTION, "hypothesis": "Dev fitness may improve.",
                "rationale": "Fixed static policy." if arm == "A" else "Preregistered seeded draw.", "fallback": False}
    path = cell / "diagnostics" / f"round_{round_id:02}.json"
    if not path.exists():
        publish_once(path, _make_diagnostics(suite, suite_sha, templates, candidates, budget.request_records()))
    diagnostics = read_json(path)
    return plan_bilevel_round(
        config=decision_config, budget=budget, round_id=round_id, diagnostics=diagnostics,
        previous_template=prior[-1]["choice"]["template_id"] if prior else None,
        receipt_path=cell / "decisions" / f"round_{round_id:02}.json",
        mock_responses=_mock_plan(round_id) if decision_config.mode == "mock" else (),
    )


def _hit(candidates: list[dict], requests: list[dict], baseline: dict,
         *, matched: dict | None = None) -> dict:
    threshold = PROTOCOL["selection"]["first_improvement_tolerance"]
    for row in sorted(candidates, key=lambda item: (item["settled_at_utc"] or "", item["global_ordinal"])):
        if not row["global_ordinal"]:
            continue
        compare = baseline
        if matched is not None:
            template = json.loads(row["solver_manifest_json"])["template_id"]
            metric = matched[template]["metrics"]
            compare = {"dev_all_feasible": metric["all_feasible"], "dev_completion_rate": metric["completion_rate"],
                       "dev_penalized_mean": metric["penalized_mean_objective"]}
        fitness, reference = _fitness(row), _fitness(compare)
        if fitness[:2] < reference[:2] or (fitness[:2] == reference[:2] and fitness[2] < reference[2] - threshold):
            at_settlement = max((r["idx"] for r in requests if r["created_at_utc"] <= row["settled_at_utc"]), default=0)
            return {"requests": max(at_settlement, row["global_ordinal"]), "origin_ordinal": row["global_ordinal"],
                    "censored": False}
    return {"requests": len(requests), "origin_ordinal": None, "censored": True}


def run_search(root: Path, *, mode: str, arm: str, seed: int, rate_card: dict | None = None) -> dict:
    ident = cell_id(arm, seed)
    cell = root / "cells" / ident
    spec = PROTOCOL[mode]
    _, commitment_sha = custody.read_commitment(root, mode, for_search=True)
    suite = custody.load_search_suite()
    suite_sha = suite["data_manifest_hash"]
    binding = {"mode": mode, "arm": arm, "seed": seed, "protocol_sha256": PROTOCOL_SHA256,
               "blind_commitment_sha256": commitment_sha, "dev_suite_sha256": suite_sha,
               "timed_options": bilevel_timed_options(), "provider": PROVIDER, "rate_card": rate_card}
    with exclusive_file_lock(cell / "cell.lock", busy="bilevel_cell_already_running"):
        publish_once(cell / "binding.json", binding)
        finished_path = cell / "search_result.json"
        if finished_path.exists():
            return read_json(finished_path)
        if mode == "live":
            load_provider_key()
        else:
            offline_environment()
        ledger = cell / "request_budget.sqlite3"
        budget = PersistentRequestBudget(
            ledger, spec["total_requests"], run_id=ident, checkpoint_budgets=spec["checkpoints"],
            strict_checkpoint_barriers=True, record_candidate_provenance=True,
            slot_policy={"slots": spec["rounds"], "requests_per_slot": spec["round_requests"],
                         "outer_per_slot": PROTOCOL["arms"][arm]["outer_per_round"]},
        )
        prior_wall = get_run_wall_offset_seconds(ledger, ident)
        wall_start = time.monotonic()
        templates = _baseline_artifact(cell, suite, suite_sha=suite_sha)
        initialize_milestone_schedule(
            ledger, run_id=ident, checkpoint_budgets=spec["checkpoints"],
            baseline_solver=templates[STATIC]["solver"], baseline_dev_eval=templates[STATIC]["metrics"],
            dev_suite_hash=suite_sha, solve_budget_ms=TIMING["training_ms"], policy_meta=binding,
        )
        decision_config = _config(mode, arm, seed, cell, suite_sha, rate_card)
        rounds: list[dict] = []
        for round_id in range(1, spec["rounds"] + 1):
            receipt = cell / "rounds" / f"round_{round_id:02}.json"
            if receipt.exists():
                rounds.append(read_json(receipt))
                continue
            if budget.used >= spec["total_requests"]:
                raise RuntimeError("global_budget_exhausted_before_scheduled_round")
            budget.activate_slot(round_id)
            before = budget.used
            choice = _round_choice(cell, arm, seed, round_id, decision_config=decision_config, budget=budget,
                                   suite=suite, suite_sha=suite_sha, templates=templates,
                                   candidates=_settled_candidates(ledger, ident), prior=rounds)
            template = choice["template_id"]
            visit = 1 + sum(row["choice"]["template_id"] == template for row in rounds)
            if template not in TEMPLATES:
                raise ValueError("selected_template_not_preregistered")
            config = _config(mode, arm, seed, cell / "templates" / template, suite_sha, rate_card, template)
            tool = SessionRunnerTool(run_dir=Path(config.output_dir), config=config, budget=budget)
            result = tool.run_round(round_id=visit, template_id=template, postprocess_mode=TIMING["postprocess"],
                                    direction=choice["direction"], hypothesis=choice["hypothesis"],
                                    rationale=choice["rationale"], eval_dev_suite=False, bilevel_slot=round_id,
                                    is_final_round=round_id == spec["rounds"])
            if not result.get("evaluation_facts"):
                raise RuntimeError(f"planned_session_round_did_not_produce_evidence:{result.get('completion_reason')}")
            charged = [r for r in budget.request_records() if r["round_slot"] == round_id]
            facts = result["evaluation_facts"]
            row = {"round": round_id, "visit": visit, "choice": choice,
                   "requests_before": charged[0]["idx"] - 1 if charged else before,
                   "requests_after": budget.used, "usage": analysis.usage(charged),
                   "diagnostics_sha256": sha256_file(cell / "diagnostics" / f"round_{round_id:02}.json") if arm == "C" else None,
                   "session_status": result["session_status"], "completion_reason": result.get("completion_reason"),
                   "population_snapshot": facts.get("population_snapshot"),
                   "evaluation_sha256": digest(facts)}
            if arm == "C":
                diagnostics = read_json(cell / "diagnostics" / f"round_{round_id:02}.json")["rows"]
                comparable = {r["template_id"]: r["mean_relative_gap"] for r in diagnostics
                              if r["slice"] == "all" and r["mean_relative_gap"] is not None}
                if comparable:
                    rank = sorted(comparable, key=lambda item: (comparable[item], item))
                    row["predecision_dev_rank"] = rank.index(template) + 1 if template in rank else None
                    row["predecision_dev_regret"] = (comparable[template] - comparable[rank[0]]) if template in rank else None
                    row["best_predecision_dev_template"] = rank[0]
            publish_once(receipt, row)
            rounds.append(row)
            set_run_wall_offset_seconds(ledger, ident, prior_wall + time.monotonic() - wall_start)
        records = budget.request_records()
        if any(r["state"] in {"reserved", "sent"} for r in records):
            raise RuntimeError("unfinished_model_requests")
        wall = prior_wall + time.monotonic() - wall_start
        try_seal_draining_checkpoints(ledger, ident, wall_elapsed_seconds=wall)
        exported = export_sealed_checkpoints(ledger, ident, cell / "checkpoints")
        candidates = _settled_candidates(ledger, ident)
        checkpoint_receipts = []
        for cutoff in spec["checkpoints"]:
            prefix = min(cutoff, len(records))
            winner = _winner(candidates, prefix)
            state = "underfilled_prefix"
            checkpoint_path = cell / "checkpoints" / f"frozen_checkpoint_{cutoff}.json"
            if prefix == cutoff:
                checkpoint = read_json(checkpoint_path)
                if (checkpoint["settled_through_ordinal"] != cutoff
                        or checkpoint["winner_source_ordinal"] != winner["global_ordinal"]):
                    raise ValueError("settled_checkpoint_selection_mismatch")
                state = checkpoint["eligibility_status"]
                if state != "eligible_champion" or not exported:
                    raise ValueError("no_eligible_settled_checkpoint")
            checkpoint_receipts.append({
                "checkpoint": cutoff, "settled_through_ordinal": prefix, "eligibility_status": state,
                "winner_source_ordinal": winner["global_ordinal"], "frozen_solver": json.loads(winner["solver_manifest_json"]),
                "checkpoint_file_sha256": sha256_file(checkpoint_path) if prefix == cutoff else None,
                "request_prefix_sha256": digest([r for r in records if r["idx"] <= prefix]),
            })
        result = {**binding, "rounds": rounds, "requests": len(records), "usage": analysis.usage(records),
                  "wall_seconds": round(wall, 6), "checkpoints": checkpoint_receipts,
                  "first_improvement": _hit(candidates, records, candidates[0]),
                  "first_matched_template_improvement": _hit(candidates, records, candidates[0], matched=templates)}
        publish_once(finished_path, result)
        return result


def freeze(root: Path, mode: str) -> str:
    _, commitment_sha = custody.read_commitment(root, mode)
    cells = []
    roster_path = root / "frozen_roster.json"
    for arm in ARMS:
        for seed in SEEDS:
            ident = cell_id(arm, seed)
            path = root / "cells" / ident / "search_result.json"
            cell = read_json(path)
            if (cell.get("mode") != mode or cell.get("arm") != arm or cell.get("seed") != seed
                    or cell.get("protocol_sha256") != PROTOCOL_SHA256
                    or cell.get("blind_commitment_sha256") != commitment_sha or cell.get("provider") != PROVIDER
                    or cell.get("timed_options") != bilevel_timed_options()):
                raise ValueError("cell_identity_mismatch")
            if [r["round"] for r in cell["rounds"]] != list(range(1, PROTOCOL[mode]["rounds"] + 1)):
                raise ValueError("cell_round_roster_mismatch")
            if [r["checkpoint"] for r in cell["checkpoints"]] != PROTOCOL[mode]["checkpoints"]:
                raise ValueError("cell_checkpoint_roster_mismatch")
            for row in cell["checkpoints"]:
                solver = checked_solver(row["frozen_solver"])
                if arm == "A" and solver.template_id != STATIC:
                    raise ValueError("fixed_arm_template_mismatch")
                if not 0 <= row["winner_source_ordinal"] <= row["settled_through_ordinal"] <= row["checkpoint"]:
                    raise ValueError("candidate_outside_settled_prefix")
                if row["settled_through_ordinal"] != min(cell["requests"], row["checkpoint"]):
                    raise ValueError("checkpoint_prefix_accounting_mismatch")
                if row["eligibility_status"] not in ELIGIBLE_STATES:
                    raise ValueError("unverified_checkpoint_selection")
                if row["settled_through_ordinal"] == row["checkpoint"]:
                    frozen = path.parent / "checkpoints" / f"frozen_checkpoint_{row['checkpoint']}.json"
                    if row["checkpoint_file_sha256"] != sha256_file(frozen):
                        raise ValueError("checkpoint_receipt_hash_mismatch")
            if arm != "C" and cell["usage"]["outer"]["attempts"] != 0:
                raise ValueError("baseline_arm_used_outer_model")
            cells.append({"id": ident, "arm": arm, "seed": seed, "checkpoints": cell["checkpoints"],
                          "dev_suite_sha256": cell["dev_suite_sha256"], "rate_card": cell["rate_card"],
                          "search_result_sha256": sha256_file(path)})
    if len({cell["dev_suite_sha256"] for cell in cells}) != 1 or len({digest(cell["rate_card"]) for cell in cells}) != 1:
        raise ValueError("cell_development_or_rate_identity_mismatch")
    return publish_once(roster_path, {
        "schema": "bilevel-frozen-roster/v1", "mode": mode, "protocol_sha256": PROTOCOL_SHA256,
        "blind_commitment_sha256": commitment_sha, "timed_options": bilevel_timed_options(),
        "canonical_solvers": {template: canonical_solver(template).to_dict() for template in TEMPLATES},
        "cells": cells,
    })


def read_roster(root: Path, mode: str, *, expected_sha256: str | None = None) -> tuple[dict, str]:
    path = root / "frozen_roster.json"
    if mode == "live" and expected_sha256 is None:
        raise ValueError("live_evaluation_requires_frozen_roster_sha256")
    data = path.read_bytes()
    roster_sha = hashlib.sha256(data).hexdigest()
    if expected_sha256 is not None and roster_sha != expected_sha256:
        raise ValueError("frozen_roster_hash_mismatch")
    roster = json.loads(data)
    if (roster.get("schema") != "bilevel-frozen-roster/v1" or roster.get("mode") != mode
            or roster.get("protocol_sha256") != PROTOCOL_SHA256 or roster.get("timed_options") != bilevel_timed_options()):
        raise ValueError("frozen_roster_protocol_mismatch")
    expected_cells = [(arm, seed, cell_id(arm, seed)) for arm in ARMS for seed in SEEDS]
    if [(cell["arm"], cell["seed"], cell["id"]) for cell in roster["cells"]] != expected_cells:
        raise ValueError("frozen_roster_does_not_cover_all_nine_cells")
    if set(roster["canonical_solvers"]) != set(TEMPLATES):
        raise ValueError("frozen_roster_canonical_pool_mismatch")
    for template, raw in roster["canonical_solvers"].items():
        if checked_solver(raw).to_dict() != canonical_solver(template).to_dict():
            raise ValueError("frozen_roster_canonical_seed_mismatch")
    for cell in roster["cells"]:
        if [row["checkpoint"] for row in cell["checkpoints"]] != PROTOCOL[mode]["checkpoints"]:
            raise ValueError("frozen_roster_checkpoints_mismatch")
        for row in cell["checkpoints"]:
            checked_solver(row["frozen_solver"])
    return roster, roster_sha


def _targeted(instance: dict, suite: dict) -> tuple[dict, dict]:
    free = dict(instance)
    target = free.get("k_vehicles")
    target_source = "manifest_k_vehicles"
    if target is None:
        target = free.get("max_vehicles")
        target_source = "manifest_max_vehicles"
    reference = free["reference_objective"]
    reference_kind = free.get("reference_kind")
    if target is None:
        nn = evaluate_algorithm_on_instance(
            "nn", free, distance_convention=suite["distance_convention"],
            vehicle_limit_policy="unconstrained", enforce_wall_deadline=False, record_trace=False,
        )
        if nn.get("valid") is not True or nn.get("tour_length") is None:
            raise ValueError("exact_k_nearest_neighbor_reference_failed")
        target, reference, reference_kind = nn["route_count"], nn["tour_length"], "solver_reference"
        target_source = "nearest_neighbor_route_count"
    if isinstance(target, bool) or int(target) != target or target < 1:
        raise ValueError("invalid_frozen_exact_k_target")
    free.update(k_vehicles=int(target), exact_k_target_source=target_source)
    return free, {**free, "reference_objective": reference, "reference_kind": reference_kind}


def _evaluation_rows(roster: dict, suites: list[dict], *, suite_kind: str, mode: str) -> tuple[list[dict], list[dict]]:
    rows, canon_rows = [], []
    solvers = {(cell["seed"], cell["arm"], row["checkpoint"]): checked_solver(row["frozen_solver"])
               for cell in roster["cells"] for row in cell["checkpoints"]}
    canonical = {template: checked_solver(raw) for template, raw in roster["canonical_solvers"].items()}
    for suite in suites:
        suite_id = suite["suite_id"]
        for index, instance in enumerate(suite["instances"]):
            free, exact = _targeted(instance, suite)
            for deadline in TIMING["offline_ms"]:
                for template_id, solver in canonical.items():
                    raw = solve(solver, free, suite, deadline)
                    for fleet, spec in zip(analysis.FLEETS, (free, exact), strict=True):
                        canon_rows.append({"suite": suite_kind, "template_id": template_id, "deadline_ms": deadline,
                                           "fleet": fleet, **analysis.score_projection(
                                               spec, raw, fleet=fleet, deadline_ms=deadline, suite_id=suite_id)})
                for seed in SEEDS:
                    for cutoff in PROTOCOL[mode]["checkpoints"]:
                        # Each matched block uses a rotating arm order on the same host.
                        rotation = (index + SEEDS.index(seed) + PROTOCOL[mode]["checkpoints"].index(cutoff)) % len(ARMS)
                        for arm in ARMS[rotation:] + ARMS[:rotation]:
                            raw = solve(solvers[seed, arm, cutoff], free, suite, deadline)
                            for fleet, spec in zip(analysis.FLEETS, (free, exact), strict=True):
                                rows.append({"arm": arm, "seed": seed, "checkpoint": cutoff, "suite": suite_kind,
                                             "deadline_ms": deadline, "fleet": fleet, **analysis.score_projection(
                                                 spec, raw, fleet=fleet, deadline_ms=deadline, suite_id=suite_id)})
    return rows, canon_rows


def evaluate(root: Path, *, mode: str, suite_kind: str, roster_sha: str | None, custody_dir: Path | None) -> None:
    offline_environment()
    roster, pinned_sha = read_roster(root, mode, expected_sha256=roster_sha)
    if mode == "live" and suite_kind == "all":
        raise ValueError("run_live_public_and_blind_under_separate_evaluation_invocations")
    if suite_kind == "public" and custody_dir is not None:
        raise ValueError("public_evaluation_does_not_use_custody")
    for lane in ("blind", "public") if suite_kind == "all" else (suite_kind,):
        path = root / f"scores_{lane}.json"
        with exclusive_file_lock(root / f"evaluate_{lane}.lock", busy="bilevel_evaluation_busy"):
            if path.exists():
                if read_json(path)["roster_sha256"] != pinned_sha:
                    raise ValueError("existing_scores_do_not_match_frozen_roster")
                continue
            if lane == "blind":
                suites = [custody.open_blind(root, mode=mode, roster=roster, custody_dir=custody_dir)]
            else:
                suites = custody.load_public_suites() if mode == "live" else [
                    custody.mock_suite(suite_id) for suite_id in custody.PUBLIC]
            rows, canonical = _evaluation_rows(roster, suites, suite_kind=lane, mode=mode)
            publish_once(path, {"suite": lane, "mode": mode, "roster_sha256": pinned_sha,
                                "rows": rows, "canonical_rows": canonical})


def _retrospective(scores: list[dict]) -> list[dict]:
    groups: dict[tuple[str, int, str, str], list[float]] = {}
    for row in scores:
        objective = row["feasible_before_deadline"]
        value = objective if objective is not None else 2 * row["reference"]
        for suite in (row["suite"], row["source_suite"]) if row["suite"] == "public" else (row["suite"],):
            key = (suite, row["deadline_ms"], row["fleet"], row["template_id"])
            groups.setdefault(key, []).append(100 * (value / row["reference"] - 1))
    output = []
    endpoints = sorted({key[:3] for key in groups})
    for suite, deadline, fleet in endpoints:
        means = {template_id: statistics.mean(groups[suite, deadline, fleet, template_id]) for template_id in TEMPLATES}
        output.append({"suite": suite, "deadline_ms": deadline, "fleet": fleet,
                       "best_template": min(means, key=lambda template_id: (means[template_id], template_id)),
                       "canonical_penalized_relative_gaps": means})
    return output


def report(root: Path, mode: str) -> dict:
    offline_environment()
    roster_sha = sha256_file(root / "frozen_roster.json")
    roster, _ = read_roster(root, mode, expected_sha256=roster_sha)
    scores, canonical, resources = [], [], []
    for lane in ("blind", "public"):
        part = read_json(root / f"scores_{lane}.json")
        if part["roster_sha256"] != roster_sha or part["suite"] != lane or part["mode"] != mode:
            raise ValueError("score_roster_or_mode_mismatch")
        if lane == "blind":
            commitment, _ = custody.read_commitment(root, mode)
            expected_ids = (
                {row["instance_id"] for row in commitment["instances"]}
                if mode == "live"
                else {row["instance_id"] for row in custody.mock_suite(custody.BLIND, blind=True)["instances"]}
            )
        else:
            public_suites = (
                custody.load_public_suites()
                if mode == "live"
                else [custody.mock_suite(suite_id) for suite_id in custody.PUBLIC]
            )
            expected_ids = {row["instance_id"] for suite in public_suites for row in suite["instances"]}
        expected_blocks = {
            (cutoff, deadline, fleet, seed, arm)
            for cutoff in PROTOCOL[mode]["checkpoints"]
            for deadline in TIMING["offline_ms"]
            for fleet in analysis.FLEETS
            for seed in SEEDS
            for arm in ARMS
        }
        seen_blocks: dict[tuple, set[str]] = {}
        for row in part["rows"]:
            block = (row["checkpoint"], row["deadline_ms"], row["fleet"], row["seed"], row["arm"])
            seen_blocks.setdefault(block, set()).add(row["instance_id"])
        if set(seen_blocks) != expected_blocks or any(ids != expected_ids for ids in seen_blocks.values()):
            raise ValueError(f"incomplete_score_roster:{lane}")
        scores.extend(part["rows"])
        canonical.extend(part["canonical_rows"])
    for cell in roster["cells"]:
        path = root / "cells" / cell["id"] / "search_result.json"
        if sha256_file(path) != cell["search_result_sha256"]:
            raise ValueError("search_result_hash_mismatch")
        result = read_json(path)
        keys = ("arm", "seed", "requests", "usage", "wall_seconds", "rounds", "first_improvement",
                "first_matched_template_improvement", "rate_card")
        resources.append({key: result[key] for key in keys})
    computed = analysis.summarize_scores(scores, mode=mode, draws=PROTOCOL["metrics"]["bootstrap_resamples"])
    resource_stability = {}
    for arm in ARMS:
        arm_rows = [row for row in resources if row["arm"] == arm]
        resource_stability[arm] = {
            "requests": analysis.seed_summary([row["requests"] for row in arm_rows]),
            "wall_seconds": analysis.seed_summary([row["wall_seconds"] for row in arm_rows]),
            "tokens": analysis.seed_summary([row["usage"]["total"]["total_tokens"]["value"] for row in arm_rows]),
            "cost_usd": analysis.seed_summary([row["usage"]["total"]["estimated_cost_usd"]["value"] for row in arm_rows]),
        }
    result = {**computed, "schema": "bilevel-report/v1", "roster_sha256": roster_sha,
              "mode": mode, "resources": resources, "resource_stability": resource_stability,
              "retrospective_best_fixed_template": _retrospective(canonical)}
    publish_once(root / "report.json", result)
    return result


def verify_smoke(root: Path) -> None:
    roster, roster_sha = read_roster(root, "mock")
    artifact = read_json(root / "report.json")
    if artifact["roster_sha256"] != roster_sha or artifact["mode"] != "mock":
        raise ValueError("unexpected_smoke_report_binding")
    primary = [family for family in artifact["inference_families"] if family["primary"]]
    if len(primary) != 1 or len(primary[0]["tests"]) != 6:
        raise ValueError("smoke_primary_holm_family_missing")
    seen_blind = read_json(root / "scores_blind.json")
    if len({row["instance_id"] for row in seen_blind["rows"]}) != 4:
        raise ValueError("incorrect_mock_blind_fixture")
    for cell in roster["cells"]:
        search = read_json(root / "cells" / cell["id"] / "search_result.json")
        if search["requests"] != PROTOCOL["mock"]["total_requests"] or any(
                row["eligibility_status"] != "eligible_champion" for row in search["checkpoints"]):
            raise ValueError("smoke_budget_or_checkpoint_underfilled")
        if cell["arm"] == "C" and search["usage"]["outer"]["total_tokens"]["missing_attempts"] < 1:
            raise ValueError("smoke_missing_usage_path_not_exercised")
    report(root, "mock")  # publish_once checks that recomputation reproduces the report.


def _rate_card(path: Path | None) -> dict | None:
    if path is None:
        return None
    card = read_json(path)
    if set(card) != {"version", "rates"} or not isinstance(card["version"], str) or not card["version"]:
        raise ValueError("invalid_rate_card")
    prices = card["rates"].get(PROVIDER["model"])
    if (not isinstance(prices, dict) or not {"input_per_m", "output_per_m"}.issubset(prices)
            or any(analysis.number(value) is None or value < 0 for value in prices.values())):
        raise ValueError("invalid_pinned_model_rates")
    return card


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("seal-blind", "search", "freeze", "evaluate", "report", "verify-smoke"):
        command = sub.add_parser(name)
        command.add_argument("--root", type=Path, required=True)
        if name != "verify-smoke":
            command.add_argument("--mode", choices=("mock", "live"), required=True)
        if name in {"seal-blind", "evaluate"}:
            command.add_argument("--custody-dir", type=Path)
        if name == "seal-blind":
            command.add_argument("--single-principal-host", action="store_true",
                                 help="Use external-path isolation on a single-account host.")
        if name == "search":
            command.add_argument("--arm", choices=ARMS, required=True)
            command.add_argument("--seed", type=int, choices=SEEDS, required=True)
            command.add_argument("--rate-card", type=Path)
            for field, value in PROVIDER.items():
                command.add_argument("--" + field.replace("_", "-"), choices=(value,), default=value)
        if name == "evaluate":
            command.add_argument("--suite", choices=("blind", "public", "all"), required=True)
            command.add_argument("--roster-sha256")
    args = parser.parse_args(argv)
    root = args.root.resolve()
    if root == REPO or root.is_relative_to(REPO / "knowledge_store") or root.is_relative_to(REPO / "benchmarks") or (
            root.is_relative_to(REPO / "eoh_frozen")
            or any(part.lower().startswith(".agent_skill_custody") or part.lower() in {".trackb_custody", ".secrets"}
                   for part in root.parts)):
        parser.error("use a dedicated experiment output directory")
    if args.command == "seal-blind":
        offline_environment()
        print(custody.seal_blind(root, mode=args.mode, custody_dir=args.custody_dir,
                                 single_principal_host=args.single_principal_host))
    elif args.command == "search":
        result = run_search(root, mode=args.mode, arm=args.arm, seed=args.seed, rate_card=_rate_card(args.rate_card))
        print(f"{cell_id(args.arm, args.seed)} settled {result['requests']} requests")
    elif args.command == "freeze":
        offline_environment()
        print(freeze(root, args.mode))
    elif args.command == "evaluate":
        evaluate(root, mode=args.mode, suite_kind=args.suite, roster_sha=args.roster_sha256, custody_dir=args.custody_dir)
    elif args.command == "report":
        report(root, args.mode)
    else:
        verify_smoke(root)
        print("Bi-level smoke checks passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
