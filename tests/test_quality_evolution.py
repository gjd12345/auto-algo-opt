"""Unit tests for Phase 2.2 fair CVRP quality evolution and frozen evaluation."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from tools import eval_quality_benchmark as eqb
from tools import run_quality_evolution as rqe


def test_ast_validator_accepts_classic_and_rejects_unsafe_code():
    rqe.validate_program(rqe.CLASSIC_SISR_PROGRAM)

    unsafe_programs = [
        # I/O call
        rqe.CLASSIC_SISR_PROGRAM.replace("return removal_saving_norm", "x = open('a.txt')\n    return removal_saving_norm"),
        # Unsafe import
        "import os\n" + rqe.CLASSIC_SISR_PROGRAM,
        # Random usage
        rqe.CLASSIC_SISR_PROGRAM.replace("return removal_saving_norm", "return np.random.rand(len(radial_norm))"),
        # Attribute mutation / forbidden syntax
        rqe.CLASSIC_SISR_PROGRAM.replace("return removal_saving_norm", "radial_norm[0] = 1.0\n    return removal_saving_norm"),
        # Missing second hook
        "def score_ruin_nodes(radial_norm, removal_saving_norm, route_detour_norm, route_shell_excess, route_load_frac, route_size_frac, iter_frac, stag_ratio):\n    return removal_saving_norm\n",
    ]
    for bad in unsafe_programs:
        with pytest.raises(ValueError):
            rqe.validate_program(bad)


def test_split_iterations_sums_strictly_to_budget():
    for total in (1, 2, 3, 10, 100, 500, 1000):
        parts = eqb.split_iterations(total, 3)
        assert len(parts) == 3
        assert sum(parts) == total
        assert max(parts) - min(parts) <= 1


def test_windowed_monitor_triggers_restart_then_early_stop():
    monitor = rqe.WindowMonitor(window_size=2, previous_best=100.0, enabled=True)
    # Window 1 (calls 1..2): no improvement -> stagnant=1
    assert monitor.observe(1, 100.0, "accepted") == "continue"
    assert monitor.observe(2, 100.0, "duplicate") == "continue"
    # Window 2 (calls 3..4): no improvement -> stagnant=2 -> directed_restart
    assert monitor.observe(3, 100.0, "accepted") == "continue"
    assert monitor.observe(4, 100.0, "accepted") == "directed_restart"
    assert monitor.restarted is True
    # Window 3 (calls 5..6): still no improvement -> early_stop
    assert monitor.observe(5, 100.0, "accepted") == "continue"
    assert monitor.observe(6, 100.0, "accepted") == "early_stop"
    assert len(monitor.rows) == 3
    assert monitor.rows[1]["action"] == "directed_restart"
    assert monitor.rows[2]["action"] == "early_stop"


def test_mock_smoke_all_six_methods_and_selection_and_frozen_eval(tmp_path: Path):
    out_dir = tmp_path / "qev_smoke"
    rc = rqe.main(["--mode", "mock", "--smoke", "--select-after", "--output-dir", str(out_dir)])
    assert rc == 0

    for method in rqe.METHODS:
        evo_path = out_dir / "mock" / f"{method}_s20261124" / "evolution.json"
        assert evo_path.is_file()
        data = json.loads(evo_path.read_text(encoding="utf-8"))
        assert data["status"] == "complete"
        assert data["api_calls_used"] <= data["request_cap"]
        assert data["live_api_calls"] == 0
        if method == "eohs_sisr":
            assert data["frozen_solver"]["kind"] == "portfolio"
            assert len(data["frozen_solver"]["programs"]) == 3
        else:
            assert data["frozen_solver"]["kind"] == "single"
        if method == "ours_bilevel_racing":
            assert data["racing"] is not None
            assert data["racing"]["api_calls"] == 0
            assert all(row["format_fallbacks"] == 0 for row in data["racing"]["scorecard"].values())

    solvers_path = out_dir / "solvers.json"
    assert solvers_path.is_file()
    solvers = json.loads(solvers_path.read_text(encoding="utf-8"))
    assert len(solvers) == len(rqe.METHODS)

    subset_solvers = {
        "single_math": solvers["ours_math_sisr_s20261124"],
        "portfolio_eohs": solvers["eohs_sisr_s20261124"],
    }
    report = eqb.evaluate_quality_benchmark(
        suites=(eqb.DEV_SUITE,),
        iterations=(4,),
        seed=20261124,
        workers=1,
        use_numba=True,
        solvers=subset_solvers,
    )
    methods = report["suites"][eqb.DEV_SUITE]["methods"]
    assert "cw_ls" in methods
    assert "single_math" in methods
    assert "portfolio_eohs" in methods

    # Blind lock still holds when evaluating frozen solvers
    with pytest.raises(PermissionError):
        eqb.evaluate_quality_benchmark(
            suites=(eqb.FINAL_SUITE,),
            iterations=(4,),
            seed=20261124,
            workers=1,
            solvers=subset_solvers,
            allow_blind_final=False,
        )
