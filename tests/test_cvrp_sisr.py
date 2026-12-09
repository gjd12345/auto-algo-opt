"""Phase 2.1 CVRP SISR solver and quality-protocol invariants."""

import numpy as np
import pytest

from agent_skill_loop.cvrp_workbench.protocol import prepare_instance_arrays, verify_cvrp_solution
from agent_skill_loop.interface_design._sisr_kernels import build_neighbors, local_search
from agent_skill_loop.interface_design.cvrp_sisr import (
    _stable_scores,
    compute_theorem_a_diagnostics,
    score_recreate_action,
    score_ruin_nodes,
    solve_sisr,
)
from agent_skill_loop.interface_design.templates import get_template_spec
from tools import eval_quality_benchmark as quality


@pytest.fixture
def instance():
    return {
        "depot": [0, 0],
        "customer_coordinates": [
            [1, 4], [2, 6], [4, 6], [5, 3], [6, 1], [7, -2], [6, -3], [3, -4],
            [2, -5], [-2, -6], [-3, -2], [-3, 1], [-6, 2], [-5, 5], [-3, 6], [-1, 4],
        ],
        "demands": [3, 4, 5, 2, 6, 4, 7, 1, 3, 5, 2, 5, 4, 2, 1, 3],
        "capacity": 17,
        "k_vehicles": 4,
    }


@pytest.fixture(scope="module")
def abp():
    suite = quality.load_quality_suite(quality.ABP_SUITE)
    return {instance["instance_id"]: instance for instance in suite["instances"]}


def test_full_coverage_and_capacity(instance):
    routes = solve_sisr(*prepare_instance_arrays(instance), max_iterations=24)
    checked = verify_cvrp_solution(instance, routes)
    assert checked["valid"], checked
    assert sorted(node for route in routes for node in route[1:-1]) == list(range(1, 17))
    assert all(load <= instance["capacity"] for load in checked["route_loads"])


@pytest.mark.parametrize("instance_id", ["A-n32-k5", "B-n31-k5", "P-n55-k15"])
def test_exact_fleet_on_official_abp_instances(abp, instance_id):
    instance = abp[instance_id]
    convention = "euc_2d_nint"
    routes = solve_sisr(
        *prepare_instance_arrays(instance, convention), max_iterations=16,
        fleet_mode="exact_k", target_k=instance["k_vehicles"],
    )
    checked = verify_cvrp_solution(instance, routes, distance_convention=convention)
    assert checked["valid"], checked
    assert checked["route_count"] == instance["k_vehicles"]


def test_rounded_cost_agrees_with_independent_verifier(abp):
    instance = abp["A-n32-k5"]
    convention = "euc_2d_nint"
    matrix, demands, capacity = prepare_instance_arrays(instance, convention)
    spec = get_template_spec("cvrp_sisr_dual", "v1")
    routes, meta = spec.runner(
        matrix, demands, capacity,
        {"score_ruin_nodes": score_ruin_nodes, "score_recreate_action": score_recreate_action},
        template_options={"max_iterations": 8, "fleet_mode": "exact_k", "target_k": instance["k_vehicles"]},
    )
    checked = verify_cvrp_solution(instance, routes, distance_convention=convention)
    assert checked["valid"], checked
    assert meta["tour_length"] == checked["tour_length"]
    assert meta["iterations_completed"] == 8
    diagnostics = compute_theorem_a_diagnostics(matrix, demands, capacity, routes)
    assert 0 <= diagnostics["R_hrk"] <= diagnostics["R_layer"]
    expected = checked["tour_length"] - diagnostics["R_layer"]
    assert diagnostics["total_detour_excess"] + diagnostics["total_shell_excess"] == pytest.approx(expected)


def test_identical_seed_produces_identical_routes_and_trace(instance):
    matrix, demands, capacity = prepare_instance_arrays(instance)
    runner = get_template_spec("cvrp_sisr_dual", "v1").runner
    hooks = {"score_ruin_nodes": score_ruin_nodes, "score_recreate_action": score_recreate_action}
    options = {"max_iterations": 22, "seed": 7000}
    first = runner(matrix, demands, capacity, hooks, template_options=options, capture_merge_sequence=True)
    second = runner(matrix, demands, capacity, hooks, template_options=options, capture_merge_sequence=True)
    assert first == second


def test_numba_python_exact_parity(instance):
    pytest.importorskip("numba")
    matrix, demands, capacity = prepare_instance_arrays(instance)
    neighbors = build_neighbors(matrix)
    routes = [[1, 5, 10], [2, 7, 9], [3, 8, 11, 13], [4, 6, 12, 14, 15, 16]]
    assert local_search(routes, matrix, demands, capacity, neighbors, use_numba=True) == local_search(
        routes, matrix, demands, capacity, neighbors, use_numba=False,
    )
    budget = {"max_iterations": 20, "seed": 9000}
    assert solve_sisr(matrix, demands, capacity, use_numba=True, **budget) == solve_sisr(
        matrix, demands, capacity, use_numba=False, **budget,
    )


def test_all_hook_columns_have_immutable_storage(instance):
    calls = {"ruin": 0, "recreate": 0}

    def checked(name, hook, *columns):
        calls[name] += 1
        assert len(columns) == 8
        for col in columns:
            assert col.ndim == 1 and col.dtype == np.float64
            assert not col.flags.writeable
            with pytest.raises(ValueError):
                col.setflags(write=True)
            with pytest.raises(ValueError):
                col[0] = 99.0
        return hook(*columns)

    hooks = {
        "score_ruin_nodes": lambda *cols: checked("ruin", score_ruin_nodes, *cols),
        "score_recreate_action": lambda *cols: checked("recreate", score_recreate_action, *cols),
    }
    solve_sisr(*prepare_instance_arrays(instance), max_iterations=2, program=hooks)
    assert calls == {"ruin": 2, "recreate": 6}


def test_hook_priority_preserves_a_meaningful_difference_under_large_offset():
    priorities = _stable_scores(np.array([1e12, 1e12 + 0.25]))
    assert priorities[1] > priorities[0]


def test_similarity_and_demand_scaling_preserve_routes(instance):
    scaled = {
        **instance,
        "depot": [value * 10 for value in instance["depot"]],
        "customer_coordinates": [[x * 10, y * 10] for x, y in instance["customer_coordinates"]],
        "demands": [value * 5 for value in instance["demands"]],
        "capacity": instance["capacity"] * 5,
    }
    options = {"max_iterations": 45, "fleet_mode": "exact_k", "target_k": instance["k_vehicles"]}
    routes = solve_sisr(*prepare_instance_arrays(instance), **options)
    scaled_routes = solve_sisr(*prepare_instance_arrays(scaled), **options)
    assert scaled_routes == routes
    base = verify_cvrp_solution(instance, routes)
    transformed = verify_cvrp_solution(scaled, scaled_routes)
    assert base["valid"] and transformed["valid"]
    assert transformed["tour_length"] == pytest.approx(10 * base["tour_length"], rel=1e-14)
    # In binary floating point, 0.07 * 5 is slightly above 0.35.
    matrix = np.array([[0.0, 1.0, 1.0], [1.0, 0.0, 2.0], [1.0, 2.0, 0.0]])
    demands = np.array([0.0, 0.07, 0.03])
    routes = [[0, 1, 0], [0, 2, 0]]
    original = compute_theorem_a_diagnostics(matrix, demands, 0.1, routes)
    scaled_diagnostics = compute_theorem_a_diagnostics(matrix * 10, demands * 5, 0.5, routes)
    assert original["R_layer"] == original["total_shell_excess"] == 2.0
    assert scaled_diagnostics["R_layer"] == scaled_diagnostics["total_shell_excess"] == 20.0


def test_blind_lock_happens_before_loading_data(monkeypatch):
    def blocked_load(*args, **kwargs):
        pytest.fail("A locked suite reached the benchmark loader")

    monkeypatch.setattr(quality, "load_dev_or_public_suite", blocked_load)
    for suite_id in ("arbitrary_BLIND_suite", "cvrp_final_accept_120"):
        with pytest.raises(PermissionError, match="^blind_suite_locked$"):
            quality.main(["--suites", suite_id])
