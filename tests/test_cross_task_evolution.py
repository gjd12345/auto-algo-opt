"""End-to-end mock tests for shared-mechanism TSP & OBP quality evolution pipelines."""

from __future__ import annotations

import json
from pathlib import Path

from tools import eval_obp_quality as eoq
from tools import eval_tsp_quality as etq
from tools import run_obp_quality_evolution as robe
from tools import run_tsp_quality_evolution as rtqe


def test_tsp_evolution_mock_smoke_selection_and_frozen_eval(tmp_path: Path):
    out_dir = tmp_path / "tsp_evo_smoke"
    rc = rtqe.main(["--mode", "mock", "--smoke", "--select-after", "--output-dir", str(out_dir)])
    assert rc == 0

    for method in rtqe.METHODS:
        evo_path = out_dir / "mock" / f"{method}_s20261124" / "evolution.json"
        assert evo_path.is_file()
        data = json.loads(evo_path.read_text(encoding="utf-8"))
        assert data["status"] == "complete"
        assert data["api_calls_used"] <= data["request_cap"]
        assert data["live_api_calls"] == 0
        if method == "ours_bilevel_racing_tsp":
            assert data["racing"]["api_calls"] == 0
            assert data["racing"]["format_fallbacks"] == 0

    solvers_path = out_dir / "solvers.json"
    assert solvers_path.is_file()
    # Evaluate selected frozen single + portfolio TSP rules via eval_tsp_quality
    rc_eval = etq.main([
        "--suite", "tsp_m31_dev_36",
        "--solvers-json", str(solvers_path),
        "--solvers", "tsp_nn_2opt", "ours_math_tsp_s20261124", "eohs_tsp_s20261124",
        "--max-iterations", "6",
        "--workers", "1",
        "--out", str(tmp_path / "tsp_frozen_eval.json"),
    ])
    assert rc_eval == 0
    eval_data = json.loads((tmp_path / "tsp_frozen_eval.json").read_text(encoding="utf-8"))
    solvers = eval_data["suites"]["tsp_m31_dev_36"]["solvers"]
    assert "ours_math_tsp_s20261124" in solvers
    assert "eohs_tsp_s20261124" in solvers


def test_obp_evolution_mock_smoke_selection_and_frozen_eval(tmp_path: Path):
    out_dir = tmp_path / "obp_evo_smoke"
    rc = robe.main(["--mode", "mock", "--smoke", "--select-after", "--output-dir", str(out_dir)])
    assert rc == 0

    for method in robe.METHODS:
        evo_path = out_dir / "mock" / f"{method}_s20261124" / "evolution.json"
        assert evo_path.is_file()
        data = json.loads(evo_path.read_text(encoding="utf-8"))
        assert data["status"] == "complete"
        assert data["api_calls_used"] <= data["request_cap"]
        assert data["live_api_calls"] == 0
        if method == "ours_bilevel_racing_obp":
            assert data["racing"]["api_calls"] == 0
            assert data["racing"]["format_fallbacks"] == 0
            assert data["action_space"] in {"anyfit", "open_aware"}

    af_path = out_dir / "solvers_anyfit.json"
    oa_path = out_dir / "solvers_open_aware.json"
    assert af_path.is_file()
    assert oa_path.is_file()

    # Verify eval_obp_quality can directly load both generated rosters
    af_loaded = eoq._load_solvers(af_path, "anyfit")
    oa_loaded = eoq._load_solvers(oa_path, "open_aware")
    assert len(af_loaded) >= 4
    assert len(oa_loaded) >= 4
