"""Unit tests for Phase 4.1 Theorem C strict-online OBP engine and evaluator."""

from __future__ import annotations

import pytest

from agent_skill_loop.interface_design import obp_quality as obpq
from tools import eval_obp_quality as eoq


def test_theorem_c_counterexamples_c1_and_c2():
    # Counterexample C1: items (6, 7, 2, 2, 3), C = 10
    # Under strict Any-Fit: Best-Fit uses 3 bins, DeadZone-Avoidance uses 2 bins (= L1).
    items_c1 = [6, 7, 2, 2, 3]
    bf_hook = obpq.compile_obp_program(obpq.CLASSIC_BEST_FIT_PROGRAM)
    dz_hook = obpq.compile_obp_program(
        "def score_bins(item_norm, rem_norm, after_norm, surv_before, surv_after, delta_deadzone, "
        "mean_seen, std_seen, fill_frac_mean, is_new_bin):\n"
        "    return -delta_deadzone - 1e-6 * rem_norm - 1e6 * is_new_bin\n"
    )
    asgn_bf, _ = obpq.run_obp_quality(items_c1, 10, bf_hook, action_space=obpq.ANYFIT)
    asgn_dz, _ = obpq.run_obp_quality(items_c1, 10, dz_hook, action_space=obpq.ANYFIT)
    diag_bf = obpq.compute_theorem_c_diagnostics(items_c1, 10, asgn_bf, action_space=obpq.ANYFIT)
    diag_dz = obpq.compute_theorem_c_diagnostics(items_c1, 10, asgn_dz, action_space=obpq.ANYFIT)
    assert diag_bf["bins_used"] == 3
    assert diag_dz["bins_used"] == 2
    assert diag_dz["L1_lb"] == 2

    # Counterexample C2: items (4, 4, 6, 6), C = 10
    # Every Any-Fit uses 3 bins; Open-Aware threshold rule uses 2 bins (= L1).
    items_c2 = [4, 4, 6, 6]
    asgn_af, _ = obpq.run_obp_quality(items_c2, 10, bf_hook, action_space=obpq.ANYFIT)
    oa_hook = obpq.compile_obp_program(
        "def score_bins(item_norm, rem_norm, after_norm, surv_before, surv_after, delta_deadzone, "
        "mean_seen, std_seen, fill_frac_mean, is_new_bin):\n"
        "    return np.where((item_norm <= 0.5 + 1e-12) & (is_new_bin > 0.5) & (after_norm >= 0.6 - 1e-12), "
        "10.0, np.where((item_norm <= 0.5 + 1e-12) & (after_norm < 0.6 - 1e-12), -10.0, -rem_norm - 5.0 * is_new_bin))\n"
    )
    asgn_oa, _ = obpq.run_obp_quality(items_c2, 10, oa_hook, action_space=obpq.OPEN_AWARE)
    diag_af = obpq.compute_theorem_c_diagnostics(items_c2, 10, asgn_af, action_space=obpq.ANYFIT)
    diag_oa = obpq.compute_theorem_c_diagnostics(items_c2, 10, asgn_oa, action_space=obpq.OPEN_AWARE)
    assert diag_af["bins_used"] == 3
    assert diag_oa["bins_used"] == 2


@pytest.mark.parametrize("action_space", (obpq.ANYFIT, obpq.OPEN_AWARE))
def test_strict_online_prefix_invariance(action_space: str):
    prefix = [35, 42, 18, 61, 29, 44, 17, 55, 23, 38]
    stream_a = prefix + [90, 85, 88, 92, 95]
    stream_b = prefix + [10, 11, 12, 13, 14]
    code = (
        obpq.THEOREM_C_DEADZONE_ANYFIT_PROGRAM
        if action_space == obpq.ANYFIT
        else obpq.THEOREM_C_DEADZONE_OPEN_AWARE_PROGRAM
    )
    hook = obpq.compile_obp_program(code)
    asgn_a, _ = obpq.run_obp_quality(stream_a, 100, hook, action_space=action_space)
    asgn_b, _ = obpq.run_obp_quality(stream_b, 100, hook, action_space=action_space)
    assert asgn_a[: len(prefix)] == asgn_b[: len(prefix)]


@pytest.mark.parametrize("action_space", (obpq.ANYFIT, obpq.OPEN_AWARE))
def test_exact_8x_positive_scaling_invariance(action_space: str):
    suite = obpq.load_obp_stream_suite(obpq.DEV_SUITE)
    code = (
        obpq.THEOREM_C_DEADZONE_ANYFIT_PROGRAM
        if action_space == obpq.ANYFIT
        else obpq.THEOREM_C_DEADZONE_OPEN_AWARE_PROGRAM
    )
    hook = obpq.compile_obp_program(code)
    for inst in suite["instances"][:4]:
        items = inst["items"][:150]
        cap = inst["capacity"]
        asgn_1x, _ = obpq.run_obp_quality(items, cap, hook, action_space=action_space)
        asgn_8x, _ = obpq.run_obp_quality([w * 8 for w in items], cap * 8, hook, action_space=action_space)
        assert asgn_1x == asgn_8x
        diag = obpq.compute_theorem_c_diagnostics(items, cap, asgn_1x, action_space=action_space)
        assert diag["L1_lb"] <= diag["L2_online_lb"] <= diag["bins_used"]


def test_hook_inputs_are_readonly_and_mutation_fails():
    def mutating_hook(item_norm, rem_norm, *rest):
        rem_norm[0] = 0.0
        return -rem_norm

    with pytest.raises(ValueError):
        obpq.run_obp_quality([30, 40, 20, 50], 100, mutating_hook, action_space=obpq.ANYFIT)


def test_independent_stream_suite_locked_without_opt_in():
    with pytest.raises(PermissionError):
        obpq.load_obp_stream_suite(obpq.INDEPENDENT_SUITE, allow_final_test=False)
    with pytest.raises(PermissionError):
        eoq.load_obp_quality_suite(obpq.INDEPENDENT_SUITE, allow_final_test=False)
    suite = obpq.load_obp_stream_suite(obpq.INDEPENDENT_SUITE, allow_final_test=True)
    assert len(suite["instances"]) == 60
