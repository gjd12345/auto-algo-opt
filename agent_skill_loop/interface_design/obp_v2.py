"""Strictly online complementary matching and shadow Best-Fit reservations.

Feasibility uses exact dyadic integers for binary64 inputs (and exact integers
for integral inputs). Normalized keys are rounded once, directly from the
exact ratio. Proportional inputs therefore produce identical feature bits and
decisions whenever the rescaled inputs are represented exactly.
"""
from __future__ import annotations

import math
import time
from fractions import Fraction
from functools import partial
from heapq import heappop, heappush
from itertools import product
from numbers import Integral

import numpy as np
from numba import njit

from .contracts import HookSpec, sha256_text
from .obp_quality import (
    CLASSIC_HARMONIC_ONLINE_PROGRAM, INDEPENDENT_SUITE, _HARMONIC_CUTOFFS,
    _bucket, _count_above, _observe_size, _stream_weights, load_obp_stream_suite,
)
from .packing_adapters import _failure_verification, _online_record, _prepare_inputs
from .runtime import ProblemRuntimeAdapter, compile_hook_function, register_problem_adapter
from .templates import TemplateSpec, compute_template_source_sha256, register_template

ANYFIT = "anyfit"
OPEN_AWARE = "open_aware"
GUARDED_ANYFIT = "guarded_anyfit"
GUARDED_OPEN_AWARE = "guarded_open_aware"
NATIVE_RAW = "obp_native_raw"
TEMPLATE_IDS = {
    ANYFIT: "obp_anyfit_dimless", OPEN_AWARE: "obp_open_aware_dimless",
    GUARDED_ANYFIT: "obp_guarded_anyfit_dimless",
    GUARDED_OPEN_AWARE: "obp_guarded_open_aware_dimless",
    NATIVE_RAW: NATIVE_RAW,
}
TEMPLATE_VERSIONS = {space: ("v1" if space == NATIVE_RAW else "v2") for space in TEMPLATE_IDS}
HOOK_ARGS = (
    "item_norm", "rem_norm", "after_norm", "surv_before", "surv_after",
    "delta_deadzone", "match_tight_before", "match_tight_after", "match_wide_after",
    "delta_comp_pot", "mean_seen", "std_seen", "frac_large_seen", "is_new_bin",
)
NATIVE_HOOK_ARGS = ("item_raw", "rem_raw", "cap_raw")
_KEY_SCALE = 10**14  # Same key domain as the existing compressed radix tree.

_HEADER = f"def score_bins({', '.join(HOOK_ARGS)}):\n    return "
_NATIVE_BASELINE = f"def score_bins({', '.join(NATIVE_HOOK_ARGS)}):\n    return -rem_raw\n"
_AF_PROGRAM = _HEADER + "-delta_comp_pot\n"
_OA_PROGRAM = _HEADER + "-delta_comp_pot - 0.35 * is_new_bin\n"


def compile_obp_v2_program(source, *, action_space=ANYFIT):
    if action_space not in TEMPLATE_IDS:
        raise ValueError(f"unknown_obp_action_space:{action_space}")
    args = NATIVE_HOOK_ARGS if action_space == NATIVE_RAW else HOOK_ARGS
    return compile_hook_function(source, hook_name="score_bins", expected_args=args)


THEOREM_C2_ANALYTICAL_AF = compile_obp_v2_program(_AF_PROGRAM)
THEOREM_C2_GUARDED_OA = compile_obp_v2_program(_OA_PROGRAM, action_space=GUARDED_OPEN_AWARE)
SURVIVAL_ONLY_AF = compile_obp_v2_program(_HEADER + "-delta_deadzone\n")


def CLASSIC_BEST_FIT_V2(*features):
    """The runner uses exact residual ordering for this baseline."""
    return -features[1]


def CLASSIC_FIRST_FIT_V2(*features):
    return -np.arange(len(features[1]), dtype=np.float64)


def _dyadic(value):
    if isinstance(value, (bool, np.bool_)):
        raise ValueError("invalid_packing_number")
    if isinstance(value, Integral):
        return int(value), 1
    return float(value).as_integer_ratio()


def _key(value, capacity):
    quotient, remainder = divmod(int(value) * _KEY_SCALE, capacity)
    return quotient + int(2 * remainder > capacity or (2 * remainder == capacity and quotient % 2))


@njit(nogil=True)
def _best_fit(units, slots, count, weight, column):
    chosen = -1
    for i in range(count):
        residual = units[slots[i], column]
        if residual >= weight and (chosen < 0 or residual < units[slots[chosen], column]):
            chosen = i
    return chosen


@njit(nogil=True)
def _collect(units, live_slots, live_count, weight, candidates):
    length = 0
    for i in range(live_count):
        slot = live_slots[i]
        if units[slot, 0] - weight >= units[slot, 1]:
            candidates[length] = slot
            length += 1
    return length


@njit(nogil=True)
def _keys_int64(units, candidates, length, weight, capacity, keys):
    # Multiply by 10**14 in seven base-100 divisions with no overflow.
    for j in range(length):
        residual = units[candidates[j], 0]
        for row in range(2):
            remainder = residual - row * weight
            quotient = 0
            for _ in range(7):
                remainder *= 100
                quotient = quotient * 100 + remainder // capacity
                remainder %= capacity
            keys[row, j] = quotient + (2 * remainder > capacity or
                                       (2 * remainder == capacity and quotient % 2 == 1))


@njit(nogil=True)
def _features(keys, length, new_candidate, item_key, roots, tails, nodes,
              count, mean, std, fraction_large, output):
    tight = _KEY_SCALE // 14
    wide = _KEY_SCALE // 7
    for j in range(length):
        before_key, after_key = keys[0, j], keys[1, j]
        rem, after = before_key / _KEY_SCALE, after_key / _KEY_SCALE
        before_count = _count_above(before_key, roots, tails, nodes)
        after_count = _count_above(after_key, roots, tails, nodes)
        before_surv, after_surv = before_count / count, after_count / count
        before_match = (_count_above(before_key - tight - 1, roots, tails, nodes)
                        if before_key > tight else count) - before_count
        after_match = (_count_above(after_key - tight - 1, roots, tails, nodes)
                       if after_key > tight else count) - after_count
        wide_match = (_count_above(after_key - wide - 1, roots, tails, nodes)
                      if after_key > wide else count) - after_count
        deadzone = after * after_surv - rem * before_surv
        output[0, j] = item_key / _KEY_SCALE
        output[1, j] = rem
        output[2, j] = after
        output[3, j] = before_surv
        output[4, j] = after_surv
        output[5, j] = deadzone
        output[6, j] = before_match / count
        output[7, j] = after_match / count
        output[8, j] = wide_match / count
        output[9, j] = deadzone - (after_match - before_match) / count
        output[10, j] = mean
        output[11, j] = std
        output[12, j] = fraction_large
        output[13, j] = 1.0 if new_candidate and j == length - 1 else 0.0


class _Bins:
    """Rows hold live residuals and the unique reservation for that slot."""

    def __init__(self, capacity):
        self.capacity, self.denominator = _dyadic(capacity)
        self.units = np.zeros((32, 2), dtype=np.int64 if self.capacity.bit_length() <= 63 else object)
        self.used = 0
        self.live = []
        self.shadow = []
        self.unopened = {}
        self.bin_ids = []

    def weight(self, value):
        weight, denominator = _dyadic(value)
        if not 0 < weight or weight * self.denominator > self.capacity * denominator:
            raise ValueError("invalid_packing_item")
        if denominator > self.denominator:
            factor = denominator // self.denominator
            self.capacity *= factor
            if self.capacity.bit_length() > 63 and self.units.dtype != object:
                self.units = self.units.astype(object)
            self.units[:self.used] *= factor
            self.denominator = denominator
        return weight * (self.denominator // denominator)

    def add_slot(self, reserved=False):
        slot = self.used
        if slot == len(self.units):
            self.units = np.resize(self.units, (2 * slot, 2))
        self.units[slot] = self.capacity, self.capacity if reserved else 0
        self.bin_ids.append(-1)
        self.used += 1
        if reserved:
            self.shadow.append(slot)
            self.unopened[slot] = None
        return slot

    def shadow_step(self, weight):
        best_fit = _best_fit.py_func if self.units.dtype == object else _best_fit
        slots = np.asarray(self.shadow, dtype=np.int64)
        index = best_fit(self.units, slots, len(slots), weight, 1)
        slot = self.add_slot(reserved=True) if index < 0 else self.shadow[index]
        self.units[slot, 1] -= weight
        return slot

    def place(self, slot, weight):
        if self.bin_ids[slot] < 0:
            self.bin_ids[slot] = len(self.live)
            self.live.append(slot)
            self.unopened.pop(slot, None)
        self.units[slot, 0] -= weight
        return self.bin_ids[slot]


def _checked_scores(scores, length, *, native):
    values = np.asarray(scores)
    dtype_ok = values.dtype.kind in "iuf" if native else values.dtype == np.float64
    if values.shape != (length,) or not dtype_ok or not np.isfinite(values).all():
        raise ValueError(f"invalid_obp_scores:expected_finite_vector_of_length_{length}")
    return values


def run_obp_v2(items, capacity, score_bins=CLASSIC_BEST_FIT_V2, *, action_space=ANYFIT,
               b0=1, eps=0.005, capture_merge_sequence=False, postprocess_mode="none",
               time_budget_ms=None, template_options=None):
    """Commit each arrival before requesting its successor.

    Shadow bins get a unique slot immediately and a physical ID on first use.
    The shadow's selected slot always fits after reducing its reservation by
    the arrival. Using another slot is safe exactly when its remaining
    capacity still covers its reservation. An extra slot consumes allowance.
    Guarded Any-Fit opens only if no safe live candidate exists.
    """
    if action_space not in TEMPLATE_IDS:
        raise ValueError(f"unknown_obp_action_space:{action_space}")
    if postprocess_mode != "none" or template_options:
        raise ValueError("unsupported_obp_template_options")
    if not math.isfinite(capacity) or capacity <= 0:
        raise ValueError("invalid_packing_capacity")
    if time_budget_ms is not None and (not math.isfinite(time_budget_ms) or time_budget_ms < 0):
        raise ValueError("invalid_time_budget_ms")
    guarded = action_space in (GUARDED_ANYFIT, GUARDED_OPEN_AWARE)
    open_aware = action_space in (OPEN_AWARE, GUARDED_OPEN_AWARE)
    native = action_space == NATIVE_RAW
    best_fit = score_bins is CLASSIC_BEST_FIT_V2
    first_fit = score_bins is CLASSIC_FIRST_FIT_V2
    harmonic = score_bins is CLASSIC_HARMONIC_ONLINE_PROGRAM
    observe = not (native or best_fit or first_fit or harmonic)
    if native and (best_fit or first_fit or harmonic):
        raise ValueError("native_obp_requires_raw_hook")
    classes = {}
    if guarded:
        if isinstance(b0, bool) or not isinstance(b0, Integral) or b0 < 0:
            raise ValueError("invalid_shadow_allowance")
        rate = Fraction(str(eps))
        if rate < 0:
            raise ValueError("invalid_shadow_allowance")
    bins = _Bins(capacity)
    assignments, opens, shadow_slots, placed_slots, bf_prefix, allowances = [], [], [], [], [], []
    hook_calls, hook_seconds = 0, 0.0
    deadline = math.inf if time_budget_ms is None else time.perf_counter() + time_budget_ms / 1000
    expired = False
    if observe:
        roots = np.full(100, -1, dtype=np.int64)
        histogram = np.zeros(100, dtype=np.int64)
        tails = np.zeros(100, dtype=np.int64)
        nodes = np.zeros((128, 5), dtype=np.int64)
        used = large = 0
        mean = m2 = 0.0
    for arrival in items:
        if time.perf_counter() >= deadline:
            expired = True
            break
        weight = bins.weight(arrival)
        limit = bins.capacity
        shadow_slot, allowance = -1, 0
        if guarded:
            shadow_slot = bins.shadow_step(weight)
            allowance = b0 + len(bins.shadow) * rate.numerator // rate.denominator

        live = np.asarray(bins.live, dtype=np.int64)
        candidates = np.empty(len(live) + 1, dtype=np.int64)
        collect = _collect.py_func if bins.units.dtype == object else _collect
        length = collect(bins.units, live, len(live), weight, candidates)
        new_candidate = False
        if open_aware or not length:
            if guarded:
                # The shadow slot has first claim if it is still virtual.
                virtual = shadow_slot if shadow_slot in bins.unopened else next(
                    (slot for slot in bins.unopened if limit - weight >= bins.units[slot, 1]), -1,
                )
                can_open_extra = bins.used - len(bins.shadow) < allowance
            else:
                virtual, can_open_extra = -1, True
            if virtual >= 0 or can_open_extra:
                candidates[length] = virtual
                length += 1
                new_candidate = True
        # A feasible mapped shadow slot is either live or the virtual candidate.
        assert length
        index = 0
        if observe:
            item_key = _key(weight, limit)
            if used + 2 > len(nodes):
                grown = np.zeros((2 * len(nodes), 5), dtype=np.int64)
                grown[:used] = nodes[:used]
                nodes = grown
            used = _observe_size(item_key, roots, histogram, tails, nodes, used)
            count = len(assignments) + 1
            x = item_key / _KEY_SCALE
            delta = x - mean
            mean += delta / count
            m2 += delta * (x - mean)
            large += 2 * weight > limit
            keys = np.empty((2, length), dtype=np.int64)
            live_length = length - new_candidate
            if limit <= np.iinfo(np.int64).max // 100 and bins.units.dtype != object:
                _keys_int64(bins.units, candidates, live_length, weight, limit, keys)
            else:
                for j in range(live_length):
                    rem = bins.units[candidates[j], 0]
                    keys[:, j] = _key(rem, limit), _key(rem - weight, limit)
            if new_candidate:
                keys[:, -1] = _KEY_SCALE, _key(limit - weight, limit)
            features = np.empty((len(HOOK_ARGS), length), dtype=np.float64)
            _features(keys, length, new_candidate, item_key, roots, tails, nodes, count,
                      mean, math.sqrt(max(0.0, m2 / count)), large / count, features)
            immutable = np.frombuffer(features.tobytes(), dtype=np.float64).reshape(features.shape)
            started = time.perf_counter()
            scores = _checked_scores(score_bins(*immutable), length, native=False)
            index = int(np.argmax(scores))
            hook_seconds += time.perf_counter() - started
            hook_calls += 1
        elif harmonic:
            x = _key(weight, limit) / _KEY_SCALE
            item_class = 20 - sum(x > cutoff for cutoff in _HARMONIC_CUTOFFS)
            classes_now = np.array([classes.get(slot, 0) for slot in candidates[:length]])
            is_new = np.zeros(length, dtype=np.float64)
            if new_candidate:
                is_new[-1] = 1.0
            residuals = np.array([
                1.0 if new else _key(bins.units[slot, 0], limit) / _KEY_SCALE
                for new, slot in zip(is_new, candidates[:length])
            ])
            index = int(np.argmax(score_bins(item_class, classes_now, residuals, is_new)))
        elif native and not new_candidate:
            raw = np.fromiter((int(bins.units[slot, 0]) / bins.denominator for slot in candidates[:length]),
                              count=length, dtype=np.float64)
            immutable = np.frombuffer(raw.tobytes(), dtype=np.float64)
            started = time.perf_counter()
            scores = _checked_scores(score_bins(float(arrival), immutable, float(capacity)), length, native=True)
            index = int(np.argmax(scores))
            hook_seconds += time.perf_counter() - started
            hook_calls += 1
        elif best_fit:
            existing = length - new_candidate
            if existing:
                index = min(range(existing), key=lambda j: bins.units[candidates[j], 0])

        if time.perf_counter() >= deadline:
            expired = True
            break
        slot = int(candidates[index])
        if slot < 0:
            slot = bins.add_slot()
        opened = bins.bin_ids[slot] < 0
        if harmonic:
            classes[slot] = item_class if opened or classes[slot] == item_class else 0
        assignments.append(bins.place(slot, weight))
        if capture_merge_sequence:
            opens.append(opened)
            if guarded:
                shadow_slots.append(shadow_slot)
                placed_slots.append(slot)
                bf_prefix.append(len(bins.shadow))
                allowances.append(allowance)

    if not assignments and not expired:
        raise ValueError("invalid_packing_items")
    meta = dict(action_space=action_space, budget_exhausted=expired,
                stop_reason="solve_deadline" if expired else "completed",
                hook_call_count=hook_calls, hook_ms=1000 * hook_seconds)
    if capture_merge_sequence:
        meta.update(decision_trace=assignments, bin_open_trace=opens)
        if guarded:
            meta.update(shadow_slot_trace=shadow_slots, placement_slot_trace=placed_slots,
                        shadow_bf_prefix=bf_prefix, allowance_prefix=allowances)
    return (None if expired else assignments), meta


def run_obp_native_raw(items, capacity, score_bins, **kwargs):
    return run_obp_v2(items, capacity, score_bins, action_space=NATIVE_RAW, **kwargs)


def verify_obp_v2(items, capacity, assignments, *, action_space=ANYFIT):
    """Independently replay exact loads and the unguarded Any-Fit opening rule."""
    if action_space not in TEMPLATE_IDS:
        raise ValueError(f"unknown_obp_action_space:{action_space}")
    started = time.perf_counter()
    remaining = []
    fit_heap = []
    anyfit = action_space in (ANYFIT, NATIVE_RAW)
    limit = Fraction(*_dyadic(capacity))
    error = None
    if assignments is None:
        error = "time_budget_exceeded"
    elif len(items) != len(assignments) or not len(assignments):
        error = "item_count_mismatch"
    else:
        for item, bin_id in zip(items, assignments):
            weight = Fraction(*_dyadic(item))
            if not 0 < weight <= limit:
                error = "invalid_packing_item"
            elif isinstance(bin_id, (bool, np.bool_)) or not isinstance(bin_id, Integral) or not 0 <= bin_id <= len(remaining):
                error = "invalid_bin_open_order"
            elif bin_id == len(remaining):
                while fit_heap and -fit_heap[0][0] != remaining[fit_heap[0][1]]:
                    heappop(fit_heap)
                if fit_heap and -fit_heap[0][0] >= weight:
                    error = "unnecessary_bin_open"
                else:
                    remaining.append(limit - weight)
            elif remaining[bin_id] < weight:
                error = "bin_capacity_violation"
            else:
                remaining[bin_id] -= weight
            if error:
                break
            if anyfit:
                heappush(fit_heap, (-remaining[bin_id], bin_id))
    return dict(valid=error is None, error_code=error, error_detail=None,
                bins_used=None if error else len(remaining), verify_ms=1000 * (time.perf_counter() - started))


DEV_SUITE = "obp_v2_dev_32"
SELECT_SUITE = "obp_v2_select_32"
REGIMES = ("bimodal_asymmetric", "triplet_hard", "uniform_wide", "weibull_multi_shape")
_SUITE_CONFIG = {
    DEV_SUITE: ("dev", 42001, (100, 150, 500, 1000)),
    SELECT_SUITE: ("select", 42002, (125, 200, 750, 1250)),
}


def load_obp_v2_stream_suite(suite_id, *, allow_final_test=False):
    if suite_id == INDEPENDENT_SUITE:
        return load_obp_stream_suite(suite_id, allow_final_test=allow_final_test)
    if suite_id not in _SUITE_CONFIG:
        raise ValueError(f"unknown_obp_v2_suite:{suite_id}")
    split, seed, capacities = _SUITE_CONFIG[suite_id]
    instances = []
    for i, (regime, size, capacity) in enumerate(product(REGIMES, (500, 1000), capacities)):
        rng = np.random.default_rng(np.random.SeedSequence([seed, i]))
        record = dict(instance_id=f"{suite_id}/{i + 1:02d}", size=size, capacity=capacity, obp_regime=regime)
        if regime == "weibull_multi_shape":
            shape = (1.5, 2.0, 3.0, 5.0)[(i % 4 + (size == 1000)) % 4]
            weights = rng.weibull(shape, size) * 0.43
            record.update(weibull_shape=shape, items=tuple(np.clip(np.rint(weights * capacity), 1, capacity).astype(np.int64).tolist()))
        else:
            record["items"] = _stream_weights(rng, regime, size, capacity)
        instances.append(record)
    return dict(suite_id=suite_id, split=split, instances=instances)


def _verify_runtime(_instance, assignments, original, *, action_space, **_options):
    return verify_obp_v2(original["items"], original["capacity"], assignments, action_space=action_space)


def _register_templates():
    deps = (_Bins, _dyadic, _key, _keys_int64, _best_fit, _collect, _checked_scores)
    native_hash = compute_template_source_sha256(run_obp_native_raw, run_obp_v2, *deps)
    dimless_hash = compute_template_source_sha256(
        run_obp_v2, *deps, _features, _bucket, _observe_size, _count_above,
    )
    for action_space, template_id in TEMPLATE_IDS.items():
        version = TEMPLATE_VERSIONS[action_space]
        protocol = f"{template_id}/{version}"
        native = action_space == NATIVE_RAW
        args = NATIVE_HOOK_ARGS if native else HOOK_ARGS
        baseline = _NATIVE_BASELINE if native else (_OA_PROGRAM if action_space.endswith(OPEN_AWARE) else _AF_PROGRAM)
        task = (
            "Score feasible existing bins using the arriving raw weight, raw remaining capacities, "
            "and raw bin capacity. Raw remaining capacities are a read-only float64 vector. "
            "A bin opens automatically when no existing bin fits."
            if native else
            "Score the candidates using read-only dimensionless float64 vectors. The empirical "
            "arrival distribution includes the current item. The tight and wide match windows "
            "extend 1/14 and 1/7 below the residual, respectively. Open-aware modes can score "
            "one new bin candidate. Guarded modes enforce all shadow reservations."
        )
        register_problem_adapter(ProblemRuntimeAdapter(
            problem_family="obp", protocol_id=protocol, objective_key="bins_used",
            prepare_inputs=_prepare_inputs, verify_solution=partial(_verify_runtime, action_space=action_space),
            failure_verification=_failure_verification, record_fields=_online_record,
        ))
        register_template(TemplateSpec(
            template_id=template_id, template_version=version, problem_family="obp",
            paradigm="sequential_construct", hook_name="score_bins", hook_signature=args,
            allowed_postprocess_modes=frozenset({"none"}), protocol_id=protocol,
            runner=run_obp_native_raw if native else partial(run_obp_v2, action_space=action_space),
            hook_specs=(HookSpec("score_bins", args, output_shape_arg=args[1]),),
            default_task_description=task + " Return one finite score per bin. Ties prefer opening order.",
            default_template_program=baseline, default_baseline_hook_code=baseline,
            template_source_sha256=sha256_text(protocol + (native_hash if native else dimless_hash)),
        ))


_register_templates()
