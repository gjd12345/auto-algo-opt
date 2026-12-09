from itertools import combinations, permutations

import numpy as np
import pytest

from agent_skill_loop.cvrp_workbench.tsp_obp import compute_tsp_distance_matrix
from agent_skill_loop.interface_design import _tsp_v2_kernels as kernels
from agent_skill_loop.interface_design.templates import get_template_spec
from agent_skill_loop.interface_design.tsp_v2 import (
    ALPHA_FEATURES,
    NATIVE_FEATURES,
    TSP_NATIVE_RAW_TEMPLATE_KEY,
    TSP_V2_TEMPLATE_KEY,
    tsp_native_raw_gls,
    tsp_v2_alpha_gls,
)
from tools import eval_tsp_v2 as evaluator
from tools.eval_tsp_quality import FINAL_SUITE


def _edges(tour):
    return {tuple(sorted((a, b))) for a, b in zip(tour, np.roll(tour, -1))}


def _candidate_edges(neighbors):
    return {(u, int(v)) for u, row in enumerate(neighbors) for v in row if v > u}


def test_held_karp_running_best_bound_and_exact_forced_edges():
    n = 5
    dmat = compute_tsp_distance_matrix(np.random.default_rng(24).random((n, 2)))
    graph = kernels.compute_held_karp_alpha_graph(dmat)
    assert graph.ascent_steps == 60
    tour_costs = [kernels.tour_cost(dmat, np.array((0, *tail))) for tail in permutations(range(1, n))]
    assert graph.lower_bound <= min(tour_costs) + 1e-12
    zero = kernels.compute_held_karp_alpha_graph(dmat, pi=np.zeros(n))
    assert graph.lower_bound >= zero.lower_bound
    assert np.array_equal(graph.alpha, graph.alpha.T)

    nonroot_edges = tuple(combinations(range(1, n), 2))
    root_edges = tuple((0, v) for v in range(1, n))
    forced = np.full((n, n), np.inf)
    for mst in combinations(nonroot_edges, n - 2):
        groups = list(range(n))
        for u, v in mst:
            previous, replacement = groups[u], groups[v]
            groups = [replacement if group == previous else group for group in groups]
        if len(set(groups[1:])) != 1:
            continue
        for pair in combinations(root_edges, 2):
            edges = (*mst, *pair)
            bound = sum(dmat[u, v] + graph.pi[u] + graph.pi[v] for u, v in edges) - 2 * graph.pi.sum()
            for u, v in edges:
                forced[u, v] = forced[v, u] = min(forced[u, v], bound)
    np.fill_diagonal(forced, graph.lower_bound)
    np.testing.assert_allclose(graph.alpha, forced - graph.lower_bound, rtol=0, atol=1e-12)


def test_theorem_b2_six_city_alpha_capture_with_exact_potential():
    dmat = compute_tsp_distance_matrix([(-1, 0), (0, 1), (0, -1), (5, 1), (5, -1), (6, 0)])
    optimum = np.array([0, 1, 3, 5, 4, 2])
    graph = kernels.compute_held_karp_alpha_graph(dmat, k_alpha=2, k_geo=0, pi=np.array([0., 4., 4., 0., 0., 0.]))
    assert _candidate_edges(graph.neighbors) == _edges(optimum)
    assert {(1, 3), (2, 4)}.isdisjoint(_candidate_edges(kernels.geometric_candidates(dmat, 2)))
    assert graph.lower_bound == pytest.approx(10 + 4 * np.sqrt(2))
    assert graph.lower_bound == pytest.approx(kernels.tour_cost(dmat, optimum))
    hybrid = kernels.compute_held_karp_alpha_graph(dmat, k_alpha=2, k_geo=2, pi=graph.pi)
    assert _candidate_edges(hybrid.neighbors) == _edges(optimum) | _candidate_edges(kernels.geometric_candidates(dmat, 2))
    for u, row in enumerate(hybrid.neighbors):
        listed = row[row >= 0]
        assert len(listed) == len(set(listed))
        assert all(u in hybrid.neighbors[v] and u != v for v in listed)


def test_true_three_opt_strictly_improves_a_two_opt_local_minimum():
    # Deleting (0,1), (2,3), (4,5) permits three new unit-cost edges.
    n = 6
    dmat = np.full((n, n), 20.0)
    np.fill_diagonal(dmat, 0.)
    tour = np.arange(n)
    for a, b in _edges(tour):
        dmat[a, b] = dmat[b, a] = 4.
    for a, b in ((0, 2), (1, 4), (3, 5)):
        dmat[a, b] = dmat[b, a] = 1.
    graph = kernels.compute_held_karp_alpha_graph(dmat)
    present = kernels.candidate_mask(graph.neighbors)
    penalties = np.zeros((n, n), np.int32)
    two = kernels.local_search(tour, dmat, graph.neighbors, penalties, 0., 1e-12)
    improved = kernels.local_search(
        tour, dmat, graph.neighbors, penalties, 0., 1e-12, present, use_two_opt=False, use_three_opt=True,
    )
    assert _edges(two) == _edges(tour)
    assert sorted(improved) == list(tour)
    assert len(_edges(tour) - _edges(improved)) == 3
    assert kernels.tour_cost(dmat, improved) == 15.


@pytest.mark.parametrize(
    "runner,key,signature",
    [(tsp_v2_alpha_gls, TSP_V2_TEMPLATE_KEY, ALPHA_FEATURES),
     (tsp_native_raw_gls, TSP_NATIVE_RAW_TEMPLATE_KEY, NATIVE_FEATURES)],
)
def test_valid_tour_and_immutable_hook_contract(runner, key, signature):
    dmat = compute_tsp_distance_matrix(np.random.default_rng(12).random((12, 2)))
    check = get_template_spec(*key)
    assert check.runner is runner
    assert check.hook_signature == signature

    def inspect(*args):
        assert len(args) == len(signature)
        for vector in args:
            assert vector.shape == (len(dmat),) and vector.dtype == np.float64
            assert np.isfinite(vector).all() and not vector.flags.writeable
            with pytest.raises(ValueError):
                vector.setflags(write=True)
        return args[0]

    options = {"max_iterations": 8}
    tour, meta = runner(dmat, inspect, template_options=options)
    assert sorted(tour) == list(range(len(dmat)))
    assert meta["hook_call_count"] == 8
    assert meta["best_cost"] == kernels.tour_cost(dmat, np.asarray(tour))
    assert ("L_1T" in meta["diagnostics"]) == (key == TSP_V2_TEMPLATE_KEY)

    def mutate(*args):
        args[0][0] = 10.
        return args[0]

    with pytest.raises(ValueError, match="candidate_mutated_input"):
        runner(dmat, mutate, template_options={"max_iterations": 1})


def test_manifest_interface_rejects_cross_wired_hook():
    manifest = {"template_id": TSP_NATIVE_RAW_TEMPLATE_KEY[0], "hook_code": evaluator.BUILTINS[evaluator.CLASSIC]["hook_code"]}
    with pytest.raises(ValueError, match="signature"):
        evaluator._compile_solver("incorrect", manifest, {})


def test_final_and_blind_locks_precede_roster_access(tmp_path):
    nonexistent_roster = tmp_path / "missing.json"
    with pytest.raises(PermissionError, match="--allow-final-test"):
        evaluator.evaluate_tsp_v2([FINAL_SUITE], solvers_json=nonexistent_roster)
    with pytest.raises(PermissionError, match="sealed_blind_requires_custody_evaluator"):
        evaluator.evaluate_tsp_v2(["tsp_sealed_blind"], allow_final_test=True)
    with pytest.raises(FileNotFoundError):
        evaluator.evaluate_tsp_v2([FINAL_SUITE], allow_final_test=True, solvers_json=nonexistent_roster)
