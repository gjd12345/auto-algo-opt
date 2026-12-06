from __future__ import annotations

import numpy as np
import pytest

from agent_skill_loop.interface_design import InterfaceValidator, build_interface_design, get_template_spec
from agent_skill_loop.interface_design.obp_templates import (
    OBP_DIMENSIONLESS_TEMPLATE_ID,
    OBP_TEMPLATE_ID,
    run_obp_online_priority_v2,
)
from agent_skill_loop.interface_design.packing_probes import PACKING_MOCK_CANDIDATES_BY_TEMPLATE


def test_dimensionless_hook_reads_only_immutable_prefix_features():
    observations = []

    def arrivals():
        yield 750
        yield 625
        yield 250
        assert len(observations) == 1
        yield 125

    def priority(item, spaces, mean_seen, histogram):
        for array in (spaces, histogram):
            with pytest.raises(ValueError):
                array.setflags(write=True)
        observations.append((item, spaces.tolist(), mean_seen, histogram.tolist()))
        return -spaces

    assignments, trace = run_obp_online_priority_v2(arrivals(), 1000, priority, capture_merge_sequence=True)
    assert assignments == trace["decision_trace"] == [0, 1, 0, 1]
    assert trace["bin_open_trace"] == [True, True, False, False]
    assert observations[0] == (0.25, [0.25, 0.375], 1.625 / 3, [0, 0, 0.5, 0.5, 0, 0, 0, 0, 0, 0])
    assert observations[1] == (0.125, [0.375], 1.75 / 4, [0.5, 0, 0, 0.5, 0, 0, 0, 0, 0, 0])


def test_dimensionless_stream_features_are_unchanged_when_rescaled():
    weights = (21, 31, 9, 3, 7, 18, 11, 29, 9, 1, 20, 3)
    runs = []
    for factor in (1e-3, 1, 1e3):
        observations = []

        def priority(item, spaces, mean_seen, histogram):
            observations.append((item, spaces.tolist(), mean_seen, histogram.tolist()))
            target_slack = mean_seen * (1.0 - histogram[0])
            return -np.abs(spaces - item - target_slack)

        assignments, trace = run_obp_online_priority_v2(
            (item * factor for item in weights), 37 * factor, priority, capture_merge_sequence=True,
        )
        runs.append((assignments, trace["bin_open_trace"], observations))

    assert runs[0] == runs[1] == runs[2]


def test_dimensionless_template_preserves_v1_hash_and_passes_worker_validation():
    v1 = get_template_spec(OBP_TEMPLATE_ID, "v1")
    assert v1.template_source_sha256 == "03040ab65322ab04abd19983dc276e2f1a9bb542359b433a08b0392f72418552"
    design = build_interface_design(OBP_DIMENSIONLESS_TEMPLATE_ID, "v2")
    assert design.protocol_id == v1.protocol_id
    candidate = PACKING_MOCK_CANDIDATES_BY_TEMPLATE[OBP_DIMENSIONLESS_TEMPLATE_ID][1]
    report = InterfaceValidator(solve_deadline_ms=500).validate(design, hook_code_override=candidate)
    assert report.passed, [failure.as_dict() for failure in report.failures]
    assert [(gate["gate_id"], gate["passed"]) for gate in report.gates] == [(i, True) for i in range(1, 6)]


def test_dimensionless_scores_remain_finite_vectors_and_timeout_has_no_complete_assignment():
    with pytest.raises(ValueError, match="invalid_return"):
        run_obp_online_priority_v2([0.6, 0.25], 1, lambda *_: 0)
    with pytest.raises(ValueError, match="nonfinite_hook_scores"):
        run_obp_online_priority_v2([0.6, 0.25], 1, lambda *_: [np.inf])

    def unexpected_call(*_):
        pytest.fail("the hook was called after the solve deadline")

    assignments, trace = run_obp_online_priority_v2(
        [0.6, 0.25], 1, unexpected_call, time_budget_ms=0, capture_merge_sequence=True,
    )
    assert assignments is None
    assert trace["budget_exhausted"] is True
    assert trace["decision_trace"] == []
