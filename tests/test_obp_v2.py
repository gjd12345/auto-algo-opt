import json
import math
from collections import Counter
from fractions import Fraction
from pathlib import Path

import numpy as np
import pytest

from agent_skill_loop.interface_design.obp_v2 import (
    ANYFIT, CLASSIC_BEST_FIT_V2, DEV_SUITE, GUARDED_ANYFIT, GUARDED_OPEN_AWARE,
    INDEPENDENT_SUITE, NATIVE_HOOK_ARGS, NATIVE_RAW, OPEN_AWARE, REGIMES, SELECT_SUITE,
    SURVIVAL_ONLY_AF, THEOREM_C2_ANALYTICAL_AF, THEOREM_C2_GUARDED_OA,
    compile_obp_v2_program, run_obp_native_raw, run_obp_v2, verify_obp_v2,
)
from agent_skill_loop.interface_design.templates import get_template_spec
from tools.eval_obp_v2 import BPPLIB, default_solvers, evaluate_suite, load_obp_v2_suite, load_solvers, main


def test_c2_minimal_complementary_match_separation():
    items = (1, 2, 5, 1, 4)
    survival, _ = run_obp_v2(items, 7, SURVIVAL_ONLY_AF)
    paired, _ = run_obp_v2(items, 7, THEOREM_C2_ANALYTICAL_AF)
    assert survival == [0, 0, 1, 0, 2]
    assert paired == [0, 0, 1, 1, 0]


def test_c2_shadow_reservation_at_every_prefix_on_100_streams():
    def prefer_new(*features):
        return 2 * features[-1] + features[1]

    for seed in range(100):
        rng = np.random.default_rng(seed)
        capacity = (7, 100, 150, 500, 1000)[seed % 5]
        span = (capacity // 2 + 1, 1)[seed % 2]
        items = rng.integers(span, capacity + 1, size=230).tolist()
        b0 = seed % 3
        deltas = []
        for space in (GUARDED_ANYFIT, GUARDED_OPEN_AWARE):
            assignments, trace = run_obp_v2(items, capacity, prefer_new, action_space=space,
                                             b0=b0, capture_merge_sequence=True)
            live, shadow, shadow_order, physical_ids = {}, {}, [], {}
            for i, (weight, actual, reference) in enumerate(zip(
                items, trace["placement_slot_trace"], trace["shadow_slot_trace"], strict=True,
            )):
                fitting = [slot for slot in shadow_order if shadow[slot] >= weight]
                if fitting:
                    assert reference == min(fitting, key=shadow.__getitem__)
                else:
                    assert reference not in shadow and reference not in live
                    shadow[reference] = capacity
                    shadow_order.append(reference)
                shadow[reference] -= weight
                if space == GUARDED_ANYFIT and actual not in live:
                    assert all(rem - weight < shadow.get(slot, 0) for slot, rem in live.items())
                physical_ids.setdefault(actual, len(physical_ids))
                live[actual] = live.get(actual, capacity) - weight
                assert assignments[i] == physical_ids[actual]
                assert live[actual] >= 0
                assert all(live.get(slot, capacity) >= reserved for slot, reserved in shadow.items())
                allowance = b0 + len(shadow) // 200
                assert trace["shadow_bf_prefix"][i] == len(shadow)
                assert trace["allowance_prefix"][i] == allowance
                assert len(live) <= len(shadow) + allowance
            deltas.append(len(live) - len(shadow))
        if span > 1:
            assert deltas == [0, 0]


@pytest.mark.parametrize("space", [ANYFIT, OPEN_AWARE, GUARDED_ANYFIT, GUARDED_OPEN_AWARE])
def test_causal_prefix_and_bit_exact_scaling(space):
    # Together these hit the int64 path, the multiprecision path, and close fits.
    tiny = math.ldexp(1.0, -100)
    streams = [
        (7, (1, 2, 5, 1, 4, 6, 1, 2, 3)),
        (1.0, (0.5, tiny, 0.5, 0.25, 0.375, 0.125, 0.0625, 0.3125)),
    ]
    for capacity, items in streams:
        def run(values, limit):
            observations = []

            def score(*features):
                assert all(x.ndim == 1 and x.dtype == np.float64 and not x.flags.writeable for x in features)
                with pytest.raises(ValueError):
                    features[1].setflags(write=True)
                observations.append(tuple(x.tobytes() for x in features))
                return THEOREM_C2_GUARDED_OA(*features)

            def arrivals():
                for i, weight in enumerate(values):
                    assert len(observations) == i
                    yield weight

            packed, trace = run_obp_v2(arrivals(), limit, score, action_space=space, capture_merge_sequence=True)
            assert verify_obp_v2(values, limit, packed, action_space=space)["valid"]
            return packed, observations, trace["bin_open_trace"]

        original = run(items, capacity)
        assert run(tuple(8 * x for x in items), 8 * capacity) == original
        for prefix in range(1, len(items)):
            assert run(items[:prefix], capacity) == tuple(part[:prefix] for part in original)


def test_exact_best_fit_rejects_sub_double_double_overload():
    tiny = 2.0 ** -150
    items = (0.5, 2.0 ** -60, tiny, 0.5 - 2.0 ** -53, 2.0 ** -53 - 2.0 ** -60)
    assert sum(map(Fraction, items)) > 1
    assignments, _ = run_obp_v2(items, 1, CLASSIC_BEST_FIT_V2)
    assert assignments == [0, 0, 0, 0, 1]


def test_native_raw_interface_and_frozen_manifest(monkeypatch):
    def score(item_raw, rem_raw, cap_raw):
        assert (item_raw, cap_raw) == (2.0, 7.0)
        assert rem_raw.tolist() == [6.0]
        assert not rem_raw.flags.writeable
        return -rem_raw

    assert run_obp_native_raw((1, 2), 7, score)[0] == [0, 0]
    template = get_template_spec(NATIVE_RAW, "v1")
    assert template.hook_signature == NATIVE_HOOK_ARGS
    record = {
        "solver_id": "native-peer", "problem_family": "obp", "paradigm": template.paradigm,
        "template_id": NATIVE_RAW, "template_version": "v1", "protocol_id": template.protocol_id,
        "template_source_sha256": template.template_source_sha256, "hook_name": "score_bins",
        "hook_code": template.default_baseline_hook_code, "design_sha256": "design",
        "origin_run": "unit-test", "kb_release_id": "unit-test",
    }
    monkeypatch.setattr(Path, "read_text", lambda *_args, **_kwargs: json.dumps({"solvers": [record]}))
    solver, = load_solvers("unused.json")
    hook = compile_obp_v2_program(solver.source, action_space=solver.action_space)
    assert template.runner((1, 2), 7, hook)[0] == [0, 0]
    record["template_source_sha256"] = "wrong"
    with pytest.raises(ValueError, match="incompatible_frozen_obp_v2_solver"):
        load_solvers("unused.json")


def test_suite_roles_and_final_test_lock(capsys):
    dev = load_obp_v2_suite(DEV_SUITE)
    select = load_obp_v2_suite(SELECT_SUITE)
    for suite, split in ((dev, "dev"), (select, "select")):
        assert suite["split"] == split
        assert Counter(row["obp_regime"] for row in suite["instances"]) == dict.fromkeys(REGIMES, 8)
        assert Counter(row["weibull_shape"] for row in suite["instances"] if "weibull_shape" in row) == {
            1.5: 2, 2.0: 2, 3.0: 2, 5.0: 2,
        }
    assert {row["capacity"] for row in dev["instances"]} == {100, 150, 500, 1000}
    assert {row["capacity"] for row in dev["instances"]}.isdisjoint(row["capacity"] for row in select["instances"])
    with pytest.raises(PermissionError, match="--allow-final-test"):
        load_obp_v2_suite(INDEPENDENT_SUITE)
    with pytest.raises(SystemExit) as exit_info:
        main(["--suite", INDEPENDENT_SUITE])
    assert exit_info.value.code == 2
    assert "--allow-final-test" in capsys.readouterr().err


def test_bpplib_auto_scale_check_and_group_statistics():
    suite = {
        "suite_id": BPPLIB, "split": "heldout", "instances": [
            {"items": (1, 2, 5, 1, 4), "capacity": 7, "instance_id": "fixture", "source_tag": "fixture"},
        ],
    }
    baseline, *_, guarded = default_solvers(probe=True)
    report = evaluate_suite(suite, [baseline, guarded])
    assert report["bootstrap_samples"] == 10000
    assert report["summary"] == report["strata"]["fixture"]
    assert [row["scale_8x_exact_matches"] for row in report["summary"]] == [1, 1]
    assert report["summary"][1]["p_holm_bonferroni"] == 1
