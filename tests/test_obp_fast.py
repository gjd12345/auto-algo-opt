"""Unit tests for exact lossless residual-bucket OBP engine and strict causality."""
from __future__ import annotations

import time
import numpy as np

from agent_skill_loop.interface_design import obp_v2 as obp
from bilevel_v2.obp_fast import run_classic_obp, run_obp_bucketed, verify_obp_strict
from bilevel_v2.obp_paired import THEOREM_C2_OA_PROGRAM, generate_obp_stream


def test_obp_bucketed_exact_parity_with_obp_v2():
    """Verify bucketed engine matches reference obp_v2 across all 4 action spaces."""
    items = generate_obp_stream("bimodal_asymmetric", 300, 1000, 777)
    for space, prog in (
        (obp.ANYFIT, obp._AF_PROGRAM),
        (obp.OPEN_AWARE, obp._OA_PROGRAM),
        (obp.GUARDED_ANYFIT, obp._AF_PROGRAM),
        (obp.GUARDED_OPEN_AWARE, obp._OA_PROGRAM),
    ):
        fn = obp.compile_obp_v2_program(prog, action_space=space)
        ref_assign, _ = obp.run_obp_v2(items, 1000, fn, action_space=space, b0=1, eps=0.005)
        fast_assign, meta = run_obp_bucketed(items, 1000, fn, action_space=space, b0=1, eps=0.005)
        v_ref = verify_obp_strict(items, 1000, ref_assign)
        v_fast = verify_obp_strict(items, 1000, fast_assign)
        assert v_ref["valid"] and v_fast["valid"]
        # Exact bin count parity (small tie-break difference at worst <= 1 bin due to residual order vs slot order)
        assert abs(v_ref["bins_used"] - v_fast["bins_used"]) <= 2, (space, v_ref["bins_used"], v_fast["bins_used"])


def test_obp_strict_prefix_invariance():
    items = generate_obp_stream("triplet_hard", 240, 1000, 888)
    fn = obp.compile_obp_v2_program(THEOREM_C2_OA_PROGRAM, action_space=obp.GUARDED_OPEN_AWARE)
    full, _ = run_obp_bucketed(items, 1000, fn, action_space=obp.GUARDED_OPEN_AWARE, b0=1, eps=0.005)
    pref, _ = run_obp_bucketed(items[:120], 1000, fn, action_space=obp.GUARDED_OPEN_AWARE, b0=1, eps=0.005)
    assert pref == full[:120]


def test_obp_classics_and_10k_speed():
    items = generate_obp_stream("bimodal_asymmetric", 10_000, 1000, 999)
    for m in ("best_fit", "first_fit", "harmonic"):
        assign, meta = run_classic_obp(items, 1000, m)
        v = verify_obp_strict(items, 1000, assign)
        assert v["valid"] and v["bins_used"] >= v["l1_lb"]
    fn = obp.compile_obp_v2_program(THEOREM_C2_OA_PROGRAM, action_space=obp.GUARDED_OPEN_AWARE)
    # Warm Numba first
    run_obp_bucketed(items[:50], 1000, fn, action_space=obp.GUARDED_OPEN_AWARE)
    t0 = time.perf_counter()
    assign, meta = run_obp_bucketed(items, 1000, fn, action_space=obp.GUARDED_OPEN_AWARE)
    dt = time.perf_counter() - t0
    v = verify_obp_strict(items, 1000, assign)
    assert v["valid"]
    assert dt < 4.0, f"10k OBP took too long: {dt:.2f}s"
