"""Strictly online, dimensionless 1D bin packing for the two Theorem C action spaces.

Import this module to register the templates and their distinct runtime protocols.
"""
from __future__ import annotations

import math
import time
from functools import partial
from itertools import product
from numbers import Integral
from typing import Any, Callable, Iterable, Mapping, Sequence

import numpy as np

try:
    from numba import njit
except ImportError:
    def njit(**_options):
        return lambda function: function

from agent_skill_loop.cvrp_workbench.tsp_obp import verify_obp_solution as _verify_packing

from .contracts import HookSpec
from .packing_adapters import _failure_verification, _online_record, _prepare_inputs
from .runtime import ProblemRuntimeAdapter, compile_hook_function, register_problem_adapter
from .templates import TemplateSpec, compute_template_source_sha256, register_template

ANYFIT = "anyfit"
OPEN_AWARE = "open_aware"
TEMPLATE_IDS = {
    ANYFIT: "obp_anyfit_dimless",
    OPEN_AWARE: "obp_open_aware_dimless",
}
HOOK_ARGS = (
    "item_norm", "rem_norm", "after_norm", "surv_before", "surv_after", "delta_deadzone",
    "mean_seen", "std_seen", "fill_frac_mean", "is_new_bin",
)
_HOOK_SPEC = HookSpec("score_bins", HOOK_ARGS, output_shape_arg="rem_norm")
_PROGRAM_HEADER = f"def score_bins({', '.join(HOOK_ARGS)}):\n    return "
CLASSIC_BEST_FIT_PROGRAM = _PROGRAM_HEADER + "-rem_norm - 1e6 * is_new_bin\n"
CLASSIC_FIRST_FIT_PROGRAM = _PROGRAM_HEADER + "-np.arange(len(rem_norm), dtype=np.float64) - 1e6 * is_new_bin\n"
THEOREM_C_DEADZONE_ANYFIT_PROGRAM = _PROGRAM_HEADER + "-delta_deadzone - 0.1 * rem_norm - 1e6 * is_new_bin\n"
THEOREM_C_DEADZONE_OPEN_AWARE_PROGRAM = _PROGRAM_HEADER + "-delta_deadzone - 0.15 * after_norm - 0.35 * is_new_bin\n"

_SCALE = 10**14
_BUCKET_WIDTH = _SCALE // 100
_ALPHAS = (0.1, 0.2, 0.25, 0.3, 1 / 3, 0.4)
_UPPER = (0.9, 0.8, 0.75, 0.7, 2 / 3, 0.6)
_EPS = 2.220446049250313e-16


def compile_obp_program(source: str) -> Callable[..., Any]:
    return compile_hook_function(source, hook_name=_HOOK_SPEC.name, expected_args=HOOK_ARGS)


@njit(nogil=True)
def _bucket(key):
    return min(key // _BUCKET_WIDTH, 99)


@njit(nogil=True)
def _observe_size(key, roots, histogram, tail_counts, nodes, used):
    """Update a 100-bucket histogram and a compressed radix tree in its changed bucket.

    A node stores its representative key, split bit, two children and subtree count.
    Each path has at most 40 splits because the keys in a bucket span at most 10**12.
    """
    bucket = _bucket(key)
    histogram[bucket] += 1
    tail_counts[:bucket] += 1
    root = roots[bucket]
    if root < 0:
        roots[bucket] = used
        nodes[used, 0] = key
        nodes[used, 4] = 1
        return used + 1

    leaf = root
    while nodes[leaf, 1]:
        bit = nodes[leaf, 1]
        leaf = nodes[leaf, 3 if key & bit else 2]
    difference = key ^ nodes[leaf, 0]
    split = 0
    if difference:
        split = 1
        while difference >> 1:
            difference >>= 1
            split <<= 1

    node = root
    parent = -1
    branch = 0
    while nodes[node, 1] > split:
        nodes[node, 4] += 1
        parent = node
        branch = 3 if key & nodes[node, 1] else 2
        node = nodes[node, branch]
    if split == 0:
        nodes[node, 4] += 1
        return used

    if parent < 0:
        roots[bucket] = used
    else:
        nodes[parent, branch] = used
    nodes[used, 0] = key
    nodes[used, 1] = split
    nodes[used, 2] = node if key & split else used + 1
    nodes[used, 3] = used + 1 if key & split else node
    nodes[used, 4] = nodes[node, 4] + 1
    nodes[used + 1, 0] = key
    nodes[used + 1, 4] = 1
    return used + 2


@njit(nogil=True)
def _count_above(key, roots, tail_counts, nodes):
    bucket = _bucket(key)
    result = tail_counts[bucket]
    node = roots[bucket]
    while node >= 0:
        representative, bit, left, right, count = nodes[node]
        if not bit:
            return result + (count if representative > key else 0)
        mask = -2 * bit
        prefix = key & mask
        node_prefix = representative & mask
        if prefix != node_prefix:
            return result + (count if node_prefix > prefix else 0)
        if key & bit:
            node = right
        else:
            result += nodes[right, 4]
            node = left
    return result


@njit(nogil=True)
def _stable_add(value, sums, corrections, index):
    adjusted = value - corrections[index]
    updated = sums[index] + adjusted
    corrections[index] = (updated - sums[index]) - adjusted
    sums[index] = updated


@njit(nogil=True)
def _volume_ceiling(value):
    # Conservative at an integer boundary after dividing physical weights by C.
    return math.ceil(value - 2 * _EPS * value)


@njit(nogil=True)
def _update_bounds(ratio, sums, corrections, large_counts):
    _stable_add(ratio, sums, corrections, 0)
    if ratio > 0.5:
        large_counts[0] += 1
    l1 = _volume_ceiling(sums[0])
    l2 = max(l1, large_counts[0])
    for i in range(len(_ALPHAS)):
        if ratio > _UPPER[i]:
            large_counts[i + 1] += 1
        elif ratio >= _ALPHAS[i]:
            _stable_add(ratio, sums, corrections, i + 1)
        l2 = max(l2, large_counts[i + 1] + _volume_ceiling(sums[i + 1]))
    return l1, l2


@njit(nogil=True)
def _fits(high, low, weight):
    return high > weight or (high == weight and low >= 0.0)


@njit(nogil=True)
def _subtract_weight(high, low, weight):
    """Keep the rounding error of the physical residual for future fit checks."""
    residual = high - weight
    virtual = residual - high
    error = (high - (residual - virtual)) + (-weight - virtual) + low
    updated = residual + error
    return updated, error - (updated - residual)


@njit(nogil=True)
def _candidate_features(weight, capacity, item_key, remaining, n_open, open_aware,
                        roots, tail_counts, nodes, count, mean, std, fill, candidates, features):
    length = 0
    for bin_id in range(n_open):
        if _fits(remaining[bin_id, 0], remaining[bin_id, 1], weight):
            candidates[length] = bin_id
            length += 1
    if open_aware:
        candidates[length] = n_open
        length += 1

    for j in range(length):
        bin_id = candidates[j]
        is_new = bin_id == n_open
        if is_new:
            rem_key = _SCALE
        else:
            rem_key = round((remaining[bin_id, 0] / capacity) * _SCALE)
        after_key = max(0, rem_key - item_key)
        rem = rem_key / _SCALE
        after = after_key / _SCALE
        before_survival = _count_above(rem_key, roots, tail_counts, nodes) / count
        after_survival = _count_above(after_key, roots, tail_counts, nodes) / count
        features[0, j] = item_key / _SCALE
        features[1, j] = rem
        features[2, j] = after
        features[3, j] = before_survival
        features[4, j] = after_survival
        features[5, j] = after * after_survival - rem * before_survival
        features[6, j] = mean
        features[7, j] = std
        features[8, j] = fill
        features[9, j] = 1.0 if is_new else 0.0
    return length


def _harmonic_scores(item_class, classes, rem_norm, is_new_bin):
    same_class = (classes == item_class) & (is_new_bin == 0.0)
    # Class-owned bins precede opening. An Any-Fit fallback uses the tightest
    # feasible bin across classes and retires its original class reservation.
    return 4.0 * same_class + 2.0 * is_new_bin - rem_norm


# Harmonic-20 uses the trusted kernel's bin ownership. The public score_bins
# contract intentionally carries no bin history.
CLASSIC_HARMONIC_ONLINE_PROGRAM = _harmonic_scores
_HARMONIC_CUTOFFS = tuple(round(1 / k, 14) for k in range(20, 1, -1))


def run_obp_quality(
    items: Iterable[float],
    capacity: float,
    score_bins: Callable[..., Any],
    *,
    action_space: str,
    postprocess_mode: str = "none",
    time_budget_ms: float | None = None,
    template_options: Mapping[str, Any] | None = None,
    capture_merge_sequence: bool = False,
) -> tuple[list[int] | None, dict[str, Any]]:
    """Consume one arrival, commit its bin ID and only then request the next item."""
    if action_space not in TEMPLATE_IDS:
        raise ValueError(f"unknown_obp_action_space:{action_space}")
    if postprocess_mode != "none" or template_options:
        raise ValueError("unsupported_obp_template_options")
    if isinstance(capacity, bool) or not math.isfinite(capacity) or capacity <= 0:
        raise ValueError("invalid_packing_capacity")
    capacity = float(capacity)
    if time_budget_ms is not None and (not math.isfinite(time_budget_ms) or time_budget_ms < 0):
        raise ValueError("invalid_time_budget_ms")

    started = time.perf_counter()
    deadline = math.inf if time_budget_ms is None else started + time_budget_ms / 1000
    open_aware = action_space == OPEN_AWARE
    harmonic = score_bins is CLASSIC_HARMONIC_ONLINE_PROGRAM
    assignments: list[int] = []
    opens: list[bool] = []
    bounds: list[int] = []
    volume_counts = np.zeros(7, dtype=np.int64)
    volume_sums = np.zeros(7, dtype=np.float64)
    volume_corrections = np.zeros_like(volume_sums)
    roots = np.full(100, -1, dtype=np.int64)
    histogram = np.zeros(100, dtype=np.int64)
    tail_counts = np.zeros_like(histogram)
    nodes = np.zeros((128, 5), dtype=np.int64)
    remaining = np.zeros((32, 2), dtype=np.float64)
    classes = np.zeros(len(remaining), dtype=np.int64)
    candidates = np.empty(len(remaining), dtype=np.int64)
    features = np.empty((len(HOOK_ARGS), len(remaining)), dtype=np.float64)
    n_open = used = l1 = l2 = hook_calls = 0
    mean = m2 = seen_volume = hook_seconds = 0.0
    exhausted = False

    stream = iter(items)
    while time.perf_counter() < deadline:
        try:
            weight = float(next(stream))
        except StopIteration:
            break
        if not math.isfinite(weight) or not 0 < weight <= capacity:
            raise ValueError("invalid_packing_item")
        ratio = weight / capacity
        x = round(ratio, 14)
        item_key = round(x * _SCALE)
        count = len(assignments) + 1
        if used + 2 > len(nodes):
            grown = np.zeros((len(nodes) * 2, 5), dtype=np.int64)
            grown[:used] = nodes[:used]
            nodes = grown
        used = _observe_size(item_key, roots, histogram, tail_counts, nodes, used)
        l1, l2 = _update_bounds(ratio, volume_sums, volume_corrections, volume_counts)
        delta = x - mean
        mean += delta / count
        m2 += delta * (x - mean)
        fill = min(1.0, seen_volume / n_open) if n_open else 0.0
        if n_open == len(remaining):
            remaining = np.resize(remaining, (2 * n_open, 2))
            classes = np.resize(classes, 2 * n_open)
            candidates = np.empty(2 * n_open, dtype=np.int64)
            features = np.empty((len(HOOK_ARGS), 2 * n_open), dtype=np.float64)

        length = _candidate_features(
            weight, capacity, item_key, remaining, n_open, open_aware,
            roots, tail_counts, nodes, count, mean, math.sqrt(max(0.0, m2 / count)),
            fill, candidates, features,
        )
        selected = n_open
        if harmonic:
            item_class = 20 - sum(x > cutoff for cutoff in _HARMONIC_CUTOFFS)
        if length:
            hook_start = time.perf_counter()
            if harmonic:
                scores = score_bins(item_class, classes[candidates[:length]], features[1, :length], features[9, :length])
            else:
                # An immutable backing buffer also prevents restoring WRITEABLE via setflags.
                snapshot = np.frombuffer(features[:, :length].tobytes(), dtype=np.float64).reshape(len(HOOK_ARGS), length)
                scores = score_bins(*snapshot)
            scores = np.asarray(scores)
            if scores.shape != (length,) or scores.dtype != np.float64:
                raise ValueError(f"invalid_return:expected_float64_shape={(length,)}")
            if not np.isfinite(scores).all():
                raise ValueError("nonfinite_hook_scores:obp")
            selected = int(candidates[int(np.argmax(scores))])
            hook_seconds += time.perf_counter() - hook_start
            hook_calls += 1

        if time.perf_counter() >= deadline:
            exhausted = True
            break
        opened = selected == n_open
        if opened:
            remaining[selected] = capacity, 0.0
            n_open += 1
        if harmonic:
            classes[selected] = item_class if opened or classes[selected] == item_class else 0
        high, low = remaining[selected]
        remaining[selected] = _subtract_weight(high, low, weight)
        assignments.append(selected)
        seen_volume = volume_sums[0]
        if capture_merge_sequence:
            opens.append(opened)
            bounds.append(int(l2))
    else:
        exhausted = True

    if not exhausted and not assignments:
        raise ValueError("invalid_packing_items")
    meta = {
        "action_space": action_space,
        "budget_exhausted": exhausted,
        "stop_reason": "solve_deadline" if exhausted else "completed",
        "hook_call_count": hook_calls,
        "hook_ms": 1000 * hook_seconds,
    }
    if not exhausted:
        meta.update(L1_lb=int(l1), L2_online_lb=int(l2))
    if capture_merge_sequence:
        meta.update(decision_trace=assignments, bin_open_trace=opens, L2_online_prefix=bounds)
    return (None if exhausted else assignments), meta


def run_obp_anyfit_dimless_v1(items, capacity, score_bins, **kwargs):
    return run_obp_quality(items, capacity, score_bins, action_space=ANYFIT, **kwargs)


def run_obp_open_aware_dimless_v1(items, capacity, score_bins, **kwargs):
    return run_obp_quality(items, capacity, score_bins, action_space=OPEN_AWARE, **kwargs)


@njit(nogil=True)
def _replay(weights, capacity, assignments, anyfit):
    remaining = np.empty((len(weights), 2), dtype=np.float64)
    n_open = 0
    for weight, bin_id in zip(weights, assignments):
        if bin_id < 0 or bin_id > n_open:
            return 1, remaining[:n_open]
        if bin_id == n_open:
            if anyfit:
                for other in range(n_open):
                    if _fits(remaining[other, 0], remaining[other, 1], weight):
                        return 2, remaining[:n_open]
            remaining[bin_id, 0] = capacity
            remaining[bin_id, 1] = 0.0
            n_open += 1
        elif not _fits(remaining[bin_id, 0], remaining[bin_id, 1], weight):
            return 3, remaining[:n_open]
        high, low = remaining[bin_id]
        remaining[bin_id, 0], remaining[bin_id, 1] = _subtract_weight(high, low, weight)
    return 0, remaining[:n_open]


def _verify_assignments(items, capacity, assignments, action_space):
    if action_space is not None and action_space not in TEMPLATE_IDS:
        raise ValueError(f"unknown_obp_action_space:{action_space}")
    err = None
    remaining = None
    if assignments is None:
        err = "time_budget_exceeded"
    elif len(assignments) != len(items):
        err = "item_count_mismatch"
    elif any(isinstance(i, bool) or not isinstance(i, Integral) or not 0 <= i < len(items) for i in assignments):
        err = "invalid_bin_open_order"
    else:
        code, remaining = _replay(np.asarray(items, dtype=np.float64), capacity,
                                  np.asarray(assignments, dtype=np.int64), action_space == ANYFIT)
        err = (None, "invalid_bin_open_order", "unnecessary_bin_open", "bin_capacity_violation")[code]
    if err is not None:
        return _failure_verification(err, None, {}, {}), None
    scaled_items = [item / capacity for item in items]
    result = _verify_packing({"items": scaled_items, "capacity": 1.0}, (), assignments)
    return result, remaining


def verify_obp_solution(items, capacity, assignments, *, action_space=None) -> dict[str, Any]:
    """Replay stable bin IDs, capacity feasibility and the selected opening rule."""
    started = time.perf_counter()
    (weights, limit), _ = _prepare_inputs({"items": items, "capacity": capacity}, "")
    result, _ = _verify_assignments(weights, limit, assignments, action_space)
    result["verify_ms"] = (time.perf_counter() - started) * 1000.0
    return result


def _verify_for_runtime(instance, assignments, original, *, action_space, **_options):
    return verify_obp_solution(original["items"], original["capacity"], assignments, action_space=action_space)


@njit(nogil=True)
def _final_bounds(ratios):
    sums = np.zeros(7, dtype=np.float64)
    corrections = np.zeros_like(sums)
    counts = np.zeros(7, dtype=np.int64)
    l1 = l2 = 0
    for ratio in ratios:
        l1, l2 = _update_bounds(ratio, sums, corrections, counts)
    return l1, l2


def compute_theorem_c_diagnostics(items, capacity, assignments, *, action_space=None) -> dict[str, Any]:
    """Report final lower bounds and the residual-weighted empirical dead-zone share."""
    (weights, limit), _ = _prepare_inputs({"items": items, "capacity": capacity}, "")
    verified, remaining = _verify_assignments(weights, limit, assignments, action_space)
    if not verified["valid"]:
        raise ValueError(f"invalid_obp_solution:{verified['error_code']}")
    ratios = np.asarray(weights, dtype=np.float64) / limit
    l1, l2 = _final_bounds(ratios)
    # Python's round matches the arrival canonicalization, including halfway cases.
    ordered = np.sort(np.fromiter((round(x, 14) for x in ratios.tolist()), dtype=np.float64))
    residual = np.array([round(high / limit, 14) for high in remaining[:, 0].tolist()])
    survival = (len(ordered) - np.searchsorted(ordered, residual, side="right")) / len(ordered)
    slack = float(residual.sum())
    q10 = np.quantile(ordered, 0.1)
    bins = verified["bins_used"]
    return {
        "bins_used": bins,
        "L1_lb": int(l1),
        "L2_online_lb": int(l2),
        "excess_over_L1_pct": 100 * (bins - l1) / l1,
        "excess_over_L2_pct": 100 * (bins - l2) / l2,
        "deadzone_slack_ratio": float(residual @ survival) / slack if slack else 0.0,
        "fragmentation_bin_share": float(np.count_nonzero((residual > 0) & (residual <= q10) & (survival >= 0.9))) / bins,
        "mean_fill_rate": math.fsum(ratios) / bins,
    }


DEV_SUITE = "obp_stream_dev_24"
SELECT_SUITE = "obp_stream_select_24"
INDEPENDENT_SUITE = "obp_stream_independent_60"
STREAM_SUITES = (DEV_SUITE, SELECT_SUITE, INDEPENDENT_SUITE)
REGIMES = ("weibull_shape3", "bimodal_asymmetric", "triplet_hard", "uniform_wide")
_SUITE_SEEDS = {DEV_SUITE: 41001, SELECT_SUITE: 41002, INDEPENDENT_SUITE: 41003}


def _stream_weights(rng, regime, size, capacity):
    if regime == "weibull_shape3":
        weights = np.minimum(rng.weibull(3.0, size) * 0.43, 1.0)
    elif regime == "bimodal_asymmetric":
        weights = np.where(rng.random(size) < 0.64, rng.uniform(0.12, 0.34, size), rng.uniform(0.58, 0.92, size))
    elif regime == "triplet_hard":
        count = (size + 2) // 3
        first = rng.integers(math.ceil(0.18 * capacity), math.floor(0.27 * capacity) + 1, count)
        second = rng.integers(math.ceil(0.28 * capacity), math.floor(0.34 * capacity) + 1, count)
        triplets = np.column_stack((first, second, capacity - first - second)).ravel()
        return tuple(rng.permutation(triplets)[:size].tolist())
    else:
        weights = rng.uniform(0.01, 0.99, size)
    return tuple(np.clip(np.rint(weights * capacity), 1, capacity).astype(np.int64).tolist())


def load_obp_stream_suite(suite_id: str, *, allow_final_test: bool = False) -> dict[str, Any]:
    """Generate one versioned stream suite. The independent split requires opt-in."""
    if suite_id not in _SUITE_SEEDS:
        raise ValueError(f"unknown_obp_stream_suite:{suite_id}")
    independent = suite_id == INDEPENDENT_SUITE
    if independent and not allow_final_test:
        raise PermissionError(f"{suite_id} requires --allow-final-test")
    sizes = (500, 1000, 2000) if independent else (500, 1000)
    capacities = (100, 500, 2000, 10000) if independent else (100, 250, 1000)
    cells = list(product(REGIMES, sizes, capacities))
    if independent:
        cells.extend((regime, size, capacities[(i + j) % len(capacities)])
                     for i, regime in enumerate(REGIMES) for j, size in enumerate(sizes))
    instances = []
    for i, (regime, size, capacity) in enumerate(cells):
        rng = np.random.default_rng(np.random.SeedSequence([_SUITE_SEEDS[suite_id], i]))
        instances.append({
            "instance_id": f"{suite_id}/{i + 1:02d}", "size": size, "capacity": capacity,
            "obp_regime": regime, "items": _stream_weights(rng, regime, size, capacity),
        })
    split = "independent" if independent else ("select" if suite_id == SELECT_SUITE else "dev")
    return {"suite_id": suite_id, "split": split, "instances": instances}


def _register(action_space, runner, baseline):
    protocol = f"obp_{action_space}_dimless/v1"
    register_problem_adapter(ProblemRuntimeAdapter(
        problem_family="obp", protocol_id=protocol, objective_key="bins_used",
        prepare_inputs=_prepare_inputs, verify_solution=partial(_verify_for_runtime, action_space=action_space),
        failure_verification=_failure_verification, record_fields=_online_record,
    ))
    opening = (
        "The last candidate is the canonical empty bin (rem_norm=1, is_new_bin=1). "
        if action_space == OPEN_AWARE else
        "A new bin opens automatically only if no current bin fits. is_new_bin is always zero. "
    )
    register_template(TemplateSpec(
        template_id=TEMPLATE_IDS[action_space], template_version="v1", problem_family="obp",
        paradigm="sequential_construct", hook_name=_HOOK_SPEC.name, hook_signature=HOOK_ARGS,
        allowed_postprocess_modes=frozenset({"none"}), runner=runner, protocol_id=protocol, hook_specs=(_HOOK_SPEC,),
        default_task_description=(
            "Return one finite float64 priority per candidate. Highest wins and ties favor opening order. "
            + opening + "Previous assignments are final. All inputs are read-only float64 vectors. "
            "Survival, mean and population standard deviation include the current arrival. "
            "fill_frac_mean describes the opened bins before this assignment."
        ),
        default_template_program=baseline, default_baseline_hook_code=baseline,
        template_source_sha256=compute_template_source_sha256(
            runner, run_obp_quality, _candidate_features, _bucket, _observe_size, _count_above,
            _fits, _subtract_weight, _update_bounds, _stable_add, _volume_ceiling, _harmonic_scores,
        ),
    ))


_register(ANYFIT, run_obp_anyfit_dimless_v1, THEOREM_C_DEADZONE_ANYFIT_PROGRAM)
_register(OPEN_AWARE, run_obp_open_aware_dimless_v1, THEOREM_C_DEADZONE_OPEN_AWARE_PROGRAM)
