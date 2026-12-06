"""The online bin-packing priority interface."""

from __future__ import annotations

import math
import time
from typing import Any, Callable, Iterable, Mapping

import numpy as np

from agent_skill_loop.cvrp_workbench.tsp_obp import run_obp_online_arrivals

from .contracts import HookSpec
from .packing_adapters import OBP_PROTOCOL_ID, checked_packing_scores
from .templates import TemplateSpec, compute_template_source_sha256, register_template

OBP_TEMPLATE_ID = "obp_online_priority"
OBP_BEST_FIT_HOOK_CODE = """def priority(current_item, feasible_remaining_capacities):
    return -feasible_remaining_capacities
"""
OBP_FIRST_FIT_HOOK_CODE = """def priority(current_item, feasible_remaining_capacities):
    return -np.arange(len(feasible_remaining_capacities))
"""


def run_obp_online_priority_v1(
    items: Iterable[float],
    capacity: float,
    priority: Callable[..., Any],
    *,
    postprocess_mode: str = "none",
    time_budget_ms: float | None = 500.0,
    template_options: Mapping[str, Any] | None = None,
    capture_merge_sequence: bool = False,
) -> tuple[list[int] | None, dict[str, Any]]:
    if postprocess_mode != "none":
        raise ValueError("unsupported_postprocess_mode")

    def score(item: float, spaces: np.ndarray) -> np.ndarray:
        return checked_packing_scores(priority(item, spaces), len(spaces))

    return run_obp_online_arrivals(
        items, capacity, score, solve_deadline_ms=time_budget_ms, capture_trace=capture_merge_sequence,
    )


_HOOK_SPEC = HookSpec("priority", ("current_item", "feasible_remaining_capacities"),
                      output_shape_arg="feasible_remaining_capacities")
register_template(TemplateSpec(
    template_id=OBP_TEMPLATE_ID,
    template_version="v1",
    problem_family="obp",
    paradigm="sequential_construct",
    hook_name=_HOOK_SPEC.name,
    hook_signature=_HOOK_SPEC.signature,
    allowed_postprocess_modes=frozenset({"none"}),
    runner=run_obp_online_priority_v1,
    default_task_description=(
        "Score the read-only array of feasible remaining capacities for the current arriving item. "
        "Return one finite priority per bin in opening order. The highest score wins and ties favor "
        "the earliest opened bin. When no bin fits, the runner opens one without calling the hook. "
        "Previous assignments are final."
    ),
    default_template_program=OBP_BEST_FIT_HOOK_CODE,
    default_baseline_hook_code=OBP_BEST_FIT_HOOK_CODE,
    template_source_sha256=compute_template_source_sha256(
        run_obp_online_priority_v1, run_obp_online_arrivals, checked_packing_scores,
    ),
    protocol_id=OBP_PROTOCOL_ID,
    hook_specs=(_HOOK_SPEC,),
))


OBP_DIMENSIONLESS_TEMPLATE_ID = "obp_online_priority_v2"
OBP_DIMENSIONLESS_BEST_FIT_HOOK_CODE = """def priority(current_item, feasible_remaining_capacities, mean_seen, open_bin_residual_histogram):
    return -feasible_remaining_capacities
"""
OBP_DIMENSIONLESS_FIRST_FIT_HOOK_CODE = """def priority(current_item, feasible_remaining_capacities, mean_seen, open_bin_residual_histogram):
    return -np.arange(len(feasible_remaining_capacities))
"""


def _normalized_residual(space: float | np.ndarray, capacity: float) -> Any:
    # Clamp feasibility tolerance at zero and preserve ties after rescaling.
    return np.maximum(np.round(space / capacity, decimals=14), 0.0)


def _residual_bucket(space: float, capacity: float, bucket_count: int) -> int:
    return min(int(_normalized_residual(space, capacity) * bucket_count), bucket_count - 1)


def _immutable_float_snapshot(values: np.ndarray) -> np.ndarray:
    return np.frombuffer(values.tobytes(), dtype=np.float64)


def run_obp_online_priority_v2(
    items: Iterable[float],
    capacity: float,
    priority: Callable[..., Any],
    *,
    postprocess_mode: str = "none",
    time_budget_ms: float | None = 500.0,
    template_options: Mapping[str, Any] | None = None,
    capture_merge_sequence: bool = False,
) -> tuple[list[int] | None, dict[str, Any]]:
    if postprocess_mode != "none":
        raise ValueError("unsupported_postprocess_mode")

    started = time.perf_counter()
    deadline = math.inf if time_budget_ms is None else started + time_budget_ms / 1000.0
    tolerance = capacity * 1e-12
    remaining = np.empty(16, dtype=np.float64)
    bucket_counts = np.zeros(10, dtype=np.int64)
    open_count = 0
    normalized_seen_sum = 0.0
    assignments: list[int] = []
    open_trace: list[bool] = []
    hook_calls = 0
    hook_seconds = 0.0

    for item in items:
        if time.perf_counter() >= deadline:
            break
        normalized_item = round(item / capacity, 14)
        normalized_seen_sum += normalized_item
        mean_seen = normalized_seen_sum / (len(assignments) + 1)
        feasible = np.flatnonzero(remaining[:open_count] + tolerance >= item)
        opened = not feasible.size
        if opened:
            if open_count == len(remaining):
                remaining = np.resize(remaining, 2 * open_count)
            selected = open_count
            remaining[selected] = capacity - item
            open_count += 1
        else:
            spaces = _immutable_float_snapshot(_normalized_residual(remaining[feasible], capacity))
            histogram = _immutable_float_snapshot(bucket_counts / open_count)
            hook_started = time.perf_counter()
            scores = checked_packing_scores(priority(normalized_item, spaces, mean_seen, histogram), len(feasible))
            hook_seconds += time.perf_counter() - hook_started
            hook_calls += 1
            if time.perf_counter() >= deadline:
                break
            selected = int(feasible[int(np.argmax(scores))])
            bucket_counts[_residual_bucket(remaining[selected], capacity, len(bucket_counts))] -= 1
            remaining[selected] -= item
        bucket_counts[_residual_bucket(remaining[selected], capacity, len(bucket_counts))] += 1
        assignments.append(selected)
        if capture_merge_sequence:
            open_trace.append(opened)

    exhausted = time.perf_counter() >= deadline
    meta: dict[str, Any] = {
        "budget_exhausted": exhausted,
        "stop_reason": "solve_deadline" if exhausted else "completed",
        "hook_call_count": hook_calls,
        "hook_ms": hook_seconds * 1000.0,
    }
    if capture_merge_sequence:
        meta.update(decision_trace=assignments, bin_open_trace=open_trace)
    return (None if exhausted else assignments), meta


_DIMENSIONLESS_HOOK_SPEC = HookSpec(
    "priority", ("current_item", "feasible_remaining_capacities", "mean_seen", "open_bin_residual_histogram"),
    output_shape_arg="feasible_remaining_capacities",
)
register_template(TemplateSpec(
    template_id=OBP_DIMENSIONLESS_TEMPLATE_ID,
    template_version="v2",
    problem_family="obp",
    paradigm="sequential_construct",
    hook_name=_DIMENSIONLESS_HOOK_SPEC.name,
    hook_signature=_DIMENSIONLESS_HOOK_SPEC.signature,
    allowed_postprocess_modes=frozenset({"none"}),
    runner=run_obp_online_priority_v2,
    default_task_description=(
        "Return one finite priority per feasible bin. The highest score wins and ties favor opening order. "
        "All input weights and residuals are fractions of capacity. The mean_seen scalar includes the current "
        "arrival. The read-only histogram contains ten shares of all opened bins by their residual fraction "
        "before this assignment, from [0, 0.1) to [0.9, 1]. The feasible residual array is also read-only. "
        "When no bin fits, the runner opens one without calling the hook. Previous assignments are final."
    ),
    default_template_program=OBP_DIMENSIONLESS_BEST_FIT_HOOK_CODE,
    default_baseline_hook_code=OBP_DIMENSIONLESS_BEST_FIT_HOOK_CODE,
    template_source_sha256=compute_template_source_sha256(
        run_obp_online_priority_v2, _normalized_residual, _residual_bucket,
        _immutable_float_snapshot, checked_packing_scores,
    ),
    protocol_id=OBP_PROTOCOL_ID,
    hook_specs=(_DIMENSIONLESS_HOOK_SPEC,),
))
