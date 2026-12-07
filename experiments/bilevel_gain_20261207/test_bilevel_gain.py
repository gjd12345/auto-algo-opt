"""Deterministic checks for the bi-level experiment's opt-in contracts."""

from __future__ import annotations

import hashlib
import json
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace

import pytest

from agent_skill_loop.interface_design.blind_commitment import _sha256_payload
from agent_skill_loop.interface_design.planner import build_design_for_template
from agent_skill_loop.interface_design.runtime import compile_hook_function, evaluate_hook_on_instance_inprocess
from agent_skill_loop.interface_design.session_bridge import write_bilevel_seed_file
from agent_skill_loop.interface_design import timed_cvrp
from agent_skill_loop.interface_design.validator import InterfaceValidator
from agent_skill_loop.milestone_checkpoint import export_sealed_checkpoints, initialize_milestone_schedule
from agent_skill_loop.request_budget import PersistentRequestBudget
from research_agent.contracts import BILEVEL_NEUTRAL_DIRECTION
from research_agent.loop import _parse_bilevel_plan, plan_bilevel_round
from research_agent.prompts import build_bilevel_messages

from . import ARMS, PROTOCOL, REPO, SEEDS, STATIC, TEMPLATES, publish_once, read_json
from . import analysis, custody, run


@pytest.fixture
def tiny_cvrp():
    return custody.mock_suite("timed-fixture")["instances"][0]


@pytest.fixture
def planner(tmp_path):
    digest = "a" * 64
    config = run._config("mock", "C", SEEDS[0], tmp_path, digest, None)
    diagnostics = {
        "suite_id": custody.DEV, "suite_sha256": digest,
        "rows": [{"id": name, "template_id": name, "slice": "all", "n": 2} for name in TEMPLATES],
    }
    plan = {"template_id": TEMPLATES[2], "direction": "Reduce route overlap.",
            "hypothesis": "Prefer complementary routes.", "rationale": "Compare on development slices.",
            "cited_rows": [TEMPLATES[2]]}
    return config, diagnostics, plan


def _budget(path, *, slots=2, per_slot=4, outer=2, **kwargs):
    return PersistentRequestBudget(
        path, slots * per_slot, slot_policy={"slots": slots, "requests_per_slot": per_slot, "outer_per_slot": outer},
        **kwargs,
    )


def _reserve(budget, purpose="eoh_probe"):
    return budget.reserve(purpose=purpose, problem="cvrp")


def _finish(budget, slot):
    assert slot is not None
    budget.mark_sent(slot)
    budget.finish(slot, "complete", status=200)


@pytest.mark.parametrize("template", TEMPLATES)
def test_timed_template_uses_shared_finalizer_and_passes_gate2(template, tiny_cvrp, monkeypatch):
    design = build_design_for_template(template, "v1", postprocess_mode="relocate_2opt")
    options = {**design.template_options, **timed_cvrp.bilevel_timed_options()}
    design = replace(design, template_options=options)
    hook = compile_hook_function(design.baseline_hook_code, hook_name=design.hook_name,
                                 expected_args=design.hook_signature)
    original = timed_cvrp._timed_relocate_2opt
    deadlines = []

    def spy(*args, **kwargs):
        deadlines.append(kwargs["deadline"])
        return original(*args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(time, "perf_counter", lambda: 10.0)
        patch.setattr(timed_cvrp, "_timed_relocate_2opt", spy)
        record = evaluate_hook_on_instance_inprocess(
            template_id=template, template_version="v1", hook_fn=hook, instance=tiny_cvrp,
            postprocess_mode="relocate_2opt", template_options=options, time_budget_ms=500,
        )
    assert deadlines == [pytest.approx(10.1)]
    assert record["timed_profile"] == "bilevel_80_20_v1"
    assert record["timed_profile_source_sha256"] == options["timed_profile_source_sha256"]
    assert (record["search_budget_ms"], record["final_postprocess_budget_ms"]) == (400, 100)
    assert record["final_postprocess_ran"] is True
    assert record["feasible_before_deadline"] is True
    assert record["first_feasible_before_deadline_ms"] == 0
    assert record["first_feasible_before_deadline_ms"] <= record["feasible_before_deadline_ms"]

    report = InterfaceValidator().validate(
        design, gate3_instances=[tiny_cvrp], gate5_n200_instances=[tiny_cvrp],
        gate5_scale_pair=(tiny_cvrp, tiny_cvrp),
    )
    assert next(gate for gate in report.gates if gate["gate_id"] == 2)["passed"]
    gate2 = report.diagnostics["gate2"]
    assert (gate2["search_budget_ms"], gate2["final_postprocess_budget_ms"]) == (400, 100)


@pytest.mark.parametrize("error", ["timed_profile_source_sha256_mismatch", "unsupported_bilevel_timed_configuration"])
def test_timed_profile_rejects_tampering_at_gate2_and_runtime(error, tiny_cvrp):
    design = build_design_for_template(STATIC, "v1", postprocess_mode="relocate_2opt")
    options = timed_cvrp.bilevel_timed_options()
    postprocess = "relocate_2opt"
    if error == "timed_profile_source_sha256_mismatch":
        options["timed_profile_source_sha256"] = "0" * 64
    else:
        postprocess = "intra_2opt"
    report = InterfaceValidator().validate(replace(design, template_options=options, postprocess_mode=postprocess))
    assert not report.passed
    assert any(failure.gate_id == 2 and failure.error_code == error for failure in report.failures)
    with pytest.raises(ValueError, match=error):
        evaluate_hook_on_instance_inprocess(template_id=STATIC, template_version="v1", hook_fn=lambda: 0,
                                            instance=tiny_cvrp, postprocess_mode=postprocess, template_options=options)


def test_slot_policy_enforces_phases_and_worker_limits(tmp_path):
    path = tmp_path / "ledger.sqlite"
    controller = _budget(path)
    assert _reserve(controller, "planner") is None
    assert controller.denial_reason == "round_slot_not_active"
    with pytest.raises(ValueError, match="round_slot_must_advance_sequentially"):
        controller.activate_slot(2)
    controller.activate_slot(1)
    controller.activate_slot(1)
    worker = _budget(path, slot_index=1, reconcile_inflight=False)
    assert worker.remaining == 4
    outer = _reserve(controller, "planner")
    with pytest.raises(ValueError, match="round_slot_has_unsettled_requests"):
        controller.activate_slot(2)
    _finish(controller, outer)
    _finish(worker, _reserve(worker))
    assert worker.remaining == 2
    assert _reserve(controller, "planner") is None
    assert controller.denial_reason == "outer_round_phase_closed"

    # Independent worker bindings share a single SQLite slot quota.
    peers = [_budget(path, slot_index=1, reconcile_inflight=False) for _ in range(4)]
    with ThreadPoolExecutor(max_workers=len(peers)) as pool:
        slots = list(pool.map(_reserve, peers))
    assert sorted(slot.index for slot in slots if slot is not None) == [3, 4]
    for peer, slot in zip(peers, slots, strict=True):
        if slot is None:
            assert peer.denial_reason == "round_slot_exhausted"
        else:
            _finish(peer, slot)
    assert worker.remaining == 0 and controller.remaining == 4
    controller.activate_slot(2)
    assert _reserve(worker) is None and worker.denial_reason == "round_slot_not_active"
    for _ in range(2):
        _finish(controller, _reserve(controller, "planner"))
    assert _reserve(controller, "planner") is None
    assert controller.denial_reason == "outer_round_request_budget_exhausted"
    assert [row["round_slot"] for row in controller.request_records()] == [1, 1, 1, 1, 2, 2]


def test_recovery_charges_unknown_and_fences_stale_owner(tmp_path):
    path = tmp_path / "ledger.sqlite"
    old = _budget(path)
    old.activate_slot(1)
    interrupted = _reserve(old, "planner")
    assert interrupted is not None
    old.mark_sent(interrupted)
    recovered = _budget(path, reconcile_inflight=True)
    recovered.activate_slot(1)
    assert recovered.reconciled_unknown_count == 1
    assert recovered.used == 1
    row = recovered.request_records()[0]
    assert row["state"] == "unknown" and row["input_tokens"] is None and row["round_slot"] == 1
    assert _reserve(old, "planner") is None
    assert old.denial_reason == "stale_owner_superseded"
    _finish(recovered, _reserve(recovered, "planner"))
    assert _reserve(recovered, "planner") is None
    assert recovered.denial_reason == "outer_round_request_budget_exhausted"


def test_checkpoint_barrier_seals_only_settled_prefix(tmp_path):
    path = tmp_path / "ledger.sqlite"
    budget = _budget(path, strict_checkpoint_barriers=True, checkpoint_budgets=(2,))
    initialize_milestone_schedule(
        path, run_id=budget.run_id, checkpoint_budgets=(2,),
        baseline_solver={"hook_code_sha256": "baseline"},
        baseline_dev_eval={"all_feasible": True, "completion_rate": 1, "penalized_mean_objective": 0},
        dev_suite_hash="development", solve_budget_ms=500,
    )
    budget.activate_slot(1)
    first, second = _reserve(budget, "planner"), _reserve(budget, "planner")
    assert first is not None and second is not None
    _finish(budget, first)
    assert _reserve(budget) is None and budget.denial_reason == "checkpoint_pending"
    assert not export_sealed_checkpoints(path, budget.run_id, tmp_path / "checkpoints")
    _finish(budget, second)
    checkpoint_dir = tmp_path / "checkpoints"
    assert export_sealed_checkpoints(path, budget.run_id, checkpoint_dir)
    receipt_path = checkpoint_dir / "frozen_checkpoint_2.json"
    receipt = read_json(receipt_path)
    assert receipt["settled_through_ordinal"] == 2 and receipt["winner_source_ordinal"] == 0
    assert receipt["best_dev_objective"] == 0
    _finish(budget, _reserve(budget))
    export_sealed_checkpoints(path, budget.run_id, checkpoint_dir)
    assert read_json(receipt_path) == receipt


@pytest.mark.parametrize("form", ["raw", "json_fence", "plain_fence"])
def test_parse_valid_plan_and_raw_json_prompt(planner, form):
    config, diagnostics, plan = planner
    payload = json.dumps(plan)
    if form == "json_fence":
        payload = f"```json\r\n{payload}\r\n```"
    if form == "plain_fence":
        payload = f"```\n{payload}\n```"
    assert _parse_bilevel_plan(payload, config, set(TEMPLATES)) == plan
    prompt = build_bilevel_messages(diagnostics, allowed_templates=TEMPLATES, previous_template=None, correction=False)
    assert "raw JSON only" in prompt[0]["content"] and "no Markdown code fences" in prompt[0]["content"]


def test_parser_rejects_prose_multiple_fences_and_invalid_schema(planner):
    config, _, plan = planner
    payload = json.dumps(plan)
    fence = f"```json\n{payload}\n```"
    invalid = [f"Here is the plan:\n{fence}", f"{fence}\nMore prose.", f"{fence}\n{fence}",
               f"```json\n{fence}\n```", "```json\n{broken JSON}\n```", " " * 4001 + payload,
               json.dumps({**plan, "budget": 500}), json.dumps({**plan, "cited_rows": ["held-out-id"]}),
               json.dumps({**plan, "cited_rows": [TEMPLATES[2], TEMPLATES[2]]})]
    for raw in invalid:
        with pytest.raises(ValueError):
            _parse_bilevel_plan(raw, config, set(TEMPLATES))


@pytest.mark.parametrize("previous", [None, TEMPLATES[1], TEMPLATES[3]])
def test_planner_charges_two_attempts_and_replays_fallback(planner, tmp_path, previous):
    config, diagnostics, plan = planner
    ledger = tmp_path / "ledger.sqlite"
    path = tmp_path / "decision.json"
    budget = _budget(ledger)
    kwargs = dict(config=config, round_id=1, diagnostics=diagnostics, previous_template=previous, receipt_path=path)
    result = plan_bilevel_round(budget=budget, mock_responses=[None, "invalid", json.dumps(plan)], **kwargs)
    assert result["fallback"] and result["template_id"] == (previous or STATIC)
    assert result["direction"] == BILEVEL_NEUTRAL_DIRECTION
    assert [attempt["error"] for attempt in result["attempts"]] == ["invalid_decision", "invalid_decision"]
    assert budget.used == 2
    restarted = _budget(ledger, reconcile_inflight=True)
    assert plan_bilevel_round(budget=restarted, mock_responses=[json.dumps(plan)], **kwargs) == result
    path.unlink()  # The individual attempt receipts still exist.
    assert plan_bilevel_round(budget=restarted, mock_responses=[json.dumps(plan)], **kwargs) == result
    assert restarted.used == 2


def test_planner_restarts_after_send_without_attempt_receipt(planner, tmp_path):
    config, diagnostics, plan = planner
    ledger = tmp_path / "ledger.sqlite"
    budget = _budget(ledger)
    budget.activate_slot(1)
    interrupted = _reserve(budget, "planner")
    assert interrupted is not None
    budget.mark_sent(interrupted)
    recovered = _budget(ledger, reconcile_inflight=True)
    payload = "```json\n" + json.dumps(plan) + "\n```"
    result = plan_bilevel_round(config=config, budget=recovered, round_id=1, diagnostics=diagnostics,
                                previous_template=None, receipt_path=tmp_path / "recovered.json",
                                mock_responses=[None, payload])
    assert result["fallback"] is False and result["template_id"] == plan["template_id"]
    assert result["attempts"][0]["error"] == "interrupted_without_decision_receipt"
    assert [row["state"] for row in recovered.request_records()] == ["unknown", "complete"]


def test_seed_file_pins_canonical_then_truncates_verified_population(tmp_path):
    path = tmp_path / "seeds.json"
    entries = [{"algorithm": name, "code": name} for name in ("canonical", "warm-one", "warm-two")]
    receipt = write_bilevel_seed_file(path, entries, canonical_code="canonical", pop_size=2)
    assert read_json(path) == entries[:2]
    assert receipt["seed_file_sha256"] == hashlib.sha256(path.read_bytes()).hexdigest()
    assert receipt["seed_file_code_sha256"] == [hashlib.sha256(entry["code"].encode()).hexdigest() for entry in entries[:2]]
    assert receipt["canonical_seed_sha256"] == receipt["seed_file_code_sha256"][0]
    with pytest.raises(ValueError, match="bilevel_seed_file_duplicate_code"):
        write_bilevel_seed_file(path, [entries[0], {**entries[0], "algorithm": "same code"}],
                                canonical_code="canonical", pop_size=2)
    with pytest.raises(ValueError, match="bilevel_canonical_seed_mismatch"):
        write_bilevel_seed_file(path, list(reversed(entries)), canonical_code="canonical", pop_size=2)
    assert read_json(path) == entries[:2]


def _fixture_seal(*, suite_id, commitment_path, sealed_path, **kwargs):
    fixture = custody.mock_suite(suite_id)["instances"][0]
    instances = [{**fixture, "instance_id": f"blind-{index}", "depot": [float(index), 0.0]} for index in range(120)]
    shared = {"suite_id": suite_id, "instance_count": 120, "generator_source_sha256": "fixture",
              "distance_convention": "euc_2d_float", "vehicle_limit_policy": "unconstrained",
              "suite_content_sha256": _sha256_payload(instances)}
    publish_once(sealed_path, {**shared, "instances": instances, "sealed_seed_token": "fixture"})
    publish_once(commitment_path, {**shared, "schema_version": "bilevel-gain-commitment/v1",
                                  "instances": [{"instance_id": row["instance_id"], "instance_sha256": _sha256_payload(row)}
                                                for row in instances]})


@pytest.mark.parametrize("single_principal", [False, True])
def test_custody_seal_modes_preserve_original_evaluation_principal(tmp_path, monkeypatch, single_principal):
    # Exercise real commitment publication and verification without writing outside the pytest directory.
    private = tmp_path / "external-fixture"
    private.mkdir()
    monkeypatch.setattr(custody, "_live_directory", lambda path: private)
    monkeypatch.setattr(custody, "_seal_cvrp_blind_120_suite", _fixture_seal)
    monkeypatch.setattr(custody, "load_dev_or_public_suite", lambda *a, **kw: {"instances": []})
    monkeypatch.setattr(custody, "load_search_suite", lambda: {"instances": []})
    monkeypatch.setattr(custody, "load_public_suites", lambda: [])
    monkeypatch.setattr(custody, "principal", lambda: "S-1-custodian")
    root = tmp_path / "public"
    options = {"single_principal_host": True} if single_principal else {}
    sha = custody.seal_blind(root, mode="live", custody_dir=private, **options)
    commitment, _ = custody.read_commitment(root, "live")
    assert commitment["custody_isolation_mode"] == (
        "single_principal_external_path" if single_principal else "distinct_principal"
    )
    assert "sealed_seed_token" not in commitment
    if single_principal:
        assert custody.read_commitment(root, "live", for_search=True)[1] == sha
    else:
        with pytest.raises(PermissionError, match="search_and_blind_custody_must_use_distinct_principals"):
            custody.read_commitment(root, "live", for_search=True)
    roster = {"blind_commitment_sha256": sha}
    opened = custody.open_blind(root, mode="live", roster=roster, custody_dir=private)
    assert len(opened["instances"]) == 120 and "sealed_seed_token" not in opened
    monkeypatch.setattr(custody, "principal", lambda: "S-1-search")
    assert custody.read_commitment(root, "live", for_search=True)[1] == sha
    with pytest.raises(PermissionError, match="original_custody_principal"):
        custody.open_blind(root, mode="live", roster=roster, custody_dir=private)
    path = root / custody.COMMITMENT_NAME
    path.write_text(json.dumps({**commitment, "custody_isolation_mode": "unknown"}), encoding="utf-8")
    with pytest.raises(ValueError, match="unexpected_custody_isolation_mode"):
        custody.read_commitment(root, "live", for_search=True)


def test_role_and_geometry_guards(tiny_cvrp):
    for suite in (custody.BLIND, PROTOCOL["suites"]["selection_excluded"], *custody.PUBLIC):
        with pytest.raises(PermissionError, match="only_registered_dev_24"):
            custody.load_search_suite(suite)
    with pytest.raises(ValueError, match="outside_repository"):
        custody._live_directory(REPO / "build" / "illegal_custody")
    for protected in (".agent_skill_custody_existing", ".trackb_custody", ".secrets"):
        with pytest.raises(ValueError, match="existing_custody_area_is_excluded"):
            custody._live_directory(REPO.parent / protected / "anything")
    rekeyed = {**tiny_cvrp, "instance_id": "different-id", "customer_coordinates": tiny_cvrp["customer_coordinates"][::-1],
               "demands": tiny_cvrp["demands"][::-1]}
    with pytest.raises(ValueError, match="blind_instance_content_overlap"):
        custody.reject_overlap([tiny_cvrp], [rekeyed])


def test_usage_distinguishes_zero_missing_and_no_requests():
    records = [
        dict(request_id="outer", purpose="planner", state="complete", sent_at_utc="sent",
             input_tokens=0, output_tokens=0, estimated_cost_usd=0),
        dict(request_id="inner", purpose="eoh_probe", state="unknown", sent_at_utc="sent",
             input_tokens=None, output_tokens=7, estimated_cost_usd=None),
    ]
    usage = analysis.usage(records)
    assert usage["outer"]["estimated_cost_usd"]["value"] == 0
    assert usage["total"]["prompt_tokens"] == {"value": None, "known_subtotal": 0, "known_attempts": 1, "missing_attempts": 1}
    assert usage["total"]["completion_tokens"]["value"] == 7
    assert usage["total"]["total_tokens"]["value"] is None
    assert usage["total"]["estimated_cost_usd"]["missing_attempts"] == 1
    assert analysis.usage(records[:1])["inner"]["total_tokens"]["value"] == 0
    with pytest.raises(ValueError, match="duplicate_physical_request"):
        analysis.usage([records[0], records[0]])


def test_right_censor_bounds():
    result = analysis.quantiles([0, 3, 7], n=4, deadline=25)
    assert result == {"n": 4, "censored": 1, "p50_ms": 3, "p50_lower_bound_ms": 3,
                      "p95_ms": None, "p95_lower_bound_ms": 25}
    assert analysis.quantiles([], n=0, deadline=25)["p95_lower_bound_ms"] is None
    with pytest.raises(ValueError, match="invalid_deadline_observations"):
        analysis.quantiles([26], n=1, deadline=25)


def _score_rows():
    return [
        {"arm": arm, "seed": seed, "suite": "blind", "checkpoint": 30, "deadline_ms": 500, "fleet": "free_fleet",
         "instance_id": "bind-instance", "source_suite": custody.BLIND, "stratum": "s1",
         "reference": 10, "reference_kind": "solver_reference", "target_k": 2, "target_k_source": "fixture",
         "strict_return": 10 + index, "feasible_before_deadline": 10 + index, "solve_ms": 4, "first_feasible_ms": 0}
        for seed in SEEDS for index, arm in enumerate(ARMS)
    ]


def test_pairing_rejects_mismatched_reference_or_roster():
    rows = _score_rows()[:3]
    assert set(analysis.pair_arms(rows)) == set(ARMS)
    with pytest.raises(ValueError, match="paired_reference_or_strata_mismatch"):
        analysis.pair_arms([*rows[:2], {**rows[2], "reference": 11}])
    with pytest.raises(ValueError, match="unpaired_instance_roster"):
        analysis.pair_arms(rows[:2])
    with pytest.raises(ValueError, match="duplicate_or_unknown_arm_instance"):
        analysis.pair_arms([*rows, rows[0]])


def test_paired_bootstrap_holm_and_exact_primary_family():
    paired = analysis.paired_test([2, 3, 5], [1, 2, 4], ["a", "a", "b"], seed=13, draws=400)
    assert paired["n_pairs"] == 3 and paired["mean_difference"] == 1
    assert paired["bootstrap_ci95"] == [1, 1]
    assert analysis.paired_test([4], [4], ["a"], seed=13, draws=10)["p"] == 1
    assert analysis.paired_test([], [], [], seed=13)["p"] is None
    tests = [{"p": p} for p in (0.01, None, 0.03, 0.001, 0.02, 1.0)]
    analysis.holm(tests)
    assert [row["p_holm"] for row in tests] == pytest.approx([0.05, None, 0.09, 0.006, 0.08, 1.0])
    rows = _score_rows()
    summary = analysis.summarize_scores(rows, mode="mock", draws=20)
    primary, = [family for family in summary["inference_families"] if family["primary"]]
    assert [f"{row['seed']}:{row['contrast']}" for row in primary["tests"]] == (
        PROTOCOL["metrics"]["primary_holm_family"]["tests"]
    )
    with pytest.raises(ValueError, match="incomplete_six_test_holm_family"):
        analysis.summarize_scores(rows[:-3], mode="mock", draws=20)


def test_checked_in_arm_b_schedules():
    assert {str(seed): run.arm_b_schedule(seed) for seed in SEEDS} == PROTOCOL["random_schedule"]


@pytest.mark.parametrize("directory", ["knowledge_store", "benchmarks", "eoh_frozen", ".secrets"])
def test_cli_rejects_protected_output_roots(directory, capsys):
    with pytest.raises(SystemExit) as raised:
        run.main(["seal-blind", "--mode", "mock", "--root", str(REPO / directory / "ignored")])
    assert raised.value.code == 2
    assert "use a dedicated experiment output directory" in capsys.readouterr().err


def test_cli_passes_explicit_single_principal_option(tmp_path, monkeypatch, capsys):
    def seal(root, **options):
        assert root == tmp_path
        assert options == {"mode": "live", "custody_dir": tmp_path / "external", "single_principal_host": True}
        return "fixture-commitment"

    monkeypatch.setattr(run.custody, "seal_blind", seal)
    monkeypatch.setattr(run, "offline_environment", lambda: None)
    assert run.main(["seal-blind", "--mode", "live", "--root", str(tmp_path),
                     "--custody-dir", str(tmp_path / "external"), "--single-principal-host"]) == 0
    assert capsys.readouterr().out.strip() == "fixture-commitment"


def test_redteam_regressions_surrogate_retry_orphan_and_strata(planner, tiny_cvrp, tmp_path, monkeypatch):
    config, diagnostics, plan = planner
    # 1. Lone surrogate rejected before receipt write
    bad_surrogate = json.dumps({**plan, "direction": "bad \\ud800 text"}).replace("\\\\ud800", "\\ud800")
    with pytest.raises(ValueError, match="bilevel_plan_text_invalid"):
        _parse_bilevel_plan(bad_surrogate, config, set(TEMPLATES))

    # 2. Retry index recorded accurately for outer attempt 2
    ledger = tmp_path / "retry_ledger.sqlite"
    budget = _budget(ledger)
    plan_bilevel_round(
        config=config, budget=budget, round_id=1, diagnostics=diagnostics,
        previous_template=None, receipt_path=tmp_path / "retry_decision.json",
        mock_responses=[None, json.dumps(plan)],
    )
    assert analysis.usage(budget.request_records())["outer"]["retries"] == 1

    # 3. Orphaned pending candidate_provenance on a complete checkpoint request is settled on recovery
    orphan_ledger = tmp_path / "orphan_ckpt.sqlite"
    b1 = _budget(orphan_ledger, slots=2, per_slot=2, outer=0, strict_checkpoint_barriers=True, checkpoint_budgets=(2,))
    initialize_milestone_schedule(
        orphan_ledger, run_id=b1.run_id, checkpoint_budgets=(2,),
        baseline_solver={"hook_code_sha256": "baseline"},
        baseline_dev_eval={"all_feasible": True, "completion_rate": 1, "penalized_mean_objective": 10.0},
        dev_suite_hash="dev", solve_budget_ms=500,
    )
    b1.activate_slot(1)
    s1, s2 = _reserve(b1, "eoh_probe"), _reserve(b1, "eoh_generation")
    _finish(b1, s1)
    _finish(b1, s2)
    # Leave candidate_provenance pending after request 2 completed (simulated crash before settlement)
    b2 = _budget(orphan_ledger, slots=2, per_slot=2, outer=0, strict_checkpoint_barriers=True,
                 checkpoint_budgets=(2,), reconcile_inflight=True)
    assert export_sealed_checkpoints(orphan_ledger, b2.run_id, tmp_path / "orphan_out")
    b2.activate_slot(2)
    assert _reserve(b2, "eoh_probe") is not None

    # 4. Public strata use source_suite while blind strata use cell
    raw = {
        "returned_before_deadline": True, "returned_before_deadline_objective": 9.5,
        "feasible_before_deadline": True, "feasible_before_deadline_objective": 9.5,
        "solve_ms": 5.0, "first_feasible_before_deadline_ms": 1.0,
        "final_postprocess_ran": True, "timed_profile": "bilevel_80_20_v1",
    }
    inst = {**tiny_cvrp, "exact_k_target_source": "fixture"}
    assert analysis.score_projection(inst, raw, fleet="free_fleet", deadline_ms=500, suite_id=custody.BLIND)["stratum"] == "fixture-0"
    assert analysis.score_projection(inst, raw, fleet="free_fleet", deadline_ms=500, suite_id="cvrp_ext_eohs_256")["stratum"] == "cvrp_ext_eohs_256"

    # 5. Static merge records feasible singleton incumbent even if hook crosses 80% search cutoff
    design = build_design_for_template(STATIC, "v1", postprocess_mode="relocate_2opt")
    options = {**design.template_options, **timed_cvrp.bilevel_timed_options()}
    clock = [10.0]

    def slow_hook(dist, dem, cap, i_idx, j_idx):
        clock[0] = 10.45  # cross 400 ms search cutoff (10.40), before 500 ms solve deadline (10.50)
        return dist[0, i_idx] + dist[0, j_idx] - dist[i_idx, j_idx]

    with monkeypatch.context() as patch:
        patch.setattr(time, "perf_counter", lambda: clock[0])
        rec = evaluate_hook_on_instance_inprocess(
            template_id=STATIC, template_version="v1", hook_fn=slow_hook, instance=tiny_cvrp,
            postprocess_mode="relocate_2opt", template_options=options, time_budget_ms=500,
        )
    assert rec["feasible_before_deadline"] is True
    assert rec["final_postprocess_ran"] is True

