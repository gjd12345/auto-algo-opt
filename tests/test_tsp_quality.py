from __future__ import annotations

from itertools import permutations

import numpy as np
import pytest

from agent_skill_loop.cvrp_workbench.suites import load_m31_suite
from agent_skill_loop.cvrp_workbench.tsp_obp import compute_tsp_distance_matrix, verify_tsp_solution
from agent_skill_loop.interface_design._tsp_quality_kernels import (
    build_knn_table,
    compute_held_karp_1tree,
    double_bridge_kick,
    knn_local_search,
)
from agent_skill_loop.interface_design.runtime import evaluate_hook_on_instance_inprocess
from agent_skill_loop.interface_design.templates import get_template_spec
from agent_skill_loop.interface_design.tsp_quality import (
    compute_theorem_b_diagnostics,
    run_tsp_gls_ils_dual_v1,
)
from tools.eval_tsp_quality import load_tsp_quality_suite


def _edge_pairs(tour):
    return np.column_stack((tour, np.roll(tour, -1)))


def _cost(dmat, tour):
    return sum(float(dmat[u, v]) for u, v in _edge_pairs(tour))


def _theorem_b_score(edge_len, delta, rank_u, rank_v, penalty, iteration, stagnation):
    return (edge_len + 1.5 * delta) * (1.0 - penalty)


def test_held_karp_bound_and_summed_excess_on_random_and_dev_tours():
    rng = np.random.default_rng(428)
    suite = load_m31_suite("tsp_m31_dev_36")
    matrices = [compute_tsp_distance_matrix(rng.random((n, 2))) for n in (3, 8, 24)]
    matrices.extend(
        compute_tsp_distance_matrix(
            suite["instances"][i]["coordinates"], distance_convention=suite["distance_convention"],
        )
        for i in (0, 17, 34)
    )
    for dmat in matrices:
        dual = compute_held_karp_1tree(dmat)
        knn, _ = build_knn_table(dmat)
        arbitrary_tour = rng.permutation(len(dmat))
        polished_tour = knn_local_search(arbitrary_tour, dmat, knn)
        for tour in (arbitrary_tour, polished_tour):
            excess = dual.edge_excesses(dmat, _edge_pairs(tour))
            cost = _cost(dmat, tour)
            assert np.all(excess >= 0.0)
            assert cost - dual.lower_bound >= excess.sum() - 1e-12 * cost


def test_exact_theorem_b_certificate_on_six_city_two_opt_trap():
    dmat = compute_tsp_distance_matrix([(3, 0), (3, 9), (8, 5), (4, 10), (3, 10), (0, 8)])
    trap = np.array([0, 2, 1, 3, 4, 5])
    trap_cost = _cost(dmat, trap)
    optimum = min(_cost(dmat, (0, *tail)) for tail in permutations(range(1, len(dmat))))
    assert optimum == pytest.approx(27.180473454784234)
    assert trap_cost > optimum
    for left in range(len(trap) - 2):
        for right in range(left + 2, len(trap)):
            candidate = trap.copy()
            candidate[left + 1:right + 1] = candidate[left + 1:right + 1][::-1]
            assert _cost(dmat, candidate) >= trap_cost - 1e-12

    dual = compute_held_karp_1tree(dmat, use_numba=False)
    excess = dual.edge_excesses(dmat, _edge_pairs(trap), use_numba=False)
    assert dual.lower_bound == pytest.approx(optimum, abs=1e-12, rel=0.0)
    np.testing.assert_allclose(excess, [0, 0, 0.41421356237309515, 0, 0.4432736152956096, 0], atol=1e-12)
    assert excess.sum() == pytest.approx(trap_cost - dual.lower_bound, abs=1e-12, rel=0.0)

    diagnostics = compute_theorem_b_diagnostics(dmat, trap, use_numba=False)
    assert diagnostics["L_1T"] == dual.lower_bound
    assert diagnostics["sum_delta_e_norm"] == pytest.approx(excess.sum() / (dual.lower_bound / len(trap)))
    assert diagnostics["fraction_nonzero_delta_edges"] == pytest.approx(2 / len(trap))
    knn, _ = build_knn_table(dmat, k=5, use_numba=False)
    polished = knn_local_search(trap, dmat, knn, use_numba=False)
    assert _cost(dmat, polished) == pytest.approx(optimum)


def test_registered_template_matches_independent_nint_verifier():
    spec = get_template_spec("tsp_gls_ils_dual", "v1")
    assert spec.runner is run_tsp_gls_ils_dual_v1
    assert spec.hook_name == "score_penalize_edges"
    coordinates = [(0, 0), (1.5, 0), (0, 1.5), (2.7, 2.9), (4, 1), (1, 4)]
    instance = {"instance_id": "rounded-six", "protocol_id": "tsp/v1", "coordinates": coordinates}
    result = evaluate_hook_on_instance_inprocess(
        template_id=spec.template_id,
        template_version=spec.template_version,
        instance=instance,
        hook_fn=_theorem_b_score,
        distance_convention="euc_2d_nint",
        template_options={"max_iterations": 4, "use_numba": False},
        time_budget_ms=None,
    )
    assert result["valid"], result["error_detail"]
    assert sorted(result["tour"]) == list(range(len(coordinates)))
    verified = verify_tsp_solution(instance, result["tour"], distance_convention="euc_2d_nint")
    assert verified["valid"]
    assert result["tour_length"] == verified["tour_length"]
    assert result["tour_length"] == int(result["tour_length"])


def test_numba_python_parity_and_bit_exact_repeatability():
    pytest.importorskip("numba")
    dmat = compute_tsp_distance_matrix(np.random.default_rng(65).random((24, 2)))
    knn, ranks = build_knn_table(dmat, k=6)
    python_knn, python_ranks = build_knn_table(dmat, k=6, use_numba=False)
    np.testing.assert_array_equal(knn, python_knn)
    np.testing.assert_array_equal(ranks, python_ranks)
    for u, row in enumerate(knn):
        for v in row[row >= 0]:
            assert u in knn[v]
        directed = sorted(range(len(dmat)), key=lambda v: (dmat[u, v], v))
        directed.remove(u)
        assert ranks[u, directed[:6]].tolist() == list(range(1, 7))
        assert np.all(ranks[u, directed[6:]] == 7)

    dual = compute_held_karp_1tree(dmat)
    python_dual = compute_held_karp_1tree(dmat, use_numba=False)
    assert dual.lower_bound == python_dual.lower_bound
    np.testing.assert_array_equal(dual.pi, python_dual.pi)
    np.testing.assert_array_equal(dual.mst_edges, python_dual.mst_edges)

    starting_tour, cuts = np.arange(len(dmat)), np.array([0, 4, 8, 12])
    kicked = double_bridge_kick(starting_tour, cuts)
    np.testing.assert_array_equal(kicked, double_bridge_kick(starting_tour, cuts, use_numba=False))
    assert sorted(kicked) == starting_tour.tolist()
    assert not np.array_equal(kicked, starting_tour)

    options = {"max_iterations": 20, "k_nn": 6, "seed": 746}
    first, first_meta = run_tsp_gls_ils_dual_v1(dmat, _theorem_b_score, template_options=options)
    repeated, repeated_meta = run_tsp_gls_ils_dual_v1(dmat, _theorem_b_score, template_options=options)
    fallback, fallback_meta = run_tsp_gls_ils_dual_v1(
        dmat, _theorem_b_score, template_options={**options, "use_numba": False},
    )
    assert first == repeated == fallback
    for key in ("best_cost", "diagnostics", "hook_call_count"):
        assert first_meta[key] == repeated_meta[key] == fallback_meta[key]
    assert first_meta["hook_call_count"] == options["max_iterations"]


def test_hook_receives_immutable_float64_edge_vectors():
    n = 11
    dmat = compute_tsp_distance_matrix(np.random.default_rng(168).random((n, 2)))
    observed = []

    def check_inputs(*features):
        assert len(features) == 7
        for vector in features:
            assert isinstance(vector, np.ndarray)
            assert vector.dtype == np.float64 and vector.shape == (n,)
            assert np.all(np.isfinite(vector))
            with pytest.raises(ValueError, match="read-only"):
                vector[0] = 1.0
            with pytest.raises(ValueError, match="WRITEABLE"):
                vector.setflags(write=True)
        for normalized in features[2:]:
            assert np.all((0 <= normalized) & (normalized <= 1))
        observed.append(features)
        return _theorem_b_score(*features)

    run_tsp_gls_ils_dual_v1(dmat, check_inputs, template_options={"max_iterations": 3, "use_numba": False})
    assert len(observed) == 3


def test_float_distance_similarity_scaling_preserves_tour_and_scales_cost():
    coords = np.random.default_rng(567).uniform(size=(38, 2))
    options = {"max_iterations": 24, "k_nn": 12, "seed": 35}
    original, original_meta = run_tsp_gls_ils_dual_v1(
        compute_tsp_distance_matrix(coords), _theorem_b_score, template_options=options,
    )
    scaled, scaled_meta = run_tsp_gls_ils_dual_v1(
        compute_tsp_distance_matrix(10 * coords), _theorem_b_score, template_options=options,
    )
    assert scaled == original
    assert scaled_meta["best_cost"] == pytest.approx(10 * original_meta["best_cost"], rel=1e-14)


def test_similarity_scaling_preserves_penalty_order_on_tied_grid_edges():
    coords = np.array([[0, 0], [1.17, 2.34], [1.17, 3.51], [3.51, 3.51],
                       [1.17, 1.17], [0, 2.34], [2.34, 1.17], [2.34, 0]])
    options = {"max_iterations": 16, "k_nn": 5, "seed": 0, "use_numba": False}
    original, meta = run_tsp_gls_ils_dual_v1(
        compute_tsp_distance_matrix(coords), _theorem_b_score,
        template_options=options, capture_merge_sequence=True,
    )
    scaled, scaled_meta = run_tsp_gls_ils_dual_v1(
        compute_tsp_distance_matrix(10 * coords), _theorem_b_score,
        template_options=options, capture_merge_sequence=True,
    )
    assert scaled == original
    assert scaled_meta["construction_actions"] == meta["construction_actions"]


def test_independent_suite_requires_final_test_opt_in():
    with pytest.raises(PermissionError, match="--allow-final-test"):
        load_tsp_quality_suite("tsp_quality_independent_72")
