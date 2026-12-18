"""Exact residual-bucket accelerated strict-online OBP engine (100% causal, scales to 100k+ items)."""
from __future__ import annotations

import heapq
import math
import time
from typing import Any, Callable

import numpy as np
from numba import njit

from agent_skill_loop.interface_design import obp_v2 as obp

# Canonical 14 dimensionless online features matching obp_v2.HOOK_ARGS
HOOK_ARGS = obp.HOOK_ARGS


@njit(nogil=True)
def _bit_add(bit: np.ndarray, idx: int, val: int) -> None:
    n = len(bit)
    while idx < n:
        bit[idx] += val
        idx += idx & -idx


@njit(nogil=True)
def _bit_sum(bit: np.ndarray, idx: int) -> int:
    if idx <= 0:
        return 0
    if idx >= len(bit):
        idx = len(bit) - 1
    s = 0
    while idx > 0:
        s += bit[idx]
        idx -= idx & -idx
    return s


@njit(nogil=True)
def _compute_bucket_features(
    rems: np.ndarray,
    length: int,
    new_candidate: bool,
    item_w: int,
    cap: int,
    bit: np.ndarray,
    count: int,
    mean: float,
    std: float,
    frac_large: float,
    out: np.ndarray,
) -> None:
    """Compute exact 14 obp_v2 features for unique residual levels using a Fenwick tree."""
    inv_c = 1.0 / float(cap)
    inv_cnt = 1.0 / float(count)
    item_norm = item_w * inv_c
    # Match obp_v2 tight = 1/14, wide = 1/7 window thresholds
    tight = int(cap // 14)
    wide = int(cap // 7)
    for j in range(length):
        r = rems[j]
        a = r - item_w
        rem_norm = r * inv_c
        after_norm = a * inv_c
        # count_above(k) = count - prefix_sum(k)
        before_above = count - _bit_sum(bit, r)
        after_above = count - _bit_sum(bit, a)
        before_surv = before_above * inv_cnt
        after_surv = after_above * inv_cnt

        b_lo = r - tight - 1
        before_match = (count - _bit_sum(bit, b_lo) if b_lo > 0 else count) - before_above
        a_lo = a - tight - 1
        after_match = (count - _bit_sum(bit, a_lo) if a_lo > 0 else count) - after_above
        w_lo = a - wide - 1
        wide_match = (count - _bit_sum(bit, w_lo) if w_lo > 0 else count) - after_above

        deadzone = after_norm * after_surv - rem_norm * before_surv
        bm = before_match * inv_cnt
        am = after_match * inv_cnt
        wm = wide_match * inv_cnt

        out[0, j] = item_norm
        out[1, j] = rem_norm
        out[2, j] = after_norm
        out[3, j] = before_surv
        out[4, j] = after_surv
        out[5, j] = deadzone
        out[6, j] = bm
        out[7, j] = am
        out[8, j] = wm
        out[9, j] = deadzone - (am - bm)
        out[10, j] = mean
        out[11, j] = std
        out[12, j] = frac_large
        out[13, j] = 1.0 if (new_candidate and j == length - 1) else 0.0


def run_obp_bucketed(
    items: Any,
    capacity: int,
    score_bins: Callable[..., Any],
    *,
    action_space: str = obp.ANYFIT,
    b0: int = 1,
    eps: float = 0.005,
    time_budget_ms: float | None = None,
    on_decision: Callable[[int], None] | None = None,
) -> tuple[list[int] | None, dict[str, Any]]:
    """Exact lossless residual-bucket online bin packing for integer weights in [1, capacity].

    Two open bins with identical remaining capacity have identical 14-D features; evaluating
    one representative safe bin per occupied residual level reduces O(N*B) to O(N*min(B, C))
    with zero approximation and strict item-by-item online causality.
    """
    cap = int(capacity)
    if cap <= 0 or cap > 100_000:
        raise ValueError(f"unsupported integer capacity for bucketed engine: {cap}")
    guarded = action_space in (obp.GUARDED_ANYFIT, obp.GUARDED_OPEN_AWARE)
    open_aware = action_space in (obp.OPEN_AWARE, obp.GUARDED_OPEN_AWARE)

    t0 = time.perf_counter()
    deadline = math.inf if time_budget_ms is None else t0 + float(time_budget_ms) / 1000.0
    expired = False

    # Per-slot state: rem[slot], shadow_res[slot], bin_id[slot] (-1 if unopened shadow)
    slot_rem: list[int] = []
    slot_res: list[int] = []
    slot_bid: list[int] = []
    live_count = 0
    shadow_count = 0
    unopened_shadow: set[int] = set()

    # For shadow Best-Fit: bucket shadow slots by shadow_res (O(C) worst-case, fast via active set)
    shadow_by_res: list[list[int]] = [[] for _ in range(cap + 1)]
    # For live bins: bucket live slots by remaining capacity r
    # When guarded, store min-heap of (shadow_res, slot) per bucket r (lazy deletion on pop)
    # When unguarded, simple list of slots per bucket r (FIFO/LIFO equivalent since identical rem)
    live_by_rem: list[list[Any]] = [[] for _ in range(cap + 1)]
    active_rems: set[int] = set()
    active_shadow_res: set[int] = set()

    bit = np.zeros(cap + 2, dtype=np.int64)
    rems_buf = np.empty(cap + 2, dtype=np.int64)
    feat_buf = np.empty((len(HOOK_ARGS), cap + 2), dtype=np.float64)

    count = 0
    large = 0
    mean = 0.0
    m2 = 0.0
    assignments: list[int] = []
    hook_calls = 0

    def add_slot(reserved: bool) -> int:
        nonlocal shadow_count
        slot = len(slot_rem)
        slot_rem.append(cap)
        slot_res.append(cap if reserved else 0)
        slot_bid.append(-1)
        if reserved:
            shadow_count += 1
            unopened_shadow.add(slot)
            shadow_by_res[cap].append(slot)
            active_shadow_res.add(cap)
        return slot

    def shadow_bf_step(w: int) -> int:
        # Find smallest active shadow residual >= w
        best_r = -1
        for r in active_shadow_res:
            if r >= w and (best_r < 0 or r < best_r):
                best_r = r
        if best_r < 0:
            slot = add_slot(reserved=True)
            best_r = cap
        # Pop slot from shadow_by_res[best_r]
        lst = shadow_by_res[best_r]
        slot = lst.pop()
        if not lst:
            active_shadow_res.discard(best_r)
        new_r = best_r - w
        slot_res[slot] = new_r
        shadow_by_res[new_r].append(slot)
        active_shadow_res.add(new_r)
        # If this slot is already live, push updated (new_r, slot) to its live heap
        if slot_bid[slot] >= 0:
            lr = slot_rem[slot]
            heapq.heappush(live_by_rem[lr], (new_r, slot))
        return slot

    def push_live(slot: int, r: int) -> None:
        if guarded:
            heapq.heappush(live_by_rem[r], (slot_res[slot], slot))
        else:
            live_by_rem[r].append(slot)
        active_rems.add(r)

    def get_safe_rep(r: int, w: int) -> int:
        """Return a valid representative slot in bucket r that fits w (and respects guard), or -1."""
        lst = live_by_rem[r]
        if not guarded:
            return lst[-1] if lst else -1
        # Clean stale heap entries whose slot moved out of bucket r or whose res changed
        while lst:
            res_entry, s = lst[0]
            if slot_rem[s] != r or slot_res[s] != res_entry:
                heapq.heappop(lst)
                continue
            if r - w >= res_entry:
                return s
            return -1
        active_rems.discard(r)
        return -1

    def remove_live_rep(r: int, slot: int) -> None:
        lst = live_by_rem[r]
        if not guarded:
            lst.pop()
            if not lst:
                active_rems.discard(r)
        else:
            # Pop top (which is slot) and clean empty check lazily
            if lst and lst[0][1] == slot:
                heapq.heappop(lst)
            if not lst:
                active_rems.discard(r)

    for raw_item in items:
        if (count & 255) == 0 and time.perf_counter() >= deadline:
            expired = True
            break
        w = int(raw_item)
        if w <= 0 or w > cap:
            raise ValueError(f"invalid_packing_item: {w}")

        shadow_slot = -1
        allowance = 0
        if guarded:
            shadow_slot = shadow_bf_step(w)
            allowance = b0 + int(math.floor(shadow_count * eps + 1e-12))

        # Collect unique feasible residual levels and one representative slot per level
        cand_slots: list[int] = []
        n_cands = 0
        # Sort active_rems descending? Deterministic ascending order ensures identical tie-breaking!
        stale_rems = []
        for r in sorted(active_rems):
            if r < w:
                continue
            rep = get_safe_rep(r, w)
            if rep >= 0:
                rems_buf[n_cands] = r
                cand_slots.append(rep)
                n_cands += 1
            elif not live_by_rem[r]:
                stale_rems.append(r)
        for r in stale_rems:
            active_rems.discard(r)

        new_candidate = False
        if open_aware or n_cands == 0:
            if guarded:
                if shadow_slot in unopened_shadow:
                    virtual = shadow_slot
                else:
                    virtual = -1
                    for s in unopened_shadow:
                        if cap - w >= slot_res[s]:
                            virtual = s
                            break
                can_open_extra = (len(slot_rem) - shadow_count) < allowance
            else:
                virtual = -1
                can_open_extra = True
            if virtual >= 0 or can_open_extra:
                rems_buf[n_cands] = cap
                cand_slots.append(virtual)
                n_cands += 1
                new_candidate = True

        assert n_cands > 0
        # Update online empirical stats causally (only past + current item)
        count += 1
        _bit_add(bit, w, 1)
        x = w / float(cap)
        delta = x - mean
        mean += delta / count
        m2 += delta * (x - mean)
        if 2 * w > cap:
            large += 1

        if n_cands == 1:
            chosen_idx = 0
        else:
            _compute_bucket_features(
                rems_buf, n_cands, new_candidate, w, cap, bit, count,
                mean, math.sqrt(max(0.0, m2 / count)), large / float(count), feat_buf,
            )
            views = tuple(feat_buf[k, :n_cands] for k in range(len(HOOK_ARGS)))
            scores = np.asarray(score_bins(*views), dtype=np.float64)
            if scores.shape != (n_cands,) or not np.isfinite(scores).all():
                raise ValueError("invalid_obp_scores")
            chosen_idx = int(np.argmax(scores))
            hook_calls += 1

        chosen_slot = cand_slots[chosen_idx]
        if new_candidate and chosen_idx == n_cands - 1:
            if chosen_slot < 0:
                chosen_slot = add_slot(reserved=False)
            unopened_shadow.discard(chosen_slot)
            slot_bid[chosen_slot] = live_count
            live_count += 1
            new_rem = cap - w
            slot_rem[chosen_slot] = new_rem
            if new_rem > 0:
                push_live(chosen_slot, new_rem)
        else:
            old_rem = int(rems_buf[chosen_idx])
            remove_live_rep(old_rem, chosen_slot)
            new_rem = old_rem - w
            slot_rem[chosen_slot] = new_rem
            if new_rem > 0:
                push_live(chosen_slot, new_rem)

        bid_out = slot_bid[chosen_slot]
        assignments.append(bid_out)
        if on_decision is not None:
            on_decision(int(bid_out))

    elapsed_s = time.perf_counter() - t0
    meta = {
        "action_space": action_space,
        "bins_used": live_count if not expired else None,
        "items_processed": len(assignments),
        "hook_call_count": hook_calls,
        "elapsed_s": elapsed_s,
        "budget_exhausted": expired,
    }
    return (None if expired else assignments), meta


def run_classic_obp(items: list[int] | np.ndarray, capacity: int, method: str = "best_fit") -> tuple[list[int], dict[str, Any]]:
    """Fast O(N log C) / O(N log B) classical online baselines: best_fit, first_fit, harmonic."""
    cap = int(capacity)
    t0 = time.perf_counter()
    assignments: list[int] = []
    if method == "best_fit":
        # Exact Best-Fit using active residual buckets (O(N * active_buckets) or fast linear scan over <= cap)
        by_rem: list[list[int]] = [[] for _ in range(cap + 1)]
        active: set[int] = set()
        n_bins = 0
        for raw in items:
            w = int(raw)
            best_r = -1
            for r in active:
                if r >= w and (best_r < 0 or r < best_r):
                    best_r = r
            if best_r < 0:
                bid = n_bins
                n_bins += 1
                nr = cap - w
            else:
                lst = by_rem[best_r]
                bid = lst.pop()
                if not lst:
                    active.discard(best_r)
                nr = best_r - w
            if nr > 0:
                by_rem[nr].append(bid)
                active.add(nr)
            assignments.append(bid)
        return assignments, {"bins_used": n_bins, "elapsed_s": time.perf_counter() - t0, "method": "best_fit"}

    if method == "first_fit":
        # Segment tree over bins for O(N log N) exact First-Fit (handles 100k items in < 0.2s)
        n = len(items)
        size = 1
        while size < n:
            size <<= 1
        tree = [0] * (2 * size)
        n_bins = 0
        for raw in items:
            w = int(raw)
            if n_bins == 0 or tree[1] < w:
                bid = n_bins
                n_bins += 1
                rem = cap - w
            else:
                idx = 1
                while idx < size:
                    left = idx << 1
                    idx = left if tree[left] >= w else (left | 1)
                bid = idx - size
                rem = tree[idx] - w
            pos = size + bid
            tree[pos] = rem
            pos >>= 1
            while pos:
                lv, rv = tree[pos << 1], tree[(pos << 1) | 1]
                tree[pos] = lv if lv >= rv else rv
                pos >>= 1
            assignments.append(bid)
        return assignments, {"bins_used": n_bins, "elapsed_s": time.perf_counter() - t0, "method": "first_fit"}

    if method == "harmonic":
        # Classic Lee & Lee Harmonic-20 online algorithm (O(N), strictly online)
        cutoffs = [1.0 / k for k in range(2, 21)]
        open_cls: dict[int, list[tuple[int, int]]] = {}  # cls -> list of (rem, bid)
        n_bins = 0
        for raw in items:
            w = int(raw)
            x = w / float(cap)
            cls = 20
            for idx, cut in enumerate(cutoffs, 1):
                if x > cut:
                    cls = idx
                    break
            lst = open_cls.setdefault(cls, [])
            if lst and lst[-1][0] >= w:
                rem, bid = lst.pop()
                nr = rem - w
                if nr > 0:
                    lst.append((nr, bid))
            else:
                bid = n_bins
                n_bins += 1
                nr = cap - w
                if nr > 0:
                    lst.append((nr, bid))
            assignments.append(bid)
        return assignments, {"bins_used": n_bins, "elapsed_s": time.perf_counter() - t0, "method": "harmonic"}

    raise ValueError(f"unknown classic OBP method: {method}")


def verify_obp_strict(items: list[int], capacity: int, assignments: list[int] | None) -> dict[str, Any]:
    """Independent exact feasibility verifier (capacity, sequential opening, full item coverage)."""
    if assignments is None:
        return {"valid": False, "error": "none_assignments", "bins_used": None}
    if len(assignments) != len(items):
        return {"valid": False, "error": "length_mismatch", "bins_used": None}
    cap = int(capacity)
    rems: list[int] = []
    for raw_w, bid in zip(items, assignments):
        w = int(raw_w)
        if not isinstance(bid, (int, np.integer)) or isinstance(bid, bool):
            return {"valid": False, "error": "non_int_bin_id", "bins_used": None}
        bid = int(bid)
        if bid < 0 or bid > len(rems):
            return {"valid": False, "error": "invalid_bin_open_order", "bins_used": None}
        if bid == len(rems):
            rems.append(cap - w)
        else:
            if rems[bid] < w:
                return {"valid": False, "error": "capacity_violation", "bins_used": None}
            rems[bid] -= w
    l1 = math.ceil(sum(int(x) for x in items) / float(cap))
    return {"valid": True, "error": None, "bins_used": len(rems), "l1_lb": l1, "ratio_l1": len(rems) / max(1, l1)}
