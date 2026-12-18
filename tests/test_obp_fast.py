"""Unit tests for residual-bucket OBP engine, exact unguarded parity, guarded boundary, and strict causality."""
from __future__ import annotations

from collections import Counter
import math
import time
import numpy as np

from agent_skill_loop.interface_design import obp_v2 as obp
from bilevel_v2.obp_fast import run_classic_obp, run_obp_bucketed, verify_obp_strict
from bilevel_v2.obp_paired import THEOREM_C2_OA_PROGRAM, generate_obp_stream


def _run_unguarded_bin_by_bin_ref(
    items: list[int],
    cap: int,
    score_fn,
    *,
    open_aware: bool,
) -> tuple[list[int], list[Counter[int]]]:
    """Uncompressed bin-by-bin reference with ascending-residual tie-break and per-step multiset trace."""
    rems: list[int] = []
    assigns: list[int] = []
    multisets: list[Counter[int]] = []
    counts = np.zeros(cap + 1, dtype=np.int64)
    count = 0
    large = 0
    mean = 0.0
    m2 = 0.0
    tight = int(cap // 14)
    wide = int(cap // 7)
    inv_c = 1.0 / float(cap)

    for w in items:
        # Update online empirical stats causally on arrival (past + current item), matching obp_v2 / obp_fast
        count += 1
        counts[w] += 1
        wn = w * inv_c
        if 2 * w > cap:
            large += 1
        delta = wn - mean
        mean += delta / float(count)
        m2 += delta * (wn - mean)

        cands = [i for i, r in enumerate(rems) if r >= w]
        # Deterministic ascending-residual tie-break across individual open bins
        cands.sort(key=lambda idx: (rems[idx], idx))
        if not cands:
            bid = len(rems)
            rems.append(cap - w)
        else:
            cand_rems = [rems[i] for i in cands]
            new_cand = open_aware
            if new_cand:
                cand_rems.append(cap)
            m = len(cand_rems)
            inv_cnt = 1.0 / float(count)
            std = math.sqrt(max(0.0, m2 / float(count)))
            frac_large = float(large) * inv_cnt
            feats = np.zeros((len(obp.HOOK_ARGS), m), dtype=np.float64)
            for j, r in enumerate(cand_rems):
                a = r - w
                before_above = int(counts[r + 1 :].sum()) if r < cap else 0
                after_above = int(counts[a + 1 :].sum()) if a < cap else 0
                before_surv = before_above * inv_cnt
                after_surv = after_above * inv_cnt
                b_lo = max(1, r - tight)
                a_lo = max(1, a - tight)
                w_lo = max(1, a - wide)
                bm = int(counts[b_lo : r + 1].sum()) * inv_cnt if r >= 1 else 0.0
                am = int(counts[a_lo : a + 1].sum()) * inv_cnt if a >= 1 else 0.0
                wm = int(counts[w_lo : a + 1].sum()) * inv_cnt if a >= 1 else 0.0
                dz = (a * inv_c) * after_surv - (r * inv_c) * before_surv
                feats[0, j] = wn
                feats[1, j] = r * inv_c
                feats[2, j] = a * inv_c
                feats[3, j] = before_surv
                feats[4, j] = after_surv
                feats[5, j] = dz
                feats[6, j] = bm
                feats[7, j] = am
                feats[8, j] = wm
                feats[9, j] = dz - (am - bm)
                feats[10, j] = mean
                feats[11, j] = std
                feats[12, j] = frac_large
                feats[13, j] = 1.0 if (new_cand and j == m - 1) else 0.0
            scores = np.asarray(score_fn(*[feats[k] for k in range(len(obp.HOOK_ARGS))]), dtype=np.float64)
            best_j = int(np.argmax(scores))
            if new_cand and best_j == m - 1:
                bid = len(rems)
                rems.append(cap - w)
            else:
                bid = cands[best_j]
                rems[bid] -= w

        assigns.append(bid)
        multisets.append(Counter(rems))
    return assigns, multisets


def test_obp_unguarded_exact_zero_tolerance_parity():
    """Zero-tolerance parity: unguarded per-bin separable rules match bin-by-bin on EVERY prefix multiset."""
    items = generate_obp_stream("bimodal_asymmetric", 180, 1000, 777)
    for space, open_aware, prog in (
        (obp.ANYFIT, False, obp._AF_PROGRAM),
        (obp.OPEN_AWARE, True, obp._OA_PROGRAM),
        (obp.OPEN_AWARE, True, THEOREM_C2_OA_PROGRAM),
    ):
        fn = obp.compile_obp_v2_program(prog, action_space=space)
        ref_assign, ref_multisets = _run_unguarded_bin_by_bin_ref(items, 1000, fn, open_aware=open_aware)
        fast_assign, _ = run_obp_bucketed(items, 1000, fn, action_space=space)
        v_ref = verify_obp_strict(items, 1000, ref_assign)
        v_fast = verify_obp_strict(items, 1000, fast_assign)
        assert v_ref["valid"] and v_fast["valid"]
        assert v_ref["bins_used"] == v_fast["bins_used"], (space, v_ref["bins_used"], v_fast["bins_used"])
        # Reconstruct prefix residual multisets of fast_assign and verify exact step-by-step equality
        fast_rems: list[int] = []
        for step, (w, bid) in enumerate(zip(items, fast_assign)):
            if bid == len(fast_rems):
                fast_rems.append(1000 - w)
            else:
                fast_rems[bid] -= w
            assert Counter(fast_rems) == ref_multisets[step], f"multiset mismatch at step {step} for {space}"


def test_obp_guarded_shadow_representative_counterexample():
    """Counterexample proving guarded shadow-reservation trajectory depends on same-residual representative choice.

    Under Q=10, b0=2, eps=0 with per-bin separable rule s = -rem_norm + 1.5*(item_norm < 0.5)*is_new_bin,
    two safe bins with identical physical residual can have distinct shadow residuals; choosing the
    min-shadow-res representative (bucketed engine) yields 19 bins while earliest-open safe representative
    (obp_v2) yields 17 bins. Both are valid guarded solutions, proving physical-residual-only compression
    is an explicit representative policy rather than unconditional trajectory equivalence under guards.
    """
    items = [5, 9, 3, 5, 8, 2, 10, 8, 2, 7, 4, 9, 8, 5, 10, 6, 5, 3, 9, 5, 7, 6, 4, 6]
    args_sig = ", ".join(obp.HOOK_ARGS)
    prog = f"""
def score_bins({args_sig}):
    return -rem_norm + 1.5 * (item_norm < 0.5) * is_new_bin
"""
    fn = obp.compile_obp_v2_program(prog, action_space=obp.GUARDED_OPEN_AWARE)
    ref_assign, _ = obp.run_obp_v2(items, 10, fn, action_space=obp.GUARDED_OPEN_AWARE, b0=2, eps=0.0)
    fast_assign, _ = run_obp_bucketed(items, 10, fn, action_space=obp.GUARDED_OPEN_AWARE, b0=2, eps=0.0)
    v_ref = verify_obp_strict(items, 10, ref_assign)
    v_fast = verify_obp_strict(items, 10, fast_assign)
    assert v_ref["valid"] and v_fast["valid"]
    assert v_fast["bins_used"] == 19
    assert v_ref["bins_used"] == 17


def test_obp_bucketed_feasibility_across_all_action_spaces():
    """Verify bucketed engine produces valid, competitive solutions across all 4 action spaces."""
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
        if space in (obp.ANYFIT, obp.OPEN_AWARE):
            assert v_ref["bins_used"] == v_fast["bins_used"]
        else:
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
