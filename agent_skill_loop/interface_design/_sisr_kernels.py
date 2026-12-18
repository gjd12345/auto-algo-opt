"""Deterministic local search for symmetric CVRP distance matrices."""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from math import fsum

import numpy as np

try:
    from numba import njit
    from numba.extending import register_jitable
except ImportError:
    njit = None

    def register_jitable(function):
        return function


_RELOCATE_AB = 1
_RELOCATE_BA = 2
_SWAP = 3
_TAILS = 4
_REVERSED_TAILS = 5
_SWAP_STAR = 6


def build_neighbors(dmat: np.ndarray) -> np.ndarray:
    """Return stable nearest customer IDs, with a zero-filled depot row."""
    n = len(dmat) - 1
    count = max(0, min(24, n - 1))
    neighbors = np.zeros((n + 1, count), dtype=np.int32)
    if count:
        customer_distances = np.array(dmat[1:, 1:], dtype=np.float64, copy=True)
        np.fill_diagonal(customer_distances, np.inf)
        # A fixed distance grid makes near-ties order consistently under scaling.
        scale = float(np.max(dmat))
        if scale > 0:
            customer_distances /= scale
            np.round(customer_distances, decimals=13, out=customer_distances)
        neighbors[1:] = np.argsort(customer_distances, axis=1, kind="stable")[:, :count] + 1
    return neighbors


@register_jitable
def _node(flat, base, size, index):
    if 0 <= index < size:
        return flat[base + index]
    return 0


@register_jitable
def _reverse(flat, left, right):
    while left < right:
        flat[left], flat[right] = flat[right], flat[left]
        left += 1
        right -= 1


@register_jitable
def _intra(flat, base, size, d, tolerance):
    while True:
        best, length, start, stop = 0.0, 0, -1, -1
        for i in range(size - 1):
            prev = _node(flat, base, size, i - 1)
            first = flat[base + i]
            for j in range(i + 1, size):
                last = flat[base + j]
                nxt = _node(flat, base, size, j + 1)
                delta = d[prev, last] + d[first, nxt] - d[prev, first] - d[last, nxt]
                if delta < best - tolerance:
                    best, length, start, stop = delta, 0, i, j
        for chain in range(1, min(2, size - 1) + 1):
            for i in range(size - chain + 1):
                end = i + chain
                prev = _node(flat, base, size, i - 1)
                nxt = _node(flat, base, size, end)
                first, last = flat[base + i], flat[base + end - 1]
                remove = d[prev, nxt] - d[prev, first] - d[last, nxt]
                for p in range(size + 1):
                    if i <= p <= end:
                        continue
                    left = _node(flat, base, size, p - 1)
                    right = _node(flat, base, size, p)
                    delta = remove + d[left, first] + d[last, right] - d[left, right]
                    if delta < best - tolerance:
                        best, length, start, stop = delta, chain, i, p
        if start < 0:
            return
        if length == 0:
            _reverse(flat, base + start, base + stop)
            continue
        first, last = flat[base + start], flat[base + start + length - 1]
        if stop < start:
            for p in range(start - 1, stop - 1, -1):
                flat[base + p + length] = flat[base + p]
        else:
            for p in range(start + length, stop):
                flat[base + p - length] = flat[base + p]
            stop -= length
        flat[base + stop] = first
        flat[base + stop + length - 1] = last


@register_jitable
def _remove(flat, base, size, index):
    for p in range(index + 1, size):
        flat[base + p - 1] = flat[base + p]


@register_jitable
def _insert(flat, base, size, index, node):
    for p in range(size, index, -1):
        flat[base + p] = flat[base + p - 1]
    flat[base + index] = node


@register_jitable
def _removal_data(flat, base, size, d, demands, savings, prefix):
    prefix[0] = 0.0
    for i in range(size):
        u = flat[base + i]
        prev = _node(flat, base, size, i - 1)
        nxt = _node(flat, base, size, i + 1)
        savings[i] = d[prev, u] + d[u, nxt] - d[prev, nxt]
        prefix[i + 1] = prefix[i] + demands[u]


@register_jitable
def _scan_relocate(flat, source, ns, target, nt, target_load, d, demands,
                   capacity, savings, best, tolerance):
    from_pos, to_pos = -1, -1
    for i in range(ns):
        u = flat[source + i]
        if target_load + demands[u] > capacity:
            continue
        left = 0
        for p in range(nt + 1):
            right = _node(flat, target, nt, p)
            delta = d[left, u] + d[u, right] - d[left, right] - savings[i]
            if delta < best - tolerance:
                best, from_pos, to_pos = delta, i, p
            left = right
    return best, from_pos, to_pos


@register_jitable
def _top_insertions(flat, base, size, u, d, positions, deltas, offset, tolerance):
    for slot in range(offset, offset + 3):
        positions[slot] = -1
        deltas[slot] = np.inf
    left = 0
    for p in range(size + 1):
        right = _node(flat, base, size, p)
        delta = d[left, u] + d[u, right] - d[left, right]
        for rank in range(3):
            slot = offset + rank
            if delta < deltas[slot] - tolerance:
                for back in range(offset + 2, slot, -1):
                    positions[back] = positions[back - 1]
                    deltas[back] = deltas[back - 1]
                positions[slot], deltas[slot] = p, delta
                break
        left = right


@register_jitable
def _insertion_after_remove(positions, deltas, offset, removed, left, u, right, d, tolerance):
    # Removing a node deletes two edges. A top-three old insertion survives
    # whenever any old edge survives, and the merged edge is the only new one.
    best = d[left, u] + d[u, right] - d[left, right]
    best_pos = removed
    for slot in range(offset, offset + 3):
        pos = positions[slot]
        if pos < 0 or pos == removed or pos == removed + 1:
            continue
        if pos > removed:
            pos -= 1
        delta = deltas[slot]
        if delta < best - tolerance or (abs(delta - best) <= tolerance and pos < best_pos):
            best, best_pos = delta, pos
        break
    return best, best_pos


@register_jitable
def _best_pair(flat, a, na, b, nb, d, demands, capacity, exact_k, tolerance,
               savings_a, savings_b, prefix_a, prefix_b, positions, deltas):
    _removal_data(flat, a, na, d, demands, savings_a, prefix_a)
    _removal_data(flat, b, nb, d, demands, savings_b, prefix_b)
    load_a, load_b = prefix_a[na], prefix_b[nb]
    best, kind, cut_a, cut_b = 0.0, 0, -1, -1
    if na > 1 or not exact_k:
        best, i, j = _scan_relocate(flat, a, na, b, nb, load_b, d, demands,
                                    capacity, savings_a, best, tolerance)
        if i >= 0:
            kind, cut_a, cut_b = _RELOCATE_AB, i, j
    if nb > 1 or not exact_k:
        best, j, i = _scan_relocate(flat, b, nb, a, na, load_a, d, demands,
                                    capacity, savings_b, best, tolerance)
        if j >= 0:
            kind, cut_a, cut_b = _RELOCATE_BA, i, j
    # Direct swaps are also the inexpensive first pass over Swap* feasibility.
    swap_feasible = False
    for i in range(na):
        u = flat[a + i]
        pa, sa = _node(flat, a, na, i - 1), _node(flat, a, na, i + 1)
        for j in range(nb):
            v = flat[b + j]
            difference = demands[v] - demands[u]
            if load_a + difference > capacity or load_b - difference > capacity:
                continue
            swap_feasible = True
            pb, sb = _node(flat, b, nb, j - 1), _node(flat, b, nb, j + 1)
            delta = (d[pa, v] + d[v, sa] - d[pa, sa] - savings_a[i]
                     + d[pb, u] + d[u, sb] - d[pb, sb] - savings_b[j])
            if delta < best - tolerance:
                best, kind, cut_a, cut_b = delta, _SWAP, i, j
    for i in range(na + 1):
        pa, sa = _node(flat, a, na, i - 1), _node(flat, a, na, i)
        head_a, tail_a = prefix_a[i], load_a - prefix_a[i]
        for j in range(nb + 1):
            pb, sb = _node(flat, b, nb, j - 1), _node(flat, b, nb, j)
            head_b, tail_b = prefix_b[j], load_b - prefix_b[j]
            removed = d[pa, sa] + d[pb, sb]
            if (head_a + tail_b <= capacity and head_b + tail_a <= capacity
                    and (not exact_k or (i + nb - j > 0 and j + na - i > 0))):
                delta = d[pa, sb] + d[pb, sa] - removed
                if delta < best - tolerance:
                    best, kind, cut_a, cut_b = delta, _TAILS, i, j
            if (head_a + head_b <= capacity and tail_a + tail_b <= capacity
                    and (not exact_k or (i + j > 0 and na + nb - i - j > 0))):
                delta = d[pa, pb] + d[sa, sb] - removed
                if delta < best - tolerance:
                    best, kind, cut_a, cut_b = delta, _REVERSED_TAILS, i, j
    if kind or not swap_feasible:
        return kind, cut_a, cut_b, -1, -1

    for i in range(na):
        _top_insertions(flat, b, nb, flat[a + i], d, positions, deltas, 3 * i, tolerance)
    offset_b = 3 * na
    for j in range(nb):
        _top_insertions(flat, a, na, flat[b + j], d, positions, deltas, offset_b + 3 * j, tolerance)
    insert_a, insert_b = -1, -1
    for i in range(na):
        u = flat[a + i]
        pa, sa = _node(flat, a, na, i - 1), _node(flat, a, na, i + 1)
        for j in range(nb):
            v = flat[b + j]
            difference = demands[v] - demands[u]
            if load_a + difference > capacity or load_b - difference > capacity:
                continue
            offset_a, offset_v = 3 * i, offset_b + 3 * j
            savings = savings_a[i] + savings_b[j]
            # Old best edges give a bound for the surviving candidates. The
            # merged edge also needs consideration on non-metric distances.
            pb, sb = _node(flat, b, nb, j - 1), _node(flat, b, nb, j + 1)
            lower_a = min(deltas[offset_v], d[pa, v] + d[v, sa] - d[pa, sa])
            lower_b = min(deltas[offset_a], d[pb, u] + d[u, sb] - d[pb, sb])
            if lower_a + lower_b - savings >= best - tolerance:
                continue
            delta_a, pos_a = _insertion_after_remove(positions, deltas, offset_v, i, pa, v, sa, d, tolerance)
            delta_b, pos_b = _insertion_after_remove(positions, deltas, offset_a, j, pb, u, sb, d, tolerance)
            delta = delta_a + delta_b - savings
            if delta < best - tolerance:
                best, kind, cut_a, cut_b = delta, _SWAP_STAR, i, j
                insert_a, insert_b = pos_a, pos_b
    return kind, cut_a, cut_b, insert_a, insert_b


@register_jitable
def _apply_pair(flat, a, na, b, nb, move, scratch):
    kind, i, j, pos_a, pos_b = move
    if kind == _RELOCATE_AB:
        _insert(flat, b, nb, j, flat[a + i])
        _remove(flat, a, na, i)
        return na - 1, nb + 1
    if kind == _RELOCATE_BA:
        _insert(flat, a, na, i, flat[b + j])
        _remove(flat, b, nb, j)
        return na + 1, nb - 1
    if kind == _SWAP:
        flat[a + i], flat[b + j] = flat[b + j], flat[a + i]
        return na, nb
    if kind == _SWAP_STAR:
        u, v = flat[a + i], flat[b + j]
        _remove(flat, a, na, i)
        _remove(flat, b, nb, j)
        _insert(flat, a, na - 1, pos_a, v)
        _insert(flat, b, nb - 1, pos_b, u)
        return na, nb
    if kind == _TAILS:
        for p in range(i, na):
            scratch[p - i] = flat[a + p]
        for p in range(j, nb):
            flat[a + i + p - j] = flat[b + p]
        for p in range(na - i):
            flat[b + j + p] = scratch[p]
        return i + nb - j, j + na - i
    for p in range(i, na):
        scratch[p - i] = flat[a + na - 1 - (p - i)]
    for p in range(j):
        flat[a + i + p] = flat[b + j - 1 - p]
    tail_size = na - i
    if tail_size > j:
        for p in range(nb - 1, j - 1, -1):
            flat[b + tail_size + p - j] = flat[b + p]
    else:
        for p in range(j, nb):
            flat[b + tail_size + p - j] = flat[b + p]
    for p in range(tail_size):
        flat[b + p] = scratch[p]
    return i + j, tail_size + nb - j


@register_jitable
def _incoming_neighbors(neighbors):
    n, k = neighbors.shape
    offsets = np.zeros(n + 1, dtype=np.int32)
    for u in range(1, n):
        for rank in range(k):
            offsets[neighbors[u, rank] + 1] += 1
    for node in range(1, n + 1):
        offsets[node] += offsets[node - 1]
    incoming = np.empty((n - 1) * k, dtype=np.int32)
    cursor = offsets.copy()
    for u in range(1, n):
        for rank in range(k):
            v = neighbors[u, rank]
            incoming[cursor[v]] = u
            cursor[v] += 1
    return offsets, incoming


def _search(flat, lengths, stride, pending, d, demands, capacity, neighbors, exact_k, tolerance):
    n = len(demands) - 1
    count = len(lengths)
    owner = np.full(n + 1, -1, dtype=np.int32)
    for route in range(count):
        for p in range(lengths[route]):
            owner[flat[route * stride + p]] = route
        if pending[route]:
            _intra(flat, route * stride, lengths[route], d, tolerance)

    offsets, incoming = _incoming_neighbors(neighbors)
    versions = np.zeros(count, dtype=np.int64)
    done = np.full(count * count, -1, dtype=np.int64)
    adjacent = np.zeros(count, dtype=np.bool_)
    savings_a, savings_b = np.empty(n), np.empty(n)
    prefix_a, prefix_b = np.empty(n + 1), np.empty(n + 1)
    positions = np.empty(3 * n, dtype=np.int32)
    deltas = np.empty(3 * n)
    scratch = np.empty(n, dtype=np.int32)

    improved = True
    while improved:
        improved = False
        for route in range(count):
            if not pending[route]:
                continue
            pending[route] = False
            base = route * stride
            adjacent[:] = False
            for p in range(lengths[route]):
                u = flat[base + p]
                for rank in range(neighbors.shape[1]):
                    other = owner[neighbors[u, rank]]
                    if other >= 0:
                        adjacent[other] = True
                for index in range(offsets[u], offsets[u + 1]):
                    other = owner[incoming[index]]
                    if other >= 0:
                        adjacent[other] = True
            for other in range(count):
                if route == other or not adjacent[other]:
                    continue
                ra, rb = min(route, other), max(route, other)
                pair = ra * count + rb
                version = versions[ra] + versions[rb]
                if done[pair] == version:
                    continue
                a, b = ra * stride, rb * stride
                na, nb = lengths[ra], lengths[rb]
                move = _best_pair(flat, a, na, b, nb, d, demands, capacity, exact_k, tolerance,
                                  savings_a, savings_b, prefix_a, prefix_b, positions, deltas)
                if not move[0]:
                    done[pair] = version
                    continue
                na, nb = _apply_pair(flat, a, na, b, nb, move, scratch)
                lengths[ra], lengths[rb] = na, nb
                versions[ra] += 1
                versions[rb] += 1
                pending[ra], pending[rb] = na > 0, nb > 0
                for p in range(na):
                    owner[flat[a + p]] = ra
                for p in range(nb):
                    owner[flat[b + p]] = rb
                _intra(flat, a, na, d, tolerance)
                _intra(flat, b, nb, d, tolerance)
                improved = True
                break  # A changed route needs its neighbor list rebuilt.


_search_numba = njit(cache=True)(_search) if njit is not None else _search


def local_search(
    routes: Sequence[Sequence[int]],
    dmat: np.ndarray,
    demands: np.ndarray,
    capacity: float,
    neighbors: np.ndarray,
    *,
    dirty_routes: Iterable[int] | None = None,
    exact_k: bool = False,
    use_numba: bool = True,
) -> list[list[int]]:
    """Optimize dirty routes and propagate improving moves to spatial neighbors.

    Routes contain customer IDs only. The search assumes symmetric distances.
    It keeps empty slots internally so route IDs and scan order remain stable.
    """
    if not routes:
        return []
    dmat = np.ascontiguousarray(dmat, dtype=np.float64)
    demands = np.ascontiguousarray(demands, dtype=np.float64)
    lengths = np.asarray([len(route) for route in routes], dtype=np.int32)
    stride = max(1, int(lengths.sum()))
    flat = np.empty(len(routes) * stride, dtype=np.int32)
    for index, route in enumerate(routes):
        flat[index * stride:index * stride + len(route)] = route
    pending = np.ones(len(routes), dtype=np.bool_)
    if dirty_routes is not None:
        pending[:] = False
        pending[list(dirty_routes)] = True
    tolerance = 1e-12 * float(np.max(dmat[0]))
    search = _search_numba if use_numba else _search
    search(flat, lengths, stride, pending, dmat, demands, capacity * (1 + 1e-12),
           neighbors, exact_k, tolerance)
    return [flat[index * stride:index * stride + size].tolist()
            for index, size in enumerate(lengths) if size]


# Exact fleet-size repair.
_LOAD_EPS = 1e-12


def _best_insert(route: list[int], node: int, dmat: np.ndarray) -> tuple[float, int]:
    best_delta = float("inf")
    best_pos = 0
    before = 0
    for pos, after in enumerate((*route, 0)):
        delta = float(dmat[before, node] + dmat[node, after] - dmat[before, after])
        if delta < best_delta:
            best_delta, best_pos = delta, pos
        before = after
    return best_delta, best_pos


def _remove_delta(route: list[int], pos: int, dmat: np.ndarray) -> float:
    node = route[pos]
    before = route[pos - 1] if pos else 0
    after = route[pos + 1] if pos + 1 < len(route) else 0
    return float(dmat[before, after] - dmat[before, node] - dmat[node, after])


def _distance(route: list[int], dmat: np.ndarray) -> float:
    return fsum(float(dmat[left, right]) for left, right in zip([0, *route], [*route, 0]))


def _apply_repack(
    routes: list[list[int]], indices: Sequence[int], packed: list[list[int]]
) -> list[list[int]]:
    removed = set(indices)
    anchor = min(indices)
    return [
        *routes[:anchor],
        *packed,
        *(route for i, route in enumerate(routes) if i > anchor and i not in removed),
    ]


def _merge_once(
    routes: list[list[int]], loads: list[float], dmat: np.ndarray
) -> list[list[int]] | None:
    best = None
    for left, route in enumerate(routes):
        for right in range(left + 1, len(routes)):
            if loads[left] + loads[right] > 1.0 + _LOAD_EPS:
                continue
            other = routes[right]
            for reverse_left, tail in enumerate((route[-1], route[0])):
                for reverse_right, head in enumerate((other[0], other[-1])):
                    delta = dmat[tail, head] - dmat[tail, 0] - dmat[0, head]
                    key = (float(delta), left, right, reverse_left, reverse_right)
                    if best is None or key < best:
                        best = key
    if best is None:
        return None
    _, left, right, reverse_left, reverse_right = best
    a = routes[left][::-1] if reverse_left else routes[left]
    b = routes[right][::-1] if reverse_right else routes[right]
    return _apply_repack(routes, (left, right), [a + b])


def _dissolve(
    routes: list[list[int]],
    loads: list[float],
    donor: int,
    weights: np.ndarray,
    dmat: np.ndarray,
) -> list[list[int]] | None:
    """Remove a light route using cheapest insertion or one ejection swap."""
    recipients = [route.copy() for i, route in enumerate(routes) if i != donor]
    remaining_loads = [load for i, load in enumerate(loads) if i != donor]
    pending = sorted(routes[donor], key=lambda node: (-weights[node], node))
    for node in pending:
        weight = weights[node]
        direct = [
            (*_best_insert(route, node, dmat), i)
            for i, route in enumerate(recipients)
            if remaining_loads[i] + weight <= 1.0 + _LOAD_EPS
        ]
        if direct:
            _, pos, index = min(direct)
            recipients[index].insert(pos, node)
            remaining_loads[index] += weight
            continue

        best = None
        for i, route in enumerate(recipients):
            for pos, ejected in enumerate(route):
                ejected_weight = weights[ejected]
                if remaining_loads[i] + weight - ejected_weight > 1.0 + _LOAD_EPS:
                    continue
                reduced = route[:pos] + route[pos + 1:]
                insert_delta, insert_pos = _best_insert(reduced, node, dmat)
                swap_delta = insert_delta + _remove_delta(route, pos, dmat)
                for j, other in enumerate(recipients):
                    if i == j or remaining_loads[j] + ejected_weight > 1.0 + _LOAD_EPS:
                        continue
                    eject_delta, eject_pos = _best_insert(other, ejected, dmat)
                    key = (swap_delta + eject_delta, i, pos, insert_pos, j, eject_pos)
                    if best is None or key < best:
                        best = key
        if best is None:
            return None
        _, i, pos, insert_pos, j, eject_pos = best
        ejected = recipients[i].pop(pos)
        recipients[i].insert(insert_pos, node)
        recipients[j].insert(eject_pos, ejected)
        remaining_loads[i] += weight - weights[ejected]
        remaining_loads[j] += weights[ejected]
    return recipients


def _best_fit(
    nodes: list[int], count: int, weights: np.ndarray, dmat: np.ndarray
) -> list[list[int]] | None:
    packed: list[list[int]] = []
    loads: list[float] = []
    for node in sorted(nodes, key=lambda customer: (-weights[customer], customer)):
        weight = weights[node]
        feasible = [
            (-loads[i], *_best_insert(route, node, dmat), i)
            for i, route in enumerate(packed)
            if loads[i] + weight <= 1.0 + _LOAD_EPS
        ]
        if feasible:
            _, _, pos, i = min(feasible)
            packed[i].insert(pos, node)
            loads[i] += weight
        elif len(packed) < count:
            packed.append([node])
            loads.append(float(weight))
        else:
            return None
    return packed


def _light_repack(
    routes: list[list[int]],
    loads: list[float],
    light_order: list[int],
    weights: np.ndarray,
    dmat: np.ndarray,
) -> list[list[int]] | None:
    """Attempt to condense a small group, retaining all untouched routes."""
    best = None
    best_delta = float("inf")
    for width in range(2, min(len(routes), 8) + 1):
        # Vary the light end so one awkward route cannot prevent a local repack.
        for start in range(min(4, len(routes) - width + 1)):
            group = light_order[start:start + width]
            if fsum(loads[i] for i in group) > width - 1 + _LOAD_EPS:
                continue
            nodes = [node for i in group for node in routes[i]]
            packed = _best_fit(nodes, width - 1, weights, dmat)
            if packed is None:
                continue
            delta = fsum(_distance(route, dmat) for route in packed)
            delta -= fsum(_distance(routes[i], dmat) for i in group)
            if delta < best_delta:
                best_delta = delta
                best = _apply_repack(routes, group, packed)
        if best is not None:
            return best
    return None


def _branch_pack(
    routes: list[list[int]],
    target_k: int,
    demands: np.ndarray,
    capacity: float,
    weights: np.ndarray,
    dmat: np.ndarray,
    *, continue_search=None,
) -> list[list[int]] | None:
    """Search residual capacities in deterministic best-fit order when BFD stalls."""
    original_owner = {node: i for i, route in enumerate(routes) for node in route}
    nodes = sorted(original_owner, key=lambda node: (-weights[node], original_owner[node], node))
    if capacity == int(capacity) and np.array_equal(demands, np.trunc(demands)):
        # Integral residuals collapse equivalent states reached by different
        # subtraction orders without rounding away a feasible assignment.
        sizes = [int(demands[node]) for node in nodes]
        bin_capacity = int(capacity)
        epsilon = 0
        slack = target_k * bin_capacity - sum(sizes)
    else:
        sizes = [float(weights[node]) for node in nodes]
        bin_capacity = 1.0
        epsilon = _LOAD_EPS
        slack = target_k - fsum(sizes)
    min_positive = next((size for size in reversed(sizes) if size > 0), 0)
    # An explicit bounded search keeps a failed recreate from monopolizing the
    # solver. Equivalent residual capacities are interchangeable for feasibility.
    remaining_states = 200_000
    free = [bin_capacity] * target_k
    packed: list[list[int]] = [[] for _ in free]
    dead: set[tuple[int, tuple[float, ...]]] = set()

    def place(index: int) -> bool:
        nonlocal remaining_states
        if index == len(nodes):
            return True
        if continue_search is None:
            if not remaining_states:
                return False
        elif not continue_search(remaining_states):
            return False
        remaining_states -= 1
        state = index, tuple(sorted(free))
        if state in dead:
            return False
        unusable = sum(residual for residual in free if residual + epsilon < min_positive)
        if unusable > slack + target_k * epsilon:
            return False
        node = nodes[index]
        weight = sizes[index]
        tried = set()
        for route_index in sorted(range(target_k), key=free.__getitem__):
            residual = free[route_index]
            if residual + epsilon < weight or residual in tried:
                continue
            tried.add(residual)
            free[route_index] -= weight
            packed[route_index].append(node)
            if place(index + 1):
                return True
            packed[route_index].pop()
            free[route_index] = residual
        dead.add(state)
        return False

    if len(nodes) >= 950 or not place(0):
        return None
    ordered = []
    for group in packed:
        route: list[int] = []
        for node in group:
            _, pos = _best_insert(route, node, dmat)
            route.insert(pos, node)
        if route:
            ordered.append(route)
    return ordered


def _split_once(routes: list[list[int]], dmat: np.ndarray) -> list[list[int]]:
    _, index, pos = min(
        (
            float(dmat[route[pos - 1], 0] + dmat[0, route[pos]] - dmat[route[pos - 1], route[pos]]),
            i,
            pos,
        )
        for i, route in enumerate(routes)
        for pos in range(1, len(route))
    )
    route = routes[index]
    return _apply_repack(routes, (index,), [route[:pos], route[pos:]])


def repair_exact_k(
    routes: Sequence[Sequence[int]],
    dmat: np.ndarray,
    demands: np.ndarray,
    capacity: float,
    target_k: int,
    *, branch_pack=None,
) -> list[list[int]]:
    """Repair a feasible route partition, preserving its depot-delimiter style.

    The result preserves all customers and capacity. If a bounded repair search
    cannot construct the target fleet, raise rather than returning an invalid
    exact-fleet solution.
    """
    explicit_depot = any(len(route) > 0 and route[0] == 0 for route in routes)
    repaired = [[int(node) for node in route if node != 0] for route in routes]
    repaired = [route for route in repaired if route]
    demands = np.asarray(demands, dtype=np.float64)
    weights = demands / capacity
    nodes = [node for route in repaired for node in route]
    loads = [fsum(weights[node] for node in route) for route in repaired]
    if not 1 <= target_k <= len(nodes) or fsum(loads) > target_k + _LOAD_EPS:
        raise ValueError(f"exact_k_infeasible:{target_k}")
    if any(load > 1.0 + _LOAD_EPS for load in loads):
        raise ValueError("exact_k_repair_requires_feasible_routes")

    while len(repaired) > target_k:
        condensed = _merge_once(repaired, loads, dmat)
        if condensed is None:
            light_order = sorted(range(len(repaired)), key=lambda i: (loads[i], len(repaired[i]), i))
            for donor in light_order:
                condensed = _dissolve(repaired, loads, donor, weights, dmat)
                if condensed is not None:
                    break
            if condensed is None:
                condensed = _light_repack(repaired, loads, light_order, weights, dmat)
        if condensed is None:
            condensed = _best_fit(nodes, target_k, weights, dmat)
        if condensed is None:
            pack = _branch_pack if branch_pack is None else branch_pack
            condensed = pack(repaired, target_k, demands, capacity, weights, dmat)
        if condensed is None:
            raise ValueError(f"exact_k_repair_failed:{target_k}")
        repaired = condensed
        loads = [fsum(weights[node] for node in route) for route in repaired]

    while len(repaired) < target_k:
        repaired = _split_once(repaired, dmat)

    if explicit_depot:
        return [[0, *route, 0] for route in repaired]
    return repaired
