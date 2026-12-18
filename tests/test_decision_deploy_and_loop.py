"""Regression tests for P0/P1 decision deployment, selection, balanced data, degeneracy, and loop guards."""
from __future__ import annotations

import json
from pathlib import Path
from unittest import mock

import pytest

from agent_skill_loop.bilevel_v3 import outer_orchestrator as base
from agent_skill_loop.bilevel_v3.budget_ledger import STAGE2, BilevelBudgetLedger
from agent_skill_loop.bilevel_v3.solver_spaces import champion_config, neutral_probe_program
from decision import behavior, data, design, linux as dlinux, loop as dloop, vehicle
from paired import linux as plinux


def _static_plan(task: str, use: str = "always", name: str = "1-elite"):
    cfg = champion_config(task)
    return {
        "name": name,
        "structure": 0,
        "solver_config": cfg.to_dict(),
        "program": neutral_probe_program(task, cfg),
        "use": use,
    }


def _vehicle_plan(name: str = "adaptive"):
    v = next(p for p in vehicle.plans() if p["name"] == name)
    return {"name": name, "vehicle": v}


def test_policy_kind_all_six_paths_and_rejections():
    assert plinux.policy_kind("cvrp", {}) == "classic"
    assert plinux.policy_kind("tsp", {"name": "classic"}) == "classic"
    assert plinux.policy_kind("cvrp", _static_plan("cvrp", "always")) == "static"
    assert plinux.policy_kind("cvrp", _static_plan("cvrp", "early")) == "control"
    assert plinux.policy_kind("tsp", _static_plan("tsp", "revisit")) == "control"
    assert plinux.policy_kind("cvrp", _vehicle_plan("adaptive")) == "vehicle"
    assert plinux.policy_kind("cvrp", _vehicle_plan("pathwise")) == "vehicle"
    assert plinux.policy_kind("tsp", {"engine": "bilevel_v2", "name": "ils_v2"}) == "engine"
    assert plinux.policy_kind("tsp", {"source": "def solve(d,w,q,seed,deadline): return [0]"}) == "source"

    # Invalid/ambiguous policies must raise explicit ValueError
    with pytest.raises(ValueError):
        plinux.policy_kind("tsp", _vehicle_plan("adaptive"))  # vehicle only valid for cvrp
    with pytest.raises(ValueError):
        plinux.policy_kind("cvrp", {**_vehicle_plan("adaptive"), "use": "always"})
    with pytest.raises(ValueError):
        plinux.policy_kind("tsp", {"engine": "unknown_engine"})
    with pytest.raises(ValueError):
        plinux.policy_kind("cvrp", {"solver_config": {}, "program": "def f(): pass", "use": "always"})


def test_select_winner_classic_fallback_and_nonstatic(tmp_path: Path):
    # 1. Classic wins / tie -> falls back to classic cleanly
    classic_row = {"plan": _static_plan("cvrp", "always", name="0-neutral"), "costs": [100, 200], "score": 1.0}
    worse_row = {"plan": _static_plan("cvrp", "always", name="1-worse"), "costs": [102, 204], "score": 1.02}
    tie_row = {"plan": _static_plan("cvrp", "always", name="1-tie"), "costs": [100, 200], "score": 1.0}
    winner, score = dlinux.select_winner("cvrp", [classic_row, worse_row, tie_row])
    assert winner == {"name": "classic"}
    assert score == 1.0

    # 2. Failed candidate (None in costs) rejected in favor of classic
    failed_row = {"plan": _static_plan("cvrp", "always", name="1-fail"), "costs": [None, 180], "score": 0.90}
    winner, score = dlinux.select_winner("cvrp", [classic_row, failed_row])
    assert winner == {"name": "classic"}

    # 3. Phased revisit/early wins cleanly
    revisit_row = {"plan": _static_plan("tsp", "revisit", name="0-crossing-revisit"), "costs": [98, 196], "score": 0.98}
    winner, score = dlinux.select_winner("tsp", [revisit_row])
    assert winner["use"] == "revisit"
    assert plinux.policy_kind("tsp", winner) == "control"

    # 4. Vehicle adaptive wins cleanly
    veh_row = {"plan": _vehicle_plan("adaptive"), "costs": [97, 194], "score": 0.97}
    winner, score = dlinux.select_winner("cvrp", [classic_row, veh_row])
    assert winner["name"] == "adaptive"
    assert plinux.policy_kind("cvrp", winner) == "vehicle"

    # 5. lock() works end-to-end with non-static CVRP vehicle winner & TSP classic fallback
    (tmp_path / "cvrp-select-00.json").write_text(json.dumps(classic_row), encoding="utf-8")
    (tmp_path / "cvrp-select-01.json").write_text(json.dumps(veh_row), encoding="utf-8")
    (tmp_path / "tsp-select-00.json").write_text(
        json.dumps({"plan": _static_plan("tsp", "always", name="0-neutral"), "costs": [100], "score": 1.0}),
        encoding="utf-8",
    )
    with mock.patch.object(plinux, "stage", return_value=None):
        h = dlinux.lock(out_dir=tmp_path, include_frozen=False)
    assert len(h) == 64
    spec = json.loads((tmp_path / "lock.json").read_text(encoding="utf-8"))
    assert spec["plans"]["cvrp"]["new"]["name"] == "adaptive"
    assert spec["plans"]["tsp"]["new"] == {"name": "classic"}


def test_build_select_slate_handles_fewer_than_18_and_all_vehicle_variants():
    rs = [
        {"plan": _static_plan("cvrp", "always", name="0-neutral"), "score": 1.0},
        {"plan": _static_plan("cvrp", "revisit", name="0-elite-revisit"), "score": 0.995},
        {"plan": _vehicle_plan("pulse_projection"), "score": 0.989},
        {"plan": _vehicle_plan("adaptive"), "score": 0.992},
    ]
    slate = design.build_select_slate("cvrp", rs, max_candidates=6)
    names = [p["name"] for p in slate]
    assert names[0] == "0-neutral"
    assert "pulse_projection" in names
    assert "adaptive" in names
    assert len(slate) == 4


def test_balanced_cases_orthogonality_and_size_coverage():
    cvrp_sel = data.balanced_cases("cvrp", "select", seed=12345)
    assert len(cvrp_sel) == 4 * 2 * 2 * 2  # 4 sizes x 2 spatial x 2 depots x 2 capacities = 32
    sizes = sorted({len(xy) - 1 for xy, _, _, _ in cvrp_sel})
    assert sizes == [150, 200, 500, 1000]
    depots = {tuple(xy[0]) for xy, _, _, _ in cvrp_sel}
    assert depots == {(5000, 5000), (500, 500)}
    caps = {q for _, _, q, _ in cvrp_sel}
    assert caps == {48, 160}

    tsp_sel = data.balanced_cases("tsp", "select", seed=12345)
    assert len(tsp_sel) == 4 * 2  # 8
    assert sorted({len(xy) for xy, _, _, _ in tsp_sel}) == [150, 200, 500, 1000]


def test_detect_common_factor_degeneracy_catches_tsp_positive_factor():
    degen_tsp = (
        "def score_penalize_edges(edge_len_norm, alpha_norm, alpha_rank_u, alpha_rank_v, "
        "dual_gap_norm, penalty_norm, iter_frac, stag_ratio):\n"
        "    factor = 1.0 + np.tanh(np.abs(dual_gap_norm))\n"
        "    return (edge_len_norm + 0.5 * alpha_norm) / (1.0 + penalty_norm) * factor\n"
    )
    report = behavior.detect_common_factor_degeneracy("tsp", degen_tsp)
    assert report["ok"] is True
    assert report["has_degeneracy"] is True
    assert "dual_gap_norm" in report["details"]["score_penalize_edges"]["dropped"]

    clean_tsp = (
        "def score_penalize_edges(edge_len_norm, alpha_norm, alpha_rank_u, alpha_rank_v, "
        "dual_gap_norm, penalty_norm, iter_frac, stag_ratio):\n"
        "    return (edge_len_norm + 0.8 * alpha_norm) / (1.0 + penalty_norm)\n"
    )
    report2 = behavior.detect_common_factor_degeneracy("tsp", clean_tsp)
    assert report2["ok"] is True
    assert report2["has_degeneracy"] is False


def test_decision_search_guards_zero_remaining_and_stagnation_clock(tmp_path: Path):
    cfg = champion_config("tsp")
    neutral = neutral_probe_program("tsp", cfg)
    ledger = BilevelBudgetLedger(
        tmp_path / "budget.sqlite3",
        run_id="mock_tsp_test",
        stage=STAGE2,
        task="tsp",
        total_cap=5,
        outer_cap=2,
    )

    class _FakeWorker:
        def evaluate(self, config, program, **opts):
            return {"score": 1.0, "completed": 4, "mean_seconds": 0.1}

    identity = {"task": "tsp", "seed": 7, "policy": "decision_clock_2", "run_id": "mock_tsp_test"}
    tiny_suite = {
        "split": "dev",
        "role": "diagnostic_interactive",
        "instances": [
            {"id": "tiny_tsp", "coordinates": [[0, 0], [10, 0], [10, 10], [0, 10], [5, 5]]},
        ],
    }
    search = dloop.DecisionSearch(
        "tsp",
        tiny_suite,
        tmp_path,
        ledger,
        base.KbAdapter(tmp_path),
        identity,
        1,
        lambda prompt, seed, usage, **kw: "",
        "mock-model",
        eval_worker=_FakeWorker(),
        signature_fn=lambda task, prog, c: f"sig:{hash(prog)}",
    )
    search.state = {
        "sh": {"winner": cfg.to_dict()},
        "active_config": cfg.to_dict(),
        "archive": [
            {
                "program": neutral,
                "solver_config": cfg.to_dict(),
                "dev_metrics": {"score": 1.0},
                "generation_meta": {"source": "successive_halving", "attempt": 1},
            }
        ],
        "history": [
            {"attempt": i, "status": "duplicate_source", "score": None}
            for i in range(2, 20)
        ],
        "inner_evaluations": 0,
        "activated_card_ids": [],
        "last_intervention_attempt": 0,
    }
    diag = search._diagnostics()
    assert diag["evaluated_stagnation"] == 0
    assert diag["stagnation_window_length"] == 18  # duplicates advance physical stagnation clock!

    # Exhaust budget down to 1 remaining -> _intervention must return False without spending last call
    for _ in range(4):
        slot = ledger.reserve(purpose="inner_evolve", problem="tsp", model="mock-model")
        ledger.mark_sent(slot)
        ledger.finish(slot, "response", response_text="ok", elapsed_seconds=0.01)
    assert ledger.snapshot()["total_remaining"] == 1
    assert search._intervention(diag) is False
