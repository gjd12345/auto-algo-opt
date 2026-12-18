"""Unit and WSL sandbox tests for bilevel_v2 TSP and CVRP engines."""
from __future__ import annotations

import numpy as np
import pytest

from agent_skill_loop.interface_design.tsp_v2 import THEOREM_B2_ANALYTICAL_PROGRAM
from bilevel_v2 import tsp_kernels as tk
from bilevel_v2.cvrp_fast import solve_cvrp_v2
from bilevel_v2.tsp_solver import solve_tsp_v2
from bilevel_v2.tsp_space import TspV2Config, default_math_ils_config, enumerate_tsp_v2_configs
from finalbench.data import check
from finalbench.pilot import matrix


def _sample_tsp(n: int = 80, seed: int = 123):
    rng = np.random.default_rng(seed)
    xy = rng.integers(0, 10001, (n, 2)).tolist()
    return xy, matrix(xy)


def _sample_cvrp(n: int = 60, seed: int = 456):
    rng = np.random.default_rng(seed)
    xy = rng.integers(0, 10001, (n + 1, 2)).tolist()
    w = [0] + rng.integers(1, 15, n).tolist()
    q = 80
    return (xy, w, q), matrix(xy)


def test_tsp_v2_space_enumeration():
    cfgs = enumerate_tsp_v2_configs()
    # 2 init * 2 graph * 3 ls * (1 gls + 2 ils) = 36
    assert len(cfgs) == 36
    with pytest.raises(ValueError):
        TspV2Config({
            "init": "single_start",
            "candidate_graph": "alpha_1tree",
            "local_search": "two_or_opt",
            "paradigm": "gls",
            "perturbation": "guided_kick",
        })


def test_tsp_kernels_validity_and_monotonicity():
    xy, d = _sample_tsp(90, 7)
    nb = tk.build_geometric_knn_fast(d, 16)
    t0 = tk.greedy_edge_tour(d, nb, d, False)
    assert sorted(t0.tolist()) == list(range(90))
    c0 = tk.tour_cost(d, t0)

    t1 = t0.copy()
    active = np.ones(90, dtype=np.bool_)
    mv = tk.local_search_dlb(d, t1, nb, active, 1e-9, True, True, 40, 12)
    assert sorted(t1.tolist()) == list(range(90))
    c1 = tk.tour_cost(d, t1)
    assert c1 <= c0 + 1e-9
    assert mv >= 0

    k_db, touched_db = tk.kick_double_bridge(t1, 10, 30, 55, 78)
    assert sorted(k_db.tolist()) == list(range(90))
    assert len(touched_db) == 8
    assert tk.tour_edge_distance(t1, k_db) > 0.0

    k_sw, touched_sw = tk.kick_segment_swap(t1, 12, 40, 70)
    assert sorted(k_sw.tolist()) == list(range(90))
    assert len(touched_sw) == 6
    assert tk.tour_edge_distance(t1, k_sw) > 0.0


def test_solve_tsp_v2_modes_and_determinism():
    xy, d = _sample_tsp(100, 99)
    cfg_ils = default_math_ils_config()
    sol1, info1 = solve_tsp_v2(d, config=cfg_ils, program=THEOREM_B2_ANALYTICAL_PROGRAM, seed=141, max_iterations=40)
    sol2, info2 = solve_tsp_v2(d, config=cfg_ils, program=THEOREM_B2_ANALYTICAL_PROGRAM, seed=141, max_iterations=40)
    assert sol1 == sol2
    assert check((xy, None, None), sol1) == pytest.approx(info1["best_cost"], rel=0, abs=1e-6)
    assert info1["hook_call_count"] == 40
    assert info1["kicks"] >= 40

    cfg_gls = TspV2Config({
        "init": "single_start",
        "candidate_graph": "alpha_1tree",
        "local_search": "two_or_opt",
        "paradigm": "gls",
        "perturbation": "standard_kick",
    })
    sol_g, info_g = solve_tsp_v2(d, config=cfg_gls, program=THEOREM_B2_ANALYTICAL_PROGRAM, seed=141, max_iterations=10)
    assert check((xy, None, None), sol_g) == pytest.approx(info_g["best_cost"], rel=0, abs=1e-6)


def test_solve_cvrp_v2_feasibility_and_speed():
    from bilevel_v2.cvrp_fast import warm_cvrp_v2
    spec = {"mode": "adaptive", "pulse": False, "use_finish": True}
    warm_cvrp_v2(spec, seed=141, warm_finish=False)
    (xy, w, q), d = _sample_cvrp(80, 321)
    sol, info = solve_cvrp_v2(d, np.asarray(w, dtype=np.float64), float(q),
                              spec=spec, seed=141, time_budget_ms=1000.0, max_iterations=50)
    val = check((xy, w, q), sol)
    assert val > 0
    assert info["iterations_completed"] > 0


def test_wsl_linux_sandbox_bilevel_v2():
    from paired import linux as plinux
    plinux.stage()
    xy_t, _ = _sample_tsp(100, 11)
    tsp_case = (xy_t, None, None, 1.5)
    entry_t = {
        "engine": "bilevel_v2",
        "config": default_math_ils_config().to_dict(),
        "program": THEOREM_B2_ANALYTICAL_PROGRAM,
    }
    res_t = plinux.evaluate("tsp", entry_t, [tsp_case], seed=141)[0]
    assert "error" not in res_t, res_t
    assert res_t["elapsed"] <= 1.5
    assert check((xy_t, None, None), res_t["solution"]) > 0
    assert res_t["rounds"] > 10

    (xy_c, w_c, q_c), _ = _sample_cvrp(80, 22)
    cvrp_case = (xy_c, w_c, q_c, 1.5)
    entry_c = {
        "engine": "bilevel_v2",
        "spec": {"mode": "adaptive", "pulse": False, "use_finish": True},
    }
    res_c = plinux.evaluate("cvrp", entry_c, [cvrp_case], seed=141)[0]
    assert "error" not in res_c, res_c
    assert res_c["elapsed"] <= 1.5
    assert check((xy_c, w_c, q_c), res_c["solution"]) > 0
    assert res_c["rounds"] > 5
