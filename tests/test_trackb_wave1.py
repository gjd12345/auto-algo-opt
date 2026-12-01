"""Offline acceptance checks for the Track B Wave 1 protocol."""

from __future__ import annotations

import hashlib
import json
import socket
import struct
from dataclasses import FrozenInstanceError
from pathlib import Path
from typing import Any

import pytest

from agent_skill_loop.benchmark import load_profile_suite
from agent_skill_loop.cvrp_workbench.suites import BENCHMARK_ID
from agent_skill_loop.interface_design import math_closed_loop as math_loop
from tools import run_trackb_wave1 as runner
from tools.multi_task_mux import _load_manifest
from tools.run_m4_math_closure import compute_hrk_radial_lower_bound


ROOT = Path(__file__).resolve().parents[1]
SEEDS = {20261124, 20261125, 20261126}
STAR_ARMS = {
    "arm_0_blackbox",
    "arm_1_math_loop",
    "arm_2_kb_365",
    "arm_3_offline_principle_mem",
    "arm_4_full_framework",
}
TRANSFER_LANES = {"tsp_l2", "bpp_offline"}
TRANSFER_ARMS = {"blackbox", "cvrp_offline_principle_mem"}
RISK_ARM = "risk_bounded_adaptive_stop"
EXTERNAL_COUNTS = {
    "cvrp_ext_eohs_256": 256,
    "cvrp_ext_cvrplib_abp_74": 74,
    "cvrp_ext_cvrplib_x_100": 100,
}


def test_layered_radial_bound_is_exact_on_tied_radii_and_dominates_on_430() -> None:
    # Outside radius one there is one full truck of demand. At radius one two
    # additional customers bring the inner annulus to two truckloads.
    radii = [1.0, 4.0, 1.0, 0.0]
    demands = [2, 5, 1, 5]
    assert math_loop.layered_radial_bound(radii, demands, 5) == 2 * (2 * 1 + 1 * 3)
    assert math_loop.layered_radial_bound([0.0], [5], 5) == 0.0
    assert math_loop.layered_radial_bound([3.0], [0], 5) == 0.0

    checked = 0
    violations = []
    for profile, count in EXTERNAL_COUNTS.items():
        suite = load_profile_suite(BENCHMARK_ID, profile, split="heldout")
        instances = suite["instances"]
        assert len(instances) == count
        convention = suite["distance_convention"]
        for instance in instances:
            classic, layered = math_loop.cvrp_radial_bounds(instance, convention)
            expected = compute_hrk_radial_lower_bound(instance, convention)
            assert classic == pytest.approx(expected, rel=1e-12)
            if layered < classic:
                violations.append((profile, instance["instance_id"]))
            checked += 1
    assert checked == 430
    assert violations == []


def test_context_quota_hard_bounds_and_determinism() -> None:
    cards = [f"Card {index} " + "concise " * 1200 for index in range(20)]
    qualifiers = ("early", "local", "bounded", "cheap", "stable", "feasible", "compatible")
    rules = [f"Prefer {word} moves that preserve optionality." for word in qualifiers]
    rules.insert(0, "Discard an overlong sentence " + "entirely " * 1200 + "now.")
    kwargs = {
        "kb_summaries": cards,
        "principle_rules": rules,
        "include_math": True,
    }
    quota = math_loop.build_context_quota(**kwargs)
    assert len(quota.kb_summaries) == math_loop.MAX_KB_SUMMARIES == 3
    assert len(quota.principle_rules) == math_loop.MAX_PRINCIPLE_RULES == 5
    assert 0 < len(quota.primitive_table) <= math_loop.MAX_PRIMITIVES
    assert max(map(len, quota.kb_summaries)) <= math_loop.MAX_KB_SUMMARY_CHARS
    assert max(map(len, quota.principle_rules)) <= math_loop.MAX_PRINCIPLE_RULE_CHARS
    assert len("\n".join(quota.primitive_table)) <= math_loop.MAX_PRIMITIVE_TABLE_CHARS
    assert len(quota.render()) <= math_loop.MAX_CONTEXT_CHARS
    assert quota.render() == math_loop.build_context_quota(**kwargs).render()
    assert "Card 19" not in quota.render()
    assert "compatible moves" not in quota.render()
    assert "overlong" not in quota.render()


def test_principle_memory_is_frozen_and_strips_source_code_and_sensitive_data(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    prose = "Favor feasible moves that preserve room for later insertions."
    stripped = math_loop.strip_principle_rules([
        prose,
        "```python\ndef solve(request):\n    return request\n```",
        "Prefer `np.argmin(scores)` near the depot.",
        "sealed_seed_token = 'token-fixture'",
        "customer_coordinates = [[19, 31]]",
        "demands = [17]",
    ])
    assert prose in stripped
    text = "\n".join(stripped)
    for forbidden in ("def solve", "return request", "np.argmin", "token-fixture", "[[19, 31]]", "[17]"):
        assert forbidden not in text

    def unexpected_read(*args: Any, **kwargs: Any) -> Any:
        pytest.fail("The frozen principle loader attempted a runtime file read")

    with monkeypatch.context() as guard:
        guard.setattr(Path, "open", unexpected_read)
        memory = math_loop.load_offline_principle_memory()
        digest = memory.sha256
    assert "dev_seed/source_memory/cvrp_construct" in memory.source
    assert memory.rules == math_loop.strip_principle_rules(memory.rules)
    assert len(memory.rules) == 5 <= math_loop.MAX_PRINCIPLE_RULES
    assert all(len(rule) <= math_loop.MAX_PRINCIPLE_RULE_CHARS for rule in memory.rules)
    assert len(digest) == 64 and int(digest, 16)
    assert memory == math_loop.load_offline_principle_memory()
    with pytest.raises(FrozenInstanceError):
        memory.rules = ()  # type: ignore[misc]


def test_pruning_preserves_behavior_and_observable_errors() -> None:
    source = """\
def score(distance, load):
    discarded = 17
    travel = 2 * distance
    penalty = load * load
    return travel + penalty

def may_raise():
    unused = 1 / 0
    return 1
"""
    pruning = math_loop.prune_dead_variables(source)
    assert pruning.dead_assignment_count == 1
    assert pruning.nodes_after < pruning.nodes_before
    assert 0 < pruning.intron_rate < 1
    assert "discarded" not in pruning.source
    assert pruning.term_attribution
    before: dict[str, Any] = {}
    after: dict[str, Any] = {}
    exec(source, before)
    exec(pruning.source, after)
    for distance, load in ((0, 0), (1, 5), (3.25, -1), (1e-3, 1e3)):
        assert before["score"](distance, load) == after["score"](distance, load)
    for namespace in (before, after):
        with pytest.raises(ZeroDivisionError):
            namespace["may_raise"]()


@pytest.fixture
def prohibit_live_connections(monkeypatch: pytest.MonkeyPatch) -> None:
    connect = socket.socket.connect
    connect_ex = socket.socket.connect_ex

    def checked_connect(sock: socket.socket, address: Any) -> Any:
        if sock.family in (socket.AF_INET, socket.AF_INET6):
            assert address[0] in {"localhost", "127.0.0.1", "::1"}, address
        return connect(sock, address)

    def checked_connect_ex(sock: socket.socket, address: Any) -> Any:
        if sock.family in (socket.AF_INET, socket.AF_INET6):
            assert address[0] in {"localhost", "127.0.0.1", "::1"}, address
        return connect_ex(sock, address)

    monkeypatch.setattr(socket.socket, "connect", checked_connect)
    monkeypatch.setattr(socket.socket, "connect_ex", checked_connect_ex)


def _read_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def _run_mock(stage: str, output: Path, report_dir: str) -> dict[str, Any]:
    assert runner.main([stage, "--mock", "--output-dir", str(output)]) == 0
    report = _read_json(output / "mock_smoke" / report_dir / "report.json")
    assert report["mode"] == "mock"
    assert report["stage"] == stage
    return report


def _assert_public_fields(value: Any) -> None:
    if isinstance(value, dict):
        assert not value.keys() & {"depot", "customer_coordinates", "coordinates", "demands", "sealed_seed_token"}
        for child in value.values():
            _assert_public_fields(child)
    elif isinstance(value, list):
        for child in value:
            _assert_public_fields(child)


def _fitness_bits(key: list[Any] | tuple[Any, ...]) -> tuple[Any, ...]:
    return tuple(struct.pack("!d", value) if isinstance(value, float) else value for value in key)


def test_star5_mock_shared_inner_fitness_and_arm_design(
    tmp_path: Path, prohibit_live_connections: None,
) -> None:
    report = _run_mock("star5", tmp_path, "star5")
    _assert_public_fields(report)
    assert report["total_request_cap"] == 1500
    assert report["planned_external_suite_counts"] == EXTERNAL_COUNTS
    assert report["bootstrap_samples"] == 10_000
    for budget in ("36", "100"):
        for dataset in ("blind_120", "external_430"):
            quality = report["quality"][budget][dataset]
            assert set(quality["by_seed"]) == set(map(str, SEEDS))
            assert set(quality["cross_seed_std"]) == STAR_ARMS
        for metrics in report["scale_and_ast"][budget].values():
            assert set(map(float, metrics["scale_drift"])) == {10.0 ** power for power in range(-3, 4)}
            assert metrics["ast_node_count"] > 0
            assert 0 <= metrics["dead_variable_intron_rate"] < 1
    cells = report["cells"]
    assert len(cells) == 15
    assert {(cell["arm"], cell["seed"]) for cell in cells} == {
        (arm, seed) for arm in STAR_ARMS for seed in SEEDS
    }
    principle_digest = math_loop.load_offline_principle_memory().sha256
    attempt_fitness: dict[int, set[tuple[Any, ...]]] = {seed: set() for seed in SEEDS}
    for cell in cells:
        assert cell["lane"] == "cvrp"
        assert cell["total_request_cap"] == 100
        assert cell["checkpoint_budgets"] == [36, 100]
        assert set(cell["checkpoints"]) == {"36", "100"}
        assert 0 < cell["realized_request_spend"] <= cell["total_request_cap"]
        expected_memory = principle_digest if cell["arm"] in {
            "arm_3_offline_principle_mem", "arm_4_full_framework",
        } else None
        assert cell["principle_memory_sha256"] == expected_memory
        if cell["arm"] in {"arm_2_kb_365", "arm_4_full_framework"}:
            assert cell["kb_pin"]["release_id"] == "20261127-main-co-workbench-m6-final"
            assert cell["kb_pin"]["entry_count"] == 365
        else:
            assert cell["kb_pin"] is None
        assert cell["math_closed_loop"] is (cell["arm"] in {"arm_1_math_loop", "arm_4_full_framework"})
        if cell["arm"] == "arm_4_full_framework":
            audits = cell["context_audits"]
            assert len(audits) == cell["realized_request_spend"]
            for audit in audits:
                assert 0 < audit["kb_summary_count"] <= math_loop.MAX_KB_SUMMARIES
                assert 0 < audit["principle_rule_count"] <= math_loop.MAX_PRINCIPLE_RULES
                assert 0 < audit["primitive_table_chars"] <= math_loop.MAX_PRIMITIVE_TABLE_CHARS
                assert 0 < audit["total_chars"] <= math_loop.MAX_CONTEXT_CHARS
            assert any(audit["dead_variable_intron_rate"] > 0 for audit in cell["proposal_audits"])
        evolution = _read_json(Path(cell["source"]))
        _assert_public_fields(evolution)
        attempts = evolution["attempts"]
        assert len(attempts) == cell["realized_request_spend"]
        assert all(row["status"] == "evaluated" for row in attempts)
        attempt_fitness[cell["seed"]].add(tuple(_fitness_bits(row["fitness"]) for row in attempts))
    for seed in SEEDS:
        fingerprints = {cell["fitness_fingerprint"] for cell in cells if cell["seed"] == seed}
        assert None not in fingerprints and "" not in fingerprints
        assert len(fingerprints) == 1
        assert len(attempt_fitness[seed]) == 1

    # Exercise the real key on binary-representable and non-exact decimal
    # objectives. Adding contradictory math evidence must preserve its bits.
    rows = [
        {"scored_objective": 0.1, "completed": True, "feasible": True},
        {"scored_objective": 0.375, "completed": True, "feasible": True},
    ]
    expected = runner.selection_key(rows, request=0)
    assert any(isinstance(value, float) for value in expected)
    for evidence in ({}, {"gap_to_R_layer": 1e30}, {"R_layer": 0.0, "delta_layer": -1e30}):
        actual = runner.selection_key([dict(row, **evidence) for row in rows], request=0)
        assert _fitness_bits(actual) == _fitness_bits(expected)


def test_transfer_mock_uses_same_frozen_cvrp_rules_for_tsp_and_bpp(
    tmp_path: Path, prohibit_live_connections: None,
) -> None:
    report = _run_mock("transfer", tmp_path, "transfer")
    _assert_public_fields(report)
    cells = report["cells"]
    assert len(cells) == 12
    assert report["total_request_cap"] == 432
    assert {(cell["lane"], cell["arm"], cell["seed"]) for cell in cells} == {
        (lane, arm, seed) for lane in TRANSFER_LANES for arm in TRANSFER_ARMS for seed in SEEDS
    }
    principle_digest = math_loop.load_offline_principle_memory().sha256
    for lane in TRANSFER_LANES:
        assert sum(cell["total_request_cap"] for cell in cells if cell["lane"] == lane) == 216
        assert set(report["transfer_quality"][lane]["by_seed"]) == set(map(str, SEEDS))
    for cell in cells:
        assert cell["total_request_cap"] == 36
        assert 0 < cell["realized_request_spend"] <= 36
        expected_memory = principle_digest if cell["arm"] == "cvrp_offline_principle_mem" else None
        assert cell["principle_memory_sha256"] == expected_memory


def test_bstop_mock_excludes_non_candidates_and_pairs_frozen_baseline(
    tmp_path: Path, prohibit_live_connections: None,
) -> None:
    frozen = ROOT / "experiments/milestone6_wave2_c2_b1/eval/b1_eval_report.json"
    frozen_before = hashlib.sha256(frozen.read_bytes()).digest()
    baselines = {row["seed"]: row for row in _read_json(frozen)["points"] if row["arm"] == "no_early_stop"}
    report = _run_mock("bstop", tmp_path, "b_stop_clean")
    _assert_public_fields(report)
    assert hashlib.sha256(frozen.read_bytes()).digest() == frozen_before
    cells = report["cells"]
    assert len(cells) == 3
    assert report["total_request_cap"] == 300
    assert 0 < report["realized_request_spend"] <= 300
    assert {(cell["arm"], cell["seed"]) for cell in cells} == {(RISK_ARM, seed) for seed in SEEDS}
    for cell in cells:
        assert cell["total_request_cap"] == 100
        assert 0 < cell["realized_request_spend"] <= 100
        baseline = cell["frozen_baseline"]
        expected = baselines[cell["seed"]]
        for key in ("arm", "seed", "requests_used", "champion_source_sha256"):
            assert baseline[key] == expected[key]
        decision = cell["stop_decision"]
        assert decision["stop"] is True
        assert decision["t"] == cell["realized_request_spend"] < 100
        assert decision["excluded_non_candidate_attempts"] == cell["excluded_non_candidate_attempts"] > 0


def test_emit_mux_mock_covers_each_cell_once(
    tmp_path: Path, prohibit_live_connections: None,
) -> None:
    assert runner.main(["emit-mux", "--mock", "--output-dir", str(tmp_path)]) == 0
    panes = _load_manifest(tmp_path / "mock_smoke" / "mux_trackb_wave1.json")
    assert len(panes) == 30
    commands = [pane["command"] for pane in panes]
    assert all("--mock" in argv for argv in commands)
    cells = {
        (argv[argv.index("--lane") + 1], argv[argv.index("--arm") + 1], int(argv[argv.index("--seed") + 1]))
        for argv in commands
    }
    assert cells == (
        {(lane, arm, seed) for lane in TRANSFER_LANES for arm in TRANSFER_ARMS for seed in SEEDS}
        | {("cvrp", arm, seed) for arm in STAR_ARMS | {RISK_ARM} for seed in SEEDS}
    )


@pytest.mark.parametrize(
    ("has_commitment", "missing_flag", "message"),
    [
        (False, None, "run seal-blind first"),
        (True, "--custody-dir", "requires --custody-dir"),
        (True, "--private-run-dir", "requires --private-run-dir"),
    ],
)
def test_emit_mux_live_requires_commitment_and_directories(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
    has_commitment: bool, missing_flag: str | None, message: str,
) -> None:
    if has_commitment:
        (tmp_path / f"{runner.BLIND}_commitment.json").write_text("{}", encoding="utf-8")
    args = ["emit-mux", "--live", "--output-dir", str(tmp_path)]
    for flag, directory in (("--custody-dir", "custody"), ("--private-run-dir", "private-runs")):
        if flag != missing_flag:
            args.extend([flag, str(tmp_path / directory)])

    with pytest.raises(SystemExit) as exc:
        runner.main(args)

    assert exc.value.code == 2
    assert message in capsys.readouterr().err
    assert not (tmp_path / "mux_trackb_wave1.json").exists()


def test_read_bstop_champion_accepts_live_240s_timeout_and_rejects_mismatch(tmp_path: Path) -> None:
    import sqlite3
    from dataclasses import replace
    from tools import run_m6_wave2_c2_b1 as b1

    live_dir = tmp_path / "live"
    seed = 20261124
    run_id = b1._run_id(RISK_ARM, seed)
    run_dir = live_dir / run_id
    run_dir.mkdir(parents=True)
    config = replace(
        b1._arm_config(live_dir, RISK_ARM, seed, mode="live", endpoint="https://llmapi.paratera.com/v1/chat/completions", api_key_env="PARATERA_API_KEY"),
        request_timeout_s=240.0,
    )
    (run_dir / "agent_config.json").write_text(json.dumps(config.to_dict()), encoding="utf-8")
    solver = b1._build_initial_baseline_solver(config)
    manifest = solver.to_dict()
    (run_dir / "best_solver.json").write_text(json.dumps(manifest), encoding="utf-8")
    (run_dir / "research_summary.json").write_text(
        json.dumps({
            "run_id": run_id,
            "final_phase": "early_stopped_global",
            "realized_request_spend": 3,
            "best_solver_manifest_ref": "best_solver.json",
        }),
        encoding="utf-8",
    )
    con = sqlite3.connect(str(run_dir / "agent_budget.sqlite3"))
    con.execute("CREATE TABLE budget_requests (run_id TEXT, idx INTEGER, state TEXT)")
    con.execute(
        "CREATE TABLE candidate_provenance (run_id TEXT, global_ordinal INTEGER, eligible INTEGER, "
        "dev_all_feasible INTEGER, dev_completion_rate REAL, dev_penalized_mean REAL, solver_manifest_json TEXT)"
    )
    for idx in (1, 2, 3):
        con.execute("INSERT INTO budget_requests VALUES (?, ?, 'complete')", (run_id, idx))
    con.execute(
        "INSERT INTO candidate_provenance VALUES (?, 1, 1, 1, 1.0, 10.0, ?)",
        (run_id, json.dumps(manifest)),
    )
    con.commit()
    con.close()

    loaded, evidence = runner._read_bstop_champion(live_dir, RISK_ARM, seed)
    assert loaded.to_dict() == manifest
    assert evidence["requests_used"] == 3
    with pytest.raises(ValueError, match="invalid_wave2_live_config"):
        runner._read_bstop_champion(live_dir, RISK_ARM, seed, expected_timeout_s=90.0)


def test_verify_thesis_trackb_parity_passes() -> None:
    from tools import verify_thesis_trackb_parity as parity

    assert parity.main() == 0


