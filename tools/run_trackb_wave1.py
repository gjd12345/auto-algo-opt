"""Track B Wave 1 experiment runner. Mock is local; live cells require explicit approval."""

from __future__ import annotations

import argparse
import json
import os
import secrets
import sqlite3
import statistics
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from functools import lru_cache
from pathlib import Path
from tempfile import TemporaryDirectory

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from agent_skill_loop.client import ProviderFailure, http_post_with_deadline
from agent_skill_loop.cvrp_workbench.solvers import evaluate_algorithm_on_instance
from agent_skill_loop.file_lock import exclusive_file_lock
from agent_skill_loop.interface_design.blind_commitment import (
    _gen_coords, _seeded_rng, _sha256_payload, read_public_blind_commitment, require_external_custody_path,
)
from agent_skill_loop.interface_design.blind_eval import paired_bootstrap_comparison
from agent_skill_loop.interface_design.blind_eval_m32 import read_verified_milestone_blind_payload
from agent_skill_loop.interface_design.contracts import FrozenInterfaceSolver
from agent_skill_loop.interface_design.math_closed_loop import (
    build_context_quota, diagnose_bottlenecks, load_offline_principle_memory, prune_dead_variables,
)
from agent_skill_loop.interface_design.planner import build_interface_design
from agent_skill_loop.interface_design.runtime import evaluate_frozen_interface_solver
from agent_skill_loop.interface_design.session_baseline import load_dev_or_public_suite
from agent_skill_loop.interface_design.templates import get_template_spec
from agent_skill_loop.interface_design.validator import InterfaceValidator
from agent_skill_loop.request_budget import PersistentRequestBudget
from research_agent.contracts import AgentConfig, atomic_write_json, sha256_file, sha256_text
from research_agent.loop import run_research_agent
from research_agent.tools.kb_tools import KnowledgeBaseTool, verify_pinned_release
from tools.multi_task_mux import _session_lock
from tools.run_external_baselines_2026 import (
    EXTERNAL_COUNTS, MODEL, PARATERA_ENDPOINT, ParateraDriver, _candidate, _load_external, _reply_field,
)
from tools.run_m31_cross_problem import LANE_SPECS, _eval_solver_on_suite
from tools import run_m6_wave2_c2_b1 as b1

OUTPUT = REPO / "experiments" / "trackb_wave1"
RELEASE_ID = "20261127-main-co-workbench-m6-final"
RELEASE = REPO / "knowledge_store" / "releases" / RELEASE_ID
RELEASE_MANIFEST_SHA256 = "1c634dffd7200f29f867d7dbb73469231182915afecb9ef2230275eb79e30535"
SEEDS = (20261124, 20261125, 20261126)
DEV = "cvrp_trackb_unseen_dev_24"
BLIND = "cvrp_trackb_unseen_blind_120"
BASELINE = "cw_relocate_2opt"
BSTOP_ARM = "risk_bounded_adaptive_stop"
BSTOP_STAGE = "b_stop_clean"
SCALES = (0.001, 0.01, 0.1, 1.0, 10.0, 100.0, 1000.0)
STAR_ARMS = {
    "arm_0_blackbox": (False, False, False),
    "arm_1_math_loop": (True, False, False),
    "arm_2_kb_365": (False, True, False),
    "arm_3_offline_principle_mem": (False, False, True),
    "arm_4_full_framework": (True, True, True),
}
TRANSFER_ARMS = ("blackbox", "cvrp_offline_principle_mem")
TRANSFER_LANES = ("tsp_l2", "bpp_offline")
FITNESS_PROTOCOL = "completed-desc/mean-penalized-objective-asc/feasible-desc/ordinal-asc/v1"
GENERATOR = "trackb-high-tightness-heterogeneous/v1"


def _read(path):
    return json.loads(path.read_bytes())


def _publish_once(path, payload):
    if path.is_file():
        if _read(path) != payload:
            raise ValueError(f"frozen_trackb_artifact_mismatch:{path.name}")
    else:
        b1._write_public(path, payload)


def _output_path(path):
    path = path.resolve()
    if path.is_relative_to(REPO) and not (
        path.is_relative_to(OUTPUT) or path.is_relative_to(REPO / "build")
    ):
        raise ValueError("trackb_output_must_be_under_experiments_trackb_wave1_or_build")
    if any(part.casefold() == ".secrets" or part.casefold().startswith(".agent_skill_custody") for part in path.parts):
        raise ValueError("trackb_output_overlaps_custody")
    return path


def _private_path(path):
    return _output_path(require_external_custody_path(path, repo_root=REPO))


def _cells(stage):
    if stage == "star5":
        return [("cvrp", arm, seed, (36, 100)) for seed in SEEDS for arm in STAR_ARMS]
    if stage == "transfer":
        return [(lane, arm, seed, (36,)) for lane in TRANSFER_LANES for seed in SEEDS for arm in TRANSFER_ARMS]
    return [("cvrp", BSTOP_ARM, seed, (100,)) for seed in SEEDS]


def _cell_id(lane, arm, seed):
    return f"{lane}__{arm}__s{seed}"


def _features(arm):
    return STAR_ARMS.get(arm, (False, False, arm == TRANSFER_ARMS[1]))


def _cvrp_suite(suite_id, token, *, smoke=False):
    """Use independent RNG domains for dev, custody blind and mock blind."""
    count = 24 if suite_id == DEV else 120
    instances = []
    for i in range(4 if smoke else count):
        spatial = ("uniform", "clustered", "mixed")[i % 3]
        size = (12, 16, 20)[i % 3] if smoke else (40, 80, 120)[(i // 3) % 3]
        depot_style = ("centre", "corner")[(i // 9) % 2]
        load_profile = ("bimodal", "heavy_tail")[(i // 18 + i) % 2]
        rng = _seeded_rng(token, f"{suite_id}/{GENERATOR}/{spatial}", i)
        capacity = (40, 55, 70)[(i // 6 + i) % 3]
        demands = [
            rng.randint(2, 10) if rng.random() < 0.52 else
            rng.randint(capacity // 4, capacity * 3 // 5 if load_profile == "bimodal" else capacity * 4 // 5)
            for _ in range(size)
        ]
        instance = {
            "instance_id": f"{suite_id}-{i:03d}", "size": size, "spatial": spatial,
            "depot_style": depot_style, "demand_dist": load_profile, "capacity_level": "tight",
            "depot": [0.5, 0.5] if depot_style == "centre" else [0.02, 0.98],
            "customer_coordinates": _gen_coords(spatial, rng, size), "demands": demands, "capacity": capacity,
        }
        nn = evaluate_algorithm_on_instance("nn", instance, enforce_wall_deadline=False, record_trace=False)
        if nn["valid"] is not True or nn["tour_length"] is None or nn["tour_length"] <= 0:
            raise ValueError("trackb_reference_failed")
        instances.append({**instance, "reference_objective": nn["tour_length"], "k_vehicles": nn["route_count"]})
    return {
        "suite_id": suite_id, "distance_convention": "euc_2d_float", "vehicle_limit_policy": "unconstrained",
        "generator_version": GENERATOR, "instance_count": len(instances), "instances": instances,
    }


def _blind_documents(suite, token):
    instances = suite["instances"]
    common = {key: val for key, val in suite.items() if key != "instances"}
    common.update(suite_content_sha256=_sha256_payload(instances), problem_family="cvrp",
                  suite_role="final_blind_acceptance")
    return (
        {**common, "schema_version": "trackb-blind-commitment/v1", "instances": [
            {"instance_id": inst["instance_id"], "instance_sha256": _sha256_payload(inst)} for inst in instances
        ]},
        {**common, "schema_version": "trackb-blind-sealed/v1", "sealed_seed_token": token, "instances": instances},
    )


def _verified_blind(commitment, sealed, *, count):
    b1._check_public(commitment)
    if (
        commitment.get("schema_version") != "trackb-blind-commitment/v1"
        or sealed.get("schema_version") != "trackb-blind-sealed/v1"
        or not isinstance(sealed.get("sealed_seed_token"), str)
        or commitment.get("suite_id") != BLIND
        or commitment.get("generator_version") != GENERATOR
        or commitment.get("distance_convention") != "euc_2d_float"
        or commitment.get("vehicle_limit_policy") != "unconstrained"
        or commitment.get("instance_count") != count
        or len(sealed.get("instances", ())) != count
        or len({row["instance_id"] for row in sealed["instances"]}) != count
    ):
        raise ValueError("invalid_trackb_blind_protocol")
    expected, _ = _blind_documents({
        key: sealed[key] for key in (
            "instances", "suite_id", "distance_convention", "vehicle_limit_policy", "generator_version",
            "instance_count",
        )
    }, sealed["sealed_seed_token"])
    if expected != commitment or sealed["suite_content_sha256"] != commitment["suite_content_sha256"]:
        raise ValueError("trackb_blind_commitment_mismatch")
    return {key: sealed[key] for key in (
        "suite_id", "instances", "distance_convention", "vehicle_limit_policy",
    )}


def _seal_blind(output, custody):
    custody = _private_path(custody)
    public_path = output / f"{BLIND}_commitment.json"
    private_path = _private_path(custody / f"{BLIND}_sealed.json")
    with _session_lock(output):
        with exclusive_file_lock(private_path.with_suffix(".lock"), busy="trackb_blind_custody_busy"):
            if public_path.exists() and not private_path.is_file():
                raise ValueError("trackb_public_commitment_missing_private_seal")
            existing = _read(private_path) if private_path.is_file() else None
            token = existing["sealed_seed_token"] if existing is not None else secrets.token_hex(32)
            public, private = _blind_documents(_cvrp_suite(BLIND, token), token)
            if existing is not None and existing != private:
                raise ValueError("trackb_existing_private_seal_mismatch")
            if existing is None:
                atomic_write_json(private_path, private)
            _publish_once(public_path, public)
    return public_path


def selection_key(rows, request):
    """The sole inner selection rule. The case scores contain no radial features."""
    return (-sum(row["completed"] for row in rows),
            statistics.fmean(row["scored_objective"] for row in rows),
            -sum(row["feasible"] for row in rows), request)


def _pinned_kb():
    metadata = verify_pinned_release(RELEASE, release_id=RELEASE_ID,
                                     manifest_sha256=RELEASE_MANIFEST_SHA256, json_only=True)
    if len(_read(RELEASE / "index.json")["entries"]) != 365:
        raise ValueError("trackb_pinned_release_card_count_mismatch")
    return {"release_id": RELEASE_ID, "manifest_sha256": metadata["manifest_sha256"], "entry_count": 365}


def _cvrp_rows(solver, suite, *, mock, score_ms=500):
    policy = "free_fleet_min_k_lb"
    distance = suite["distance_convention"]
    rows = []
    for inst in suite["instances"]:
        kwargs = {"distance_convention": distance, "vehicle_limit_policy": policy,
                  "enforce_wall_deadline": not mock}
        if isinstance(solver, FrozenInterfaceSolver):
            result = evaluate_frozen_interface_solver(solver, inst, solve_deadline_ms=score_ms, **kwargs)
        else:
            result = evaluate_algorithm_on_instance(solver, inst, time_budget_ms=score_ms, record_trace=False, **kwargs)
        row = b1._score(inst, result, policy, score_ms)
        if not mock:
            complete = row["completed"] and row["returned_before_deadline"] is True
            row.update(completed=complete, scored_objective=row["objective"] if complete else 2 * row["reference_objective"])
        rows.append(row)
    return rows


def _transfer_rows(solver, family, suite):
    rows = _eval_solver_on_suite(solver, family, suite)["records"]
    return [{**row, "scored_objective": row["penalized_objective"]} for row in rows]


def _dimensions(audit):
    return {"ast_node_count": audit.nodes_before, "prunable_ast_node_count": audit.nodes_before - audit.nodes_after,
            "dead_variable_intron_rate": audit.intron_rate, "term_attribution": audit.term_attribution}


def _mock_response(design, seed, request):
    code = design.baseline_hook_code.rstrip()
    if design.problem_family == "cvrp":
        code = code.replace("    return ", "    unused_trackb = 1\n    return ", 1)
        code += f" + {((seed + request) % 3 + 1) / 10:.1f} * (demands[i_idx] + demands[j_idx]) / capacity"
    elif design.problem_family == "tsp":
        weight = ((seed + request) % 3 + 1) / 10
        code += f" - {weight:.1f} * insertion_costs"
    elif design.problem_family == "bpp":
        code += " / capacity"
    return json.dumps({"hook_code": code})


class _TrackBDriver(ParateraDriver):
    def propose(self, prompt, family, attempt_seed):
        payload = {
            "model": self.model, "temperature": 0.5, "max_tokens": 8192,
            "thinking": {"type": "disabled"},
            "messages": [
                {"role": "system", "content": f"Design a heuristic hook for {family}. Return one JSON object."},
                {"role": "user", "content": prompt},
            ],
        }
        headers = {
            "Authorization": f"Bearer {self.key}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
        status, body = http_post_with_deadline(self.endpoint, headers, json.dumps(payload).encode(), self.timeout_s)
        if status != 200:
            raise ProviderFailure("provider_http_status", status=status)
        response = json.loads(body)["choices"][0]["message"]["content"]
        if not isinstance(response, str) or not response.strip():
            raise ValueError("empty_provider_content")
        return response


def _evolve(cell, directory, suite, baseline_rows, options, pin, memory):
    lane, arm, seed, checkpoints = cell
    include_math, include_kb, include_memory = _features(arm)
    mock = options.mock
    smoke = mock and not options.full_mock
    family = "cvrp" if lane == "cvrp" else LANE_SPECS[lane]["problem_family"]
    template = b1.TEMPLATE_ID if family == "cvrp" else LANE_SPECS[lane]["initial_template_id"]
    design = build_interface_design(template, "v2" if family == "cvrp" else "v1",
                                    postprocess_mode="relocate_2opt" if family == "cvrp" else "none")
    validator = InterfaceValidator(instance_time_budget_ms=500)
    origin = directory / "evolution.json"
    cell_id = _cell_id(lane, arm, seed)
    binding = {
        "mode": "mock" if mock else "live", "smoke": smoke, "run_id": cell_id,
        "protocol_sha256": _sha256_payload(options.protocol),
        "dev_suite_id": suite["suite_id"], "dev_suite_sha256": _sha256_payload(suite["instances"]),
        "template_source_sha256": b1.get_template_spec(design.template_id, design.template_version).template_source_sha256,
        "fitness_protocol": FITNESS_PROTOCOL, "checkpoint_budgets": list(checkpoints),
        "kb_pin": pin if include_kb else None, "principle_memory_sha256": memory.sha256 if include_memory else None,
        "endpoint": None if mock else os.environ.get("PARATERA_ENDPOINT", PARATERA_ENDPOINT), "model": None if mock else MODEL,
    }
    with _session_lock(directory):
        if origin.is_file():
            state = _read(origin)
            if state["binding"] != binding or not (directory / "requests.sqlite3").is_file():
                raise ValueError("trackb_evolution_resume_mismatch")
        else:
            state = {"binding": binding, "attempts": [], "checkpoints": {}, "champion": None,
                     "champion_request": 0, "first_surpass_request": None}
        ledger = PersistentRequestBudget(directory / "requests.sqlite3", checkpoints[-1], run_id=cell_id)
        ledger.reconcile_orphaned_inflight()
        if len(state["attempts"]) > ledger.used:
            raise ValueError("trackb_ledger_behind_evidence")

        mock_scores = {}

        def score(solver):
            digest = solver.hook_code_sha256
            if mock and digest in mock_scores:
                return mock_scores[digest]
            if family == "cvrp":
                rows = _cvrp_rows(solver, suite, mock=mock)
            else:
                rows = _transfer_rows(solver, family, suite)
            if mock:
                mock_scores[digest] = rows
            return rows

        def make_candidate(source):
            solver, _ = _candidate(design, source, method="eohs", seed=seed, budget_ms=500,
                                   origin=origin, validator=validator)
            return replace(solver, display_name=f"Track B {template}",
                           kb_release_id=RELEASE_ID if include_kb else "disabled") if solver is not None else None

        candidate = lru_cache(maxsize=8)(make_candidate) if mock else make_candidate
        if state["champion"] is None:
            solver = candidate(design.baseline_hook_code)
            if solver is None:
                raise ValueError(f"trackb_stock_hook_invalid:{template}")
            state["champion"], state["rows"] = solver.to_dict(), score(solver)
            if selection_key(state["rows"], 0)[:3] < selection_key(baseline_rows, 0)[:3]:
                state["first_surpass_request"] = 0
            b1._write_public(origin, state)

        for skipped in range(len(state["attempts"]) + 1, ledger.used + 1):
            marker = checkpoints[skipped - 1] if smoke else skipped
            if marker in checkpoints:
                state["checkpoints"][str(marker)] = state["champion"]
            state["attempts"].append({"request": skipped, "status": "interrupted_unknown"})
        kb_rows = []
        if include_kb:
            kb = KnowledgeBaseTool(directory, kb_store_path=RELEASE, pinned_release_id=RELEASE_ID,
                                   pinned_manifest_sha256=pin["manifest_sha256"], json_only=True)
            kb_rows = [
                row["summary"] for row in kb.search(query="dimensionless geometry relative savings capacity CVRP",
                                                     limit=3, problem_family="cvrp")["results"]
                if row.get("summary")
            ]
        rules = memory.rules if include_memory else ()
        target = len(checkpoints) if smoke else checkpoints[-1]
        driver = None if mock or ledger.used >= target else _TrackBDriver(MODEL, 240.0)
        while ledger.used < target:
            request = ledger.used + 1
            champion = state["champion"]
            dimensions = prune_dead_variables(champion["hook_code"]) if include_math else None
            diagnosis = (diagnose_bottlenecks(
                suite["instances"], {row["instance_id"]: row["objective"] for row in state["rows"] if row["completed"]},
                distance_convention=suite["distance_convention"],
            ) if include_math else None)
            context = build_context_quota(
                kb_summaries=kb_rows, principle_rules=rules, include_math=include_math,
                diagnosis=diagnosis, attribution=dimensions.term_attribution if dimensions else None,
            )
            rendered = context.render()
            prompt = (
                f"{design.hook_task_description}\nImprove the incumbent on the development suite. "
                'Return {"hook_code":"complete Python hook source"}. Preserve the signature and input immutability.\n'
                f"Incumbent hook:\n{champion['hook_code']}\n"
                f"Dev fitness (negative completions, mean penalized objective, negative feasibility): "
                f"{selection_key(state['rows'], state['champion_request'])[:3]}\n{rendered}"
            )
            slot = ledger.reserve(purpose="trackb_proposal", problem=family, model="trackb_mock" if mock else MODEL)
            if slot is None:
                raise RuntimeError(f"trackb_request_reservation_failed:{ledger.denial_reason}")
            ledger.mark_sent(slot)
            table_text = rendered.partition("Dimensionless primitive contract\n")[2].partition("\n\n")[0]
            event = {
                "request": request, "prompt_sha256": sha256_text(prompt), "context_sha256": sha256_text(rendered),
                "context": {"kb_summary_count": len(context.kb_summaries),
                            "principle_rule_count": len(context.principle_rules),
                            "primitive_table_chars": len(table_text), "total_chars": len(rendered)},
            }
            if diagnosis is not None:
                event["bottleneck_diagnosis"] = diagnosis
            attempt_seed = seed * 100 + request
            if not mock:
                event["provider_seed"] = attempt_seed
            try:
                response = _mock_response(design, seed, request) if mock else driver.propose(prompt, family, attempt_seed)
            except ProviderFailure as exc:
                ledger.finish(slot, "provider_error", error_code=exc.error_code, status=exc.status)
                event.update(status="provider_error", error_code=exc.error_code)
                if exc.status in (401, 403):
                    raise
            except (ValueError, TypeError, KeyError, IndexError):
                ledger.finish(slot, "provider_error", error_code="invalid_provider_response")
                event.update(status="provider_error", error_code="invalid_provider_response")
            else:
                ledger.finish(slot, "complete", status=200, response_sha256=sha256_text(response))
                try:
                    source = _reply_field(response, "hook_code", 16000)
                    if include_math:
                        audit = prune_dead_variables(source)
                        event["pruning"] = _dimensions(audit)
                        source = audit.source
                    solver = candidate(source)
                except (SyntaxError, ValueError, TypeError, KeyError, RecursionError):
                    solver = None
                if solver is None:
                    event.update(status="validation_rejected")
                else:
                    rows = score(solver)
                    key = selection_key(rows, request)
                    event.update(status="evaluated", hook_sha256=solver.hook_code_sha256, fitness=list(key))
                    if key < selection_key(state["rows"], state["champion_request"]):
                        state.update(champion=solver.to_dict(), champion_request=request, rows=rows)
                        event["promoted"] = True
                    if state["first_surpass_request"] is None and key[:3] < selection_key(baseline_rows, 0)[:3]:
                        state["first_surpass_request"] = request
            marker = checkpoints[request - 1] if smoke else request
            if marker in checkpoints:
                state["checkpoints"][str(marker)] = state["champion"]
            state["attempts"].append(event)
            b1._write_public(origin, state)
        if set(state["checkpoints"]) != {str(mark) for mark in checkpoints}:
            raise ValueError("trackb_missing_effective_checkpoint")
        return {
            "lane": lane, "arm": arm, "seed": seed, "total_request_cap": checkpoints[-1],
            "realized_request_spend": ledger.used, "checkpoint_budgets": list(checkpoints),
            "checkpoints": state["checkpoints"], "requests_to_surpass_baseline": state["first_surpass_request"],
            "fitness_fingerprint": sha256_text(FITNESS_PROTOCOL),
            "principle_memory_sha256": binding["principle_memory_sha256"], "kb_pin": binding["kb_pin"],
            "math_closed_loop": include_math, "source": str(origin),
            "evolution_sha256": sha256_file(origin),
            "context_audits": [row["context"] for row in state["attempts"] if "context" in row],
            "bottleneck_diagnoses": [row["bottleneck_diagnosis"] for row in state["attempts"] if "bottleneck_diagnosis" in row],
            "proposal_audits": [row["pruning"] for row in state["attempts"] if "pruning" in row],
        }


def _cross_seed(quality, cells):
    arms = tuple(dict.fromkeys(cell["arm"] for cell in cells))
    result = {}
    for arm in arms:
        per_seed = quality["by_seed"]
        for fleet in ("free_fleet", "exact_k"):
            values = [per_seed[str(seed)][fleet]["solvers"][arm]["relative_gap_pct"] for seed in SEEDS]
            result.setdefault(arm, {})[fleet] = {
                "gap_pct_by_seed": dict(zip(map(str, SEEDS), values, strict=True)),
                "gap_pct_sample_std": statistics.stdev(values) if all(x is not None for x in values) else None,
            }
    return result


def _scale_drift(solver, dev, *, mock):
    report = {}
    for scale in SCALES:
        scaled = {**dev, "instances": [
            {**inst, "depot": [value * scale for value in inst["depot"]],
             "customer_coordinates": [[value * scale for value in xy] for xy in inst["customer_coordinates"]],
             "reference_objective": inst["reference_objective"] * scale}
            for inst in dev["instances"]
        ]}
        rows = _cvrp_rows(solver, scaled, mock=mock)
        report[scale] = rows
    baseline = report[1.0]
    return {
        str(scale): {
            "common_completed": len(deltas),
            "baseline_completed": sum(row["completed"] for row in baseline),
            "scaled_completed": sum(row["completed"] for row in rows),
            "mean_abs_relative_drift": statistics.fmean(deltas) if deltas else None,
            "max_abs_relative_drift": max(deltas, default=None),
        }
        for scale, rows in report.items()
        for deltas in [[
            abs(row["objective"] / (scale * base["objective"]) - 1)
            for row, base in zip(rows, baseline, strict=True)
            if row["completed"] and base["completed"] and base["objective"] > 0
        ]]
    }


def _star_report(root, cells, dev, options):
    smoke = options.mock and not options.full_mock
    commitment_path = options.output_dir / f"{BLIND}_commitment.json"
    if options.mock:
        token = "trackb-test-only-blind-custodian"
        commitment, sealed = _blind_documents(_cvrp_suite(BLIND, token, smoke=smoke), token)
    else:
        commitment = read_public_blind_commitment(commitment_path, expected_suite_id=BLIND,
                                                   expected_sha256=options.protocol["blind_commitment_sha256"])
        sealed = None
    roster = {
        "blind_commitment_sha256": _sha256_payload(commitment),
        "champion_sha256": {_cell_id(cell["lane"], cell["arm"], cell["seed"]): {
            budget: _sha256_payload(solver) for budget, solver in cell["checkpoints"].items()
        } for cell in cells},
    }
    with _session_lock(root):
        _publish_once(root / "roster_lock.json", roster)
    if not options.mock:
        sealed = _read(_private_path(options.custody_dir / f"{BLIND}_sealed.json"))
    blind = _verified_blind(commitment, sealed, count=4 if smoke else 120)
    external = _load_external()
    if smoke:
        external = [{**suite, "instances": suite["instances"][:2]} for suite in external]
    # CVRPLIB target fleet comes from the manifest when present. Apply the same
    # fallback as Wave 2 for profiles whose target is implicit.
    external = [{**suite, "instances": b1._target_instances(suite)} for suite in external]
    cache = {}

    def scores(solver, suite):
        # Same hook and template imply the same deterministic mock evaluation.
        key = (solver.hook_code_sha256, suite["suite_id"])
        if not options.mock or key not in cache:
            cache[key] = _cvrp_rows(solver, suite, mock=options.mock)
        return cache[key]

    quality = {}
    scale_metrics = {}
    for budget in ("36", "100"):
        blind_quality = {}
        external_quality = {}
        scale_metrics[budget] = {}
        for seed in SEEDS:
            blind_rows, external_rows = {}, {}
            for cell in cells:
                if seed != cell["seed"]:
                    continue
                arm = cell["arm"]
                solver = FrozenInterfaceSolver.from_dict(cell["checkpoints"][budget])
                blind_rows[arm] = scores(solver, blind)
                external_rows[arm] = [row for suite in external for row in scores(solver, suite)]
                drift_key = ("scale", solver.hook_code_sha256)
                if not options.mock or drift_key not in cache:
                    cache[drift_key] = _scale_drift(solver, dev, mock=options.mock)
                scale_metrics[budget][_cell_id(cell["lane"], arm, seed)] = {
                    **_dimensions(prune_dead_variables(solver.hook_code)), "scale_drift": cache[drift_key],
                }
            blind_quality[str(seed)] = b1._compare(blind_rows, seed=seed)
            external_quality[str(seed)] = b1._compare(external_rows, seed=seed)
        quality[budget] = {
            "blind_120": {"instance_count": len(blind["instances"]), "by_seed": blind_quality},
            "external_430": {"instance_count": sum(len(suite["instances"]) for suite in external),
                             "by_seed": external_quality},
        }
        for dataset in quality[budget].values():
            dataset["cross_seed_std"] = _cross_seed(dataset, cells)
    return {
        "blind_suite": {"suite_id": BLIND, "verified_instances": len(blind["instances"]),
                        "commitment_sha256": roster["blind_commitment_sha256"],
                        "custody": "synthetic_mock_fixture" if options.mock else "externally_sealed"},
        "external_suite_counts": {suite["suite_id"]: len(suite["instances"]) for suite in external},
        "planned_external_suite_counts": EXTERNAL_COUNTS, "quality": quality,
        "scale_and_ast": scale_metrics, "bootstrap_samples": b1.BOOTSTRAP_SAMPLES,
    }


def _transfer_report(cells, options):
    results = {}
    for lane in TRANSFER_LANES:
        spec = LANE_SPECS[lane]
        family = spec["problem_family"]
        suite = load_dev_or_public_suite(spec["select_suite_id"], split="selection", role="selection_tuning")
        if options.mock and not options.full_mock:
            suite = {**suite, "instances": suite["instances"][:2]}
        by_seed = {}
        for seed in SEEDS:
            rows = {}
            for cell in cells:
                if (cell["lane"], cell["seed"]) == (lane, seed):
                    solver = FrozenInterfaceSolver.from_dict(cell["checkpoints"]["36"])
                    rows[cell["arm"]] = _transfer_rows(solver, family, suite)
            candidate, baseline = (rows[arm] for arm in reversed(TRANSFER_ARMS))
            if [row["instance_id"] for row in candidate] != [row["instance_id"] for row in baseline]:
                raise ValueError("trackb_transfer_pair_mismatch")
            common = [(a, b) for a, b in zip(candidate, baseline, strict=True) if a["completed"] and b["completed"]]
            cohorts = {"overall": list(zip(candidate, baseline, strict=True)), "common_completed": common}
            by_seed[str(seed)] = {
                "quality": {arm: {"completion_count": sum(row["completed"] for row in arm_rows),
                                  "mean_penalized_objective": statistics.fmean(row["scored_objective"] for row in arm_rows)}
                            for arm, arm_rows in rows.items()},
                "paired": {
                    name: paired_bootstrap_comparison(
                        [a["scored_objective"] for a, _ in pairs], [b["scored_objective"] for _, b in pairs],
                        n_boot=b1.BOOTSTRAP_SAMPLES, seed=seed,
                    ) if pairs else None
                    for name, pairs in cohorts.items()
                },
            }
        results[lane] = {"suite_id": suite["suite_id"], "instance_count": len(suite["instances"]),
                         "protocol_id": spec["protocol_id"], "by_seed": by_seed}
    return results


class _BStopMockSession(b1._ScriptedSession):
    def run_round(self, *, round_id, fresh_template, **kwargs):
        if round_id == 2 and self.budget.remaining:
            slot = self.budget.reserve(purpose="eoh_generation", problem="cvrp", model=self.config.eoh_model)
            if slot is not None:
                self.budget.mark_sent(slot)
                self.budget.finish(slot, "http_error", status=503, error_code="trackb_mock_outage")
        return super().run_round(round_id=round_id, fresh_template=fresh_template, **kwargs)


def _frozen_baselines():
    eval_dir = b1.DEFAULT_OUTPUT / "eval"
    report_path = eval_dir / "b1_eval_report.json"
    report = _read(report_path)
    roster = _read(eval_dir / "b1_live_roster_lock.json")
    points = {row["seed"]: row for row in report["points"] if row["arm"] == "no_early_stop"}
    if not set(SEEDS).issubset(points):
        raise ValueError("trackb_bstop_frozen_baseline_missing_seed")
    result = {}
    for seed in SEEDS:
        point = points[seed]
        frozen = roster["cells"][b1._run_id("no_early_stop", seed)]
        if point["requests_used"] != 100 or any(point[key] != frozen[key] for key in frozen):
            raise ValueError("trackb_bstop_frozen_roster_mismatch")
        suites = {
            suite: {fleet: report["by_seed"][str(seed)][suite][fleet]["solvers"]["no_early_stop"]
                    for fleet in ("free_fleet", "exact_k")}
            for suite in ("blind_120", "external_430")
        }
        result[seed] = {**point, "report_sha256": sha256_file(report_path), "quality": suites}
    return result


def _read_bstop_champion(
    live_dir: Path,
    arm: str,
    seed: int,
    *,
    expected_timeout_s: float = 240.0,
) -> tuple[FrozenInterfaceSolver, dict[str, Any]]:
    run_id = b1._run_id(arm, seed)
    run_dir = (live_dir / run_id).resolve()
    persisted = AgentConfig.from_dict(_read(run_dir / "agent_config.json"))
    expected = replace(
        b1._arm_config(live_dir, arm, seed, mode="live", endpoint=persisted.endpoint, api_key_env=persisted.api_key_env),
        request_timeout_s=expected_timeout_s,
    )
    if persisted != expected or persisted.endpoint.startswith("mock://"):
        raise ValueError(f"invalid_wave2_live_config:{run_id}")
    summary = _read(run_dir / "research_summary.json")
    phase = summary["final_phase"]
    realized = summary["realized_request_spend"]
    if summary["run_id"] != run_id or phase not in {"completed", "budget_stopped", "early_stopped_global"}:
        raise ValueError(f"wave2_live_run_not_terminal:{run_id}")
    db_uri = (run_dir / "agent_budget.sqlite3").resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(db_uri, uri=True)) as db:
        requests = db.execute("SELECT idx, state FROM budget_requests WHERE run_id=? ORDER BY idx", (run_id,)).fetchall()
        if not 0 < realized <= b1.REQUEST_CAP or len(requests) != realized or any(
            ordinal != expected_ordinal or state in {"reserved", "sent"}
            for expected_ordinal, (ordinal, state) in enumerate(requests, 1)
        ):
            raise ValueError(f"wave2_champion_ledger_mismatch:{run_id}")
        if realized == b1.REQUEST_CAP:
            checkpoint = run_dir / "checkpoints" / f"frozen_checkpoint_{b1.REQUEST_CAP}.json"
            record = db.execute(
                "SELECT state, payload_sha256, settled_through_ordinal FROM milestone_checkpoints WHERE run_id=? AND ckpt_budget=?",
                (run_id, b1.REQUEST_CAP),
            ).fetchone()
            digest = sha256_file(checkpoint)
            if record != ("sealed", digest, b1.REQUEST_CAP):
                raise ValueError(f"wave2_champion_checkpoint_unsealed:{run_id}")
            payload = _read(checkpoint)["frozen_solver"]
        else:
            if phase not in {"early_stopped_global", "completed"}:
                raise ValueError(f"wave2_run_ended_below_cap_without_valid_completion:{run_id}")
            ref = Path(summary["best_solver_manifest_ref"])
            path = (run_dir / ref).resolve()
            if ref.is_absolute() or not path.is_relative_to(run_dir):
                raise ValueError(f"wave2_champion_reference_outside_run:{run_id}")
            payload = _read(path)
            digest = sha256_file(path)
            row = db.execute(
                "SELECT solver_manifest_json FROM candidate_provenance WHERE run_id=? AND global_ordinal<=? AND eligible=1 "
                "ORDER BY dev_all_feasible DESC, dev_completion_rate DESC, dev_penalized_mean ASC, global_ordinal ASC LIMIT 1",
                (run_id, realized),
            ).fetchone()
            if row is None or json.loads(row[0]) != payload:
                raise ValueError(f"wave2_below_cap_champion_provenance_mismatch:{run_id}")
    solver = FrozenInterfaceSolver.from_dict(payload)
    template = get_template_spec(b1.TEMPLATE_ID, b1.TEMPLATE_VERSION)
    if (
        (solver.template_id, solver.template_version, solver.template_source_sha256)
        != (b1.TEMPLATE_ID, b1.TEMPLATE_VERSION, template.template_source_sha256)
        or solver.hook_name != template.hook_name
        or solver.hook_code_sha256 != sha256_text(solver.hook_code)
        or solver.postprocess_mode != "relocate_2opt"
    ):
        raise ValueError(f"wave2_champion_template_mismatch:{run_id}")
    return solver, {"requests_used": realized, "phase": phase, "champion_source_sha256": digest}


def _bstop_cell(seed, baseline, options):
    def run(private_dir):
        config = b1._arm_config(private_dir, BSTOP_ARM, seed, mode="mock" if options.mock else "live",
                                endpoint="mock://local" if options.mock else options.endpoint,
                                api_key_env="PARATERA_API_KEY")
        if not options.mock:
            config = replace(config, request_timeout_s=240.0)
        common_start = None
        if not options.mock:
            common_start = b1._seed_common_start(
                private_dir, seed, endpoint=options.endpoint, api_key_env="PARATERA_API_KEY",
            )
        run_dir = Path(config.output_dir)
        with exclusive_file_lock(run_dir / ".trackb.lock", busy=f"trackb_bstop_cell_busy:{seed}"):
            summary = run_research_agent(config, resume=(run_dir / "agent_checkpoint.json").is_file(),
                                         session_factory=_BStopMockSession if options.mock else None,
                                         common_start=common_start)
        if summary["final_phase"] not in {"completed", "budget_stopped", "early_stopped_global"}:
            raise RuntimeError(f"trackb_bstop_nonterminal:{seed}")
        decision_path = run_dir / "stopping_decisions.jsonl"
        decisions = [json.loads(line) for line in decision_path.read_text(encoding="utf-8").splitlines()]
        decision = decisions[-1]
        champion = (_read(run_dir / summary["best_solver_manifest_ref"]) if options.mock
                    else _read_bstop_champion(private_dir, BSTOP_ARM, seed)[0].to_dict())
        spend = summary["realized_request_spend"]
        if options.mock and (not decision["stop"] or decision["excluded_non_candidate_attempts"] <= 0):
            raise RuntimeError("trackb_mock_stopping_fixture_failed")
        return {
            "lane": "cvrp", "arm": BSTOP_ARM, "seed": seed, "total_request_cap": 100,
            "checkpoint_budgets": [100], "realized_request_spend": spend, "phase": summary["final_phase"],
            "stop_decision": decision, "excluded_non_candidate_attempts": decision["excluded_non_candidate_attempts"],
            "requests_saved_vs_frozen_baseline": baseline["requests_used"] - spend,
            "frozen_baseline": baseline, "champion": champion, "stopping_decisions": decisions,
        }

    if options.mock:
        with TemporaryDirectory(prefix=f"trackb-bstop-{seed}-") as scratch:
            result = run(_private_path(Path(scratch)))
    else:
        result = run(_private_path(options.private_run_dir / f"s{seed}"))
    return result


def _bstop_report(root, cells, options):
    if options.mock:
        return {"pairing": "per_seed_frozen_baseline", "quality": None}
    commitment_path = b1.M5_BLIND_COMMITMENT_PATH
    commitment_sha = sha256_file(commitment_path)
    frozen_eval = b1.DEFAULT_OUTPUT / "eval"
    frozen_roster = _read(frozen_eval / "b1_live_roster_lock.json")
    frozen_report = _read(frozen_eval / "b1_eval_report.json")
    if frozen_roster["blind_commitment_sha256"] != commitment_sha:
        raise ValueError("trackb_bstop_frozen_blind_commitment_mismatch")
    with _session_lock(root):
        _publish_once(root / "roster_lock.json", {
            "blind_commitment_sha256": commitment_sha,
            "champions": {str(cell["seed"]): _sha256_payload(cell["champion"]) for cell in cells},
        })
    custody = b1._m5_custody_dir(options.m5_custody_dir, REPO)
    sealed, _, verification = read_verified_milestone_blind_payload(
        sealed_path=custody / f"{b1.M5_BLIND_SUITE_ID}_sealed.json", commitment_path=commitment_path,
        expected_commitment_sha256=commitment_sha, expected_suite_id=b1.M5_BLIND_SUITE_ID,
    )
    if verification != frozen_report["blind_suite_verification"]:
        raise ValueError("trackb_bstop_frozen_blind_verification_mismatch")
    blind = {**sealed, "evaluation_vehicle_limit_policy": sealed["vehicle_limit_policy"]}
    external = b1._external_suites()
    quality = {}
    for cell in cells:
        seed = cell["seed"]
        solver = FrozenInterfaceSolver.from_dict(cell["champion"])
        label = _cell_id("cvrp", BSTOP_ARM, seed)
        blind_rows = b1._evaluate_cached(label, solver, blind, b1.LIVE_BUDGET_MS, root / "score_cache")
        external_rows = [
            row for suite in external.values()
            for row in b1._evaluate_cached(label, solver, suite, b1.LIVE_BUDGET_MS, root / "score_cache")
        ]
        decoded = {}
        for suite, rows in (("blind_120", blind_rows), ("external_430", external_rows)):
            decoded[suite] = {}
            for fleet, scored in (("free_fleet", rows), ("exact_k", b1._exact_k(rows))):
                treatment = b1._summary(scored)
                baseline = cell["frozen_baseline"]["quality"][suite][fleet]
                current, frozen = treatment["relative_gap_pct"], baseline["relative_gap_pct"]
                decoded[suite][fleet] = {"treatment": treatment, "frozen_baseline": baseline,
                                         "delta_gap_percentage_points": (
                                             current - frozen if current is not None and frozen is not None else None
                                         )}
        quality[str(seed)] = decoded
    return {"pairing": "per_seed_frozen_baseline", "quality": quality, "blind_verification": verification}


def _protocol(options):
    commitment_path = options.output_dir / f"{BLIND}_commitment.json"
    return {
        "schema_version": "trackb-wave1-protocol/v1",
        "runner_sha256": sha256_file(Path(__file__)), "generator": GENERATOR,
        "math_sha256": sha256_file(REPO / "agent_skill_loop/interface_design/math_closed_loop.py"),
        "principle_memory_sha256": load_offline_principle_memory().sha256,
        "kb_manifest_sha256": RELEASE_MANIFEST_SHA256,
        "bstop_baseline_sha256": sha256_file(b1.DEFAULT_OUTPUT / "eval" / "b1_eval_report.json"),
        "blind_commitment_sha256": sha256_file(commitment_path) if commitment_path.is_file() else None,
        "cells": {stage: [[lane, arm, seed, list(caps)] for lane, arm, seed, caps in _cells(stage)]
                  for stage in ("star5", "transfer", "bstop")},
        "endpoint": options.endpoint, "model": MODEL,
    }


def _manifest(options):
    base = [sys.executable, str(Path(__file__).resolve())]
    panes = []
    for stage in ("star5", "transfer", "bstop"):
        for lane, arm, seed, checkpoints in _cells(stage):
            commands = [stage, "--output-dir", str(options.output_dir),
                        "--lane", lane, "--arm", arm, "--seed", str(seed)]
            commands += ["--mock"] if options.mock else ["--live", "--endpoint", options.endpoint]
            if options.full_mock:
                commands.append("--full-mock")
            for flag in ("private_run_dir", "custody_dir", "m5_custody_dir"):
                value = getattr(options, flag)
                if value is not None and not options.mock:
                    commands += ["--" + flag.replace("_", "-"), str(value.resolve())]
            panes.append({"id": f"{stage}__{_cell_id(lane, arm, seed)}", "cwd": str(REPO), "command": base + commands,
                          "total_request_cap": checkpoints[-1]})
    return {
        "mode": "mock" if options.mock else "live", "panes": panes,
        "protocol_sha256": _sha256_payload(options.protocol), "protocol": options.protocol,
        "approval_path": None if options.mock else str(options.output_dir / "live_approval.json"),
    }


def _prepare_stage(options):
    stage = options.stage
    mock = options.mock
    root = options.output_dir / ("mock_smoke" if mock and not options.full_mock else "mock_full" if mock else "")
    root = root / (BSTOP_STAGE if stage == "bstop" else stage)
    selected = [
        cell for cell in _cells(stage)
        if all(value is None or value == actual for value, actual in zip(
            (options.lane, options.arm, options.seed), cell[:3], strict=True
        ))
    ]
    if not selected:
        raise ValueError("trackb_no_matching_experiment_cells")
    return _output_path(root), selected


def _run_stage(options):
    root, selected = _prepare_stage(options)
    stage, mock = options.stage, options.mock
    smoke = mock and not options.full_mock
    memory = load_offline_principle_memory()
    pin = _pinned_kb() if stage == "star5" and not options.report_only else None
    baseline_by_lane = {}
    suites = {}
    frozen = _frozen_baselines() if stage == "bstop" else {}
    protocol_sha = _sha256_payload(options.protocol)
    if stage == "star5":
        suites["cvrp"] = _cvrp_suite(DEV, "trackb-public-dev-v1", smoke=smoke)
        if not options.report_only:
            baseline_by_lane["cvrp"] = _cvrp_rows(BASELINE, suites["cvrp"], mock=mock)
    elif stage == "transfer" and not options.report_only:
        for lane in {cell[0] for cell in selected}:
            spec = LANE_SPECS[lane]
            suite = load_dev_or_public_suite(spec["dev_suite_id"], split="dev_train", role="diagnostic_interactive")
            if smoke:
                suite = {**suite, "instances": suite["instances"][:2]}
            suites[lane] = suite
            baseline_by_lane[lane] = _transfer_rows(spec["strong_baseline"], spec["problem_family"], suite)

    def finish(cell):
        lane, arm, seed, checkpoints = cell
        directory = _output_path(root / "cells" / _cell_id(lane, arm, seed))
        if options.report_only:
            report = _read(directory / "cell.json")
            if (
                (report["lane"], report["arm"], report["seed"]) != (lane, arm, seed)
                or report["checkpoint_budgets"] != list(checkpoints)
                or report["total_request_cap"] != checkpoints[-1]
                or report["protocol_sha256"] != protocol_sha
                or report["mode"] != ("mock" if mock else "live")
                or report["smoke"] != smoke
            ):
                raise ValueError("trackb_cell_report_binding_mismatch")
            if stage == "bstop":
                if report["frozen_baseline"] != frozen[seed] or not 0 < report["realized_request_spend"] <= 100:
                    raise ValueError("trackb_bstop_report_binding_mismatch")
                if not mock:
                    private_dir = _private_path(options.private_run_dir / f"s{seed}")
                    solver, evidence = _read_bstop_champion(private_dir, BSTOP_ARM, seed)
                    if evidence["requests_used"] != report["realized_request_spend"] or solver.to_dict() != report["champion"]:
                        raise ValueError("trackb_bstop_report_champion_mismatch")
            else:
                origin = directory / "evolution.json"
                evidence = _read(origin)
                target = len(checkpoints) if smoke else checkpoints[-1]
                ledger_path = directory / "requests.sqlite3"
                if (
                    report["evolution_sha256"] != sha256_file(origin)
                    or evidence["binding"]["protocol_sha256"] != protocol_sha
                    or evidence["binding"]["run_id"] != _cell_id(lane, arm, seed)
                    or report["checkpoints"] != evidence["checkpoints"]
                    or report["realized_request_spend"] != target
                    or len(evidence["attempts"]) != target
                    or not ledger_path.is_file()
                ):
                    raise ValueError("trackb_report_evolution_evidence_mismatch")
                uri = ledger_path.resolve().as_uri() + "?mode=ro"
                with closing(sqlite3.connect(uri, uri=True)) as db:
                    records = db.execute("SELECT idx, state FROM budget_requests WHERE run_id=? ORDER BY idx",
                                         (_cell_id(lane, arm, seed),)).fetchall()
                if len(records) != target or any(
                    idx != ordinal or state in {"reserved", "sent"}
                    for ordinal, (idx, state) in enumerate(records, 1)
                ):
                    raise ValueError("trackb_report_request_ledger_mismatch")
            return report
        if stage == "bstop":
            result = _bstop_cell(seed, frozen[seed], options)
        else:
            result = _evolve(cell, directory, suites[lane], baseline_by_lane[lane], options, pin, memory)
        result.update(protocol_sha256=protocol_sha, mode="mock" if mock else "live", smoke=smoke)
        b1._write_public(directory / "cell.json", result)
        return result

    with ThreadPoolExecutor(max_workers=options.workers) as pool:
        cells = list(pool.map(finish, selected))
    if len(selected) < len(_cells(stage)):
        return root / "cells"
    report = {"schema_version": "trackb-wave1-report/v1", "stage": stage, "mode": "mock" if mock else "live",
              "smoke": smoke, "cells": cells, "total_request_cap": sum(cell["total_request_cap"] for cell in cells),
              "realized_request_spend": sum(cell["realized_request_spend"] for cell in cells)}
    if stage == "star5":
        report.update(_star_report(root, cells, suites["cvrp"], options))
    elif stage == "transfer":
        report["transfer_quality"] = _transfer_report(cells, options)
    else:
        report.update(_bstop_report(root, cells, options))
    path = root / "report.json"
    b1._write_public(path, report)
    return path


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    stages = ("star5", "transfer", "bstop", "emit-mux", "seal-blind")
    parser.add_argument("command", nargs="?", choices=stages)
    parser.add_argument("--stage", choices=stages)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--mock", action="store_true")
    mode.add_argument("--live", action="store_true")
    parser.add_argument("--full-mock", action="store_true", help="use full suites and request caps in mock mode")
    parser.add_argument("--output-dir", type=Path, default=OUTPUT)
    parser.add_argument("--workers", type=int, default=3)
    parser.add_argument("--lane", choices=("cvrp", *TRANSFER_LANES))
    parser.add_argument("--arm")
    parser.add_argument("--seed", type=int, choices=SEEDS)
    parser.add_argument("--endpoint", default=PARATERA_ENDPOINT)
    parser.add_argument("--custody-dir", type=Path)
    parser.add_argument("--m5-custody-dir", type=Path)
    parser.add_argument("--private-run-dir", type=Path)
    parser.add_argument("--report-only", action="store_true", help="aggregate completed cells after mux")
    options = parser.parse_args(argv)
    if (options.command is None) == (options.stage is None):
        parser.error("supply one positional command or --stage")
    options.stage = options.command or options.stage
    if options.workers < 1 or (options.full_mock and not options.mock):
        parser.error("positive --workers required; --full-mock requires --mock")
    options.output_dir = _output_path(options.output_dir)

    if options.stage == "seal-blind":
        if options.mock or options.custody_dir is None:
            parser.error("seal-blind requires a separate external --custody-dir")
        print(_seal_blind(options.output_dir, options.custody_dir))
        return 0
    options.protocol = _protocol(options)
    if options.stage == "emit-mux":
        if not options.mock:
            if not options.protocol["blind_commitment_sha256"]:
                parser.error("live emit-mux requires a public blind commitment; run seal-blind first")
            if options.custody_dir is None:
                parser.error("live emit-mux requires --custody-dir")
            if options.private_run_dir is None:
                parser.error("live emit-mux requires --private-run-dir")
        destination = options.output_dir / (
            "mock_full" if options.full_mock else "mock_smoke" if options.mock else ""
        ) / "mux_trackb_wave1.json"
        b1._write_public(destination, _manifest(options))
        print(destination)
        return 0
    if not (options.mock or options.live):
        parser.error("experiment execution requires explicit --mock or --live")
    if options.live:
        if options.stage == "star5":
            if not options.protocol["blind_commitment_sha256"] or options.custody_dir is None:
                parser.error("live star5 requires a public commitment and an external --custody-dir")
            read_public_blind_commitment(options.output_dir / f"{BLIND}_commitment.json",
                                         expected_suite_id=BLIND, expected_sha256=options.protocol["blind_commitment_sha256"])
            _private_path(options.custody_dir)
        if options.stage == "bstop" and options.private_run_dir is None:
            parser.error("live bstop requires an external --private-run-dir")
        approval = options.output_dir / "live_approval.json"
        if not approval.is_file() or _read(approval) != {"approved_protocol_sha256": _sha256_payload(options.protocol)}:
            parser.error("live execution and reporting require approval of the protocol hash emitted by emit-mux")
        if not options.report_only:
            if options.endpoint.startswith("mock://") or os.environ.get("AGENT_SKILL_M2_MOCK") == "1":
                parser.error("live execution requires an HTTP provider and mock mode disabled")
            if os.environ.get("PARATERA_ENDPOINT", options.endpoint) != options.endpoint:
                parser.error("--endpoint differs from PARATERA_ENDPOINT")
            os.environ["PARATERA_ENDPOINT"] = options.endpoint
    print(_run_stage(options))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
