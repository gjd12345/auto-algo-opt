import numpy as np
import pytest

from agent_skill_loop.cvrp_workbench.protocol import prepare_instance_arrays
from agent_skill_loop.interface_design import _sisr_v2_kernels as kernels
from agent_skill_loop.interface_design.cvrp_sisr_v2 import (
    CLASSIC_SISR_V2_PROGRAM,
    DEV_SUITE,
    HARD_LARGE_SUITE,
    SELECT_SUITE,
    THEOREM_A2_ANALYTICAL_PROGRAM,
    _cost,
    _overload,
    _repair,
    load_generated_suite,
    run_sisr_v2,
)
from tools.eval_cvrp_v2 import FINAL_SUITE, _verify, evaluate_cvrp_v2, load_cvrp_v2_suite


@pytest.fixture
def exact_instance():
    return {
        "instance_id": "exact-fleet",
        "depot": [0, 0],
        "customer_coordinates": [[1, 0], [2, 1], [-1, 1], [-2, 2], [1, -2], [-1, -1]],
        "demands": [6, 5, 4, 4, 3, 2],
        "capacity": 9,
        "k_vehicles": 3,
    }


@pytest.mark.parametrize("program", [CLASSIC_SISR_V2_PROGRAM, THEOREM_A2_ANALYTICAL_PROGRAM])
def test_exact_k_capacity_and_determinism(exact_instance, program):
    arrays = prepare_instance_arrays(exact_instance)
    options = dict(program=program, max_iterations=24, fleet_mode="exact_k", target_k=3, seed=42)
    routes, stats = run_sisr_v2(*arrays, **options)
    assert (routes, stats) == run_sisr_v2(*arrays, **options)
    verified = _verify(exact_instance, routes, "euc_2d_float", 3, "v2")
    assert verified["tour_length"] == pytest.approx(stats["tour_length"])
    assert stats["iterations_completed"] == 24
    capped, capped_stats = run_sisr_v2(*arrays, **options, time_budget_ms=0)
    _verify(exact_instance, capped, "euc_2d_float", 3, "v2-capped")
    assert capped_stats["iterations_completed"] == 0
    assert capped_stats["budget_exhausted"]


def test_four_customer_penalized_barrier_and_exact_capacity_repair():
    # Keep the theorem geometry and lower q4 from 8 to 5, making the
    # intermediate load 15/13. The original 18/13 exceeds the production cap.
    coords = np.array([[0, 0], [2, 5], [-3, -5], [0, -2], [-1, 3]])
    raw = np.linalg.norm(coords[:, None] - coords[None, :], axis=2)
    radius = raw[0].max()
    d, capacity = raw / radius, 13.0
    demands = np.array([0., 10., 1., 2., 5.])
    weights = demands / capacity
    r0 = [[1, 3, 2], [4]]
    r1 = [[1, 4], [3, 2]]
    r2 = [[1], [3, 2, 4]]
    penalty = 2.25 * capacity / radius

    assert _overload(r0, weights) == _overload(r2, weights) == 0.0
    assert _overload(r1, weights) == pytest.approx(2 / 13)
    assert np.isinf(kernels._load_cost(15 / 13, 3 / 13, 1.0, penalty, 0.0))
    assert np.isinf(kernels._load_cost(18 / 13, 3 / 13, kernels.MAX_LOAD, penalty, 0.0))
    assert np.isfinite(kernels._load_cost(15 / 13, 3 / 13, kernels.MAX_LOAD, penalty, 0.0))
    penalized = [_cost(routes, d) + penalty * _overload(routes, weights) for routes in (r0, r1, r2)]
    assert penalized[0] > penalized[1] > penalized[2]

    neighbors, adjacent = kernels.build_neighbors(d)
    crossed, _ = kernels.local_search(r1, d, weights, neighbors, adjacent, exact=True,
                                     limit=kernels.MAX_LOAD, penalty=penalty)
    repaired = _repair(r1, d, weights, demands, capacity, 2, None)
    for routes in (crossed, repaired):
        assert _overload(routes, weights) == 0.0
        assert _cost(routes, d) == pytest.approx(_cost(r2, d))
        assert len(routes) == 2 and sorted(u for route in routes for u in route) == [1, 2, 3, 4]


def test_hooks_receive_immutable_dimensionless_float64_vectors(exact_instance):
    seen = [0, 0]

    def check(args, slot, expected):
        assert len(args) == expected
        for vector in args:
            assert vector.shape == args[0].shape and vector.ndim == 1
            assert vector.dtype == np.float64 and np.isfinite(vector).all()
            assert not vector.flags.writeable
        with pytest.raises(ValueError):
            args[0].setflags(write=True)
        with pytest.raises(ValueError):
            args[0][0] = 0.0
        seen[slot] += 1

    def ruin(*args):
        check(args, 0, 10)
        assert np.all((args[0] >= 0) & (args[0] <= 1))
        return args[1]

    def recreate(*args):
        check(args, 1, 9)
        assert np.all(args[6] <= 0.20 + 1e-12)
        np.testing.assert_allclose(args[6], np.maximum(args[5] - 1.0, 0))
        return -args[0]

    dmat, demands, capacity = prepare_instance_arrays(exact_instance)
    options = dict(program={"score_ruin_nodes": ruin, "score_recreate_action": recreate},
                   max_iterations=5, fleet_mode="exact_k", target_k=3)
    original, _ = run_sisr_v2(dmat, demands, capacity, **options)
    scaled, _ = run_sisr_v2(dmat * 10, demands * 3, capacity * 3, **options)
    assert original == scaled
    assert all(seen)


def test_granularity_switch():
    for n, expected in ((120, 119), (121, 32)):
        nodes = np.arange(n + 1, dtype=np.float64)
        neighbors, adjacent = kernels.build_neighbors(np.abs(nodes[:, None] - nodes))
        assert neighbors.shape == (n + 1, expected)
        assert not adjacent[0].any() and not adjacent.diagonal().any()
        np.testing.assert_array_equal(adjacent, adjacent.T)


def test_suite_locks_are_independent():
    with pytest.raises(PermissionError, match="hard_large_suite_locked"):
        load_generated_suite(HARD_LARGE_SUITE)
    with pytest.raises(PermissionError, match="hard_large_suite_locked"):
        load_cvrp_v2_suite(HARD_LARGE_SUITE, allow_blind_final=True)
    with pytest.raises(PermissionError, match="blind_suite_locked"):
        load_cvrp_v2_suite(FINAL_SUITE, allow_final_test=True)
    with pytest.raises(PermissionError, match="blind_suite_locked"):
        evaluate_cvrp_v2([DEV_SUITE, FINAL_SUITE], iterations=[0])


def test_generated_dev_and_selection_are_deterministic_and_disjoint():
    dev = load_generated_suite(DEV_SUITE)
    select = load_generated_suite(SELECT_SUITE)
    assert dev == load_generated_suite(DEV_SUITE)
    assert select == load_generated_suite(SELECT_SUITE)
    for suite, count, endpoint in ((dev, 30, 350), (select, 36, 400)):
        rows = suite["instances"]
        assert len(rows) == count
        assert min(row["size"] for row in rows) == 40
        assert max(row["size"] for row in rows) == endpoint
    dev_coordinates = {tuple(map(tuple, row["customer_coordinates"])) for row in dev["instances"]}
    assert all(tuple(map(tuple, row["customer_coordinates"])) not in dev_coordinates for row in select["instances"])
