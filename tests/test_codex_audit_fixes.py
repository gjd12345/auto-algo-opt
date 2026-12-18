"""Regression tests verifying every P0/P1/P2 finding from Codex red-team audits."""
from __future__ import annotations

import json
from pathlib import Path

import numpy as np

from bilevel_v2 import tsp_kernels as tk
from bilevel_v2.obp_paired import V2_BASE, verify_obp_multi_prefix_causality
from bilevel_v2.tsp_solver import _normalize_scores, _pick_guided_cuts, solve_tsp_v2
from bilevel_v2.tsp_space import default_math_ils_config
from paired import linux as plinux
from paired.protocol import SEEDS


def test_p1_1_small_n_guided_cuts_no_index_error():
    rng = np.random.default_rng(42)
    for n, m in ((6, 3), (8, 4), (10, 3), (12, 4), (15, 4)):
        scores = np.arange(n, dtype=np.float64)
        for stag in (0, 10, 40):
            cuts = _pick_guided_cuts(scores, n, m, rng, stag)
            assert len(cuts) == m
            assert np.all(cuts >= 1) and np.all(cuts <= n - 1)
            assert len(set(cuts.tolist())) == m
            assert cuts.tolist() == sorted(cuts.tolist())


def test_p2_3_normalize_scores_overflow_safe_and_affine_invariant():
    s = np.array([1.0, 2.0, 4.0, 7.0], dtype=np.float64)
    z0 = _normalize_scores(s)
    # Extreme positive scaling near float64 max where low + high would overflow without split sum
    z_big = _normalize_scores(s * 1e307)
    assert np.isfinite(z_big).all()
    assert np.allclose(z0, z_big, atol=1e-9)
    # Positive affine shift invariance
    z_aff = _normalize_scores(3.5 * s + 100.0)
    assert np.allclose(z0, z_aff, atol=1e-12)


def test_p2_2_three_opt_mode2_n6_allows_w_off_n_minus_1():
    # Construct n=6 symmetric metric where mode 2 (a,d)+(c,e)+(b,f) with i=0, j=2, k=4 (w_off=5) strictly improves tour
    n = 6
    d = np.full((n, n), 100.0)
    np.fill_diagonal(d, 0.0)
    # Current tour [0,1,2,3,4,5]: edges (0,1),(1,2),(2,3),(3,4),(4,5),(5,0)
    # Keep (1,2), (3,4), (5,0) cheap (1.0); make removed (0,1),(2,3),(4,5) expensive (50.0)
    # Make mode 2 new edges (a=0,d=3), (c=2,e=4), (b=1,f=5) cheap (1.0)
    for u, v in ((1, 2), (3, 4), (5, 0), (0, 3), (2, 4), (1, 5)):
        d[u, v] = d[v, u] = 1.0
    for u, v in ((0, 1), (2, 3), (4, 5)):
        d[u, v] = d[v, u] = 50.0
    tour = np.arange(n, dtype=np.int64)
    pos = tk.build_pos(tour)
    neighbors = np.array([[3, 1, 2, 4, 5], [5, 0, 2, 3, 4], [4, 1, 3, 0, 5],
                          [0, 4, 2, 1, 5], [2, 3, 5, 0, 1], [1, 0, 4, 2, 3]], dtype=np.int64)
    active = np.ones(n, dtype=np.bool_)
    before = tk.tour_cost(d, tour)
    moved = tk._three_opt_at(tour, pos, d, neighbors, active, 0, 1e-9, 5)
    after = tk.tour_cost(d, tour)
    assert moved
    assert sorted(tour.tolist()) == list(range(n))
    assert after < before - 10.0


def test_p1_2_tsp_zero_budget_returns_valid_tour():
    rng = np.random.default_rng(7)
    xy = rng.integers(0, 1000, (40, 2)).astype(np.float64)
    d = np.hypot(xy[:, None, 0] - xy[None, :, 0], xy[:, None, 1] - xy[None, :, 1])
    sol, info = solve_tsp_v2(d, config=default_math_ils_config(), seed=141, time_budget_ms=0.0)
    assert sorted(sol) == list(range(40))
    assert info["iterations_completed"] == 0


def test_p0_1_obp_two_process_pipe_isolated_causality_self_contained_and_guarded(tmp_path):
    """Self-contained OS-process-isolated pipe causality test covering direct, open_aware, and guarded_open_aware."""
    from bilevel_v2.obp_paired import OBP_SLATE_BY_ID, THEOREM_C3_OA_PROGRAM
    import bilevel_v2.obp_paired as op_mod
    # Stage into a repo-independent temp dir so this test passes on any clean checkout!
    prev_base, prev_op_base = plinux.BASE, op_mod.V2_BASE
    try:
        plinux.BASE = tmp_path
        op_mod.V2_BASE = tmp_path
        plinux.stage()
        direct_bf = (
            "class OnlinePacker:\n"
            "    def __init__(self, cap): self.c = cap; self.r = []\n"
            "    def place(self, x):\n"
            "        bi, br = -1, self.c + 1\n"
            "        for i, rem in enumerate(self.r):\n"
            "            if rem >= x and rem < br: br, bi = rem, i\n"
            "        if bi < 0: self.r.append(self.c - x); return len(self.r) - 1\n"
            "        self.r[bi] -= x; return bi\n"
        )
        res_d = verify_obp_multi_prefix_causality("direct", source=direct_bf)
        assert res_d["ok"], res_d
        for cid in ("obp__open_aware__none", "obp__open_aware__relaxed"):
            res_b = verify_obp_multi_prefix_causality("bilevel", config=OBP_SLATE_BY_ID[cid], program=THEOREM_C3_OA_PROGRAM)
            assert res_b["ok"], (cid, res_b)
    finally:
        plinux.BASE = prev_base
        op_mod.V2_BASE = prev_op_base
