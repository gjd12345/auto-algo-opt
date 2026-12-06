"""Pin the replay horizon and the interpretation of a safe deadline return."""

from cross_problem import _row
from early_stop_replay import replay
from research_agent.contracts import AgentConfig


def test_same_trajectory_reports_the_peak_beyond_fixed_patience(tmp_path):
    config = AgentConfig(run_id="replay", output_dir=str(tmp_path), total_request_cap=36)
    candidates = [
        {"global_ordinal": t, "purpose": "eoh_candidate",
         "generation_status": "valid_candidate" if t else "baseline_seed", "eligible": True,
         "dev_all_feasible": True, "dev_completion_rate": 1.0,
         "dev_penalized_mean": 90.0 if t == 35 else 100.0}
        for t in range(37)
    ]
    report = replay(config, candidates)
    fixed = report["policies"]["naive_patience"]
    assert fixed["stop_ordinal"] == 24
    assert fixed["killed_peak_ordinals"] == [35]
    assert fixed["missed_regret"] == 10.0
    assert report["full_requests"] == 36


def test_safe_return_distinguishes_natural_solver_completion_from_wall_deadline():
    instance = {"instance_id": "synthetic", "reference_objective": 9}
    early_return = {"valid": True, "completed": False, "budget_exhausted": True, "tour_length": 10, "solve_ms": 499}
    row = _row(instance, early_return, family="tsp")
    assert row["strict_return"] and not row["natural_completion"]
    assert row["penalized_objective"] == 10
    late = _row(instance, {**early_return, "solve_ms": 501}, family="tsp")
    assert late["feasible_incumbent_objective"] == 10
    assert late["penalized_objective"] == 18
