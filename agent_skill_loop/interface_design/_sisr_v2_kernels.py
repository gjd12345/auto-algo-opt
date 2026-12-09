"""Granular local search and penalized insertion kernels for CVRP v2."""

import numpy as np
from numba import njit

from ._sisr_kernels import (
    _apply_pair,
    _insertion_after_remove,
    _intra,
    _node,
    _removal_data,
    _top_insertions,
)

EPS = 1e-12
MAX_LOAD = 1.20
_CROSS = 7


def build_neighbors(distances):
    n = len(distances) - 1
    k = max(0, n - 1 if n <= 120 else min(n - 1, 32))
    costs = distances[1:, 1:].copy()
    np.fill_diagonal(costs, np.inf)
    neighbors = np.zeros((n + 1, k), dtype=np.int32)
    neighbors[1:] = np.argsort(np.round(costs, 13), axis=1, kind="stable")[:, :k] + 1
    adjacent = np.zeros((n + 1, n + 1), dtype=np.bool_)
    nodes = np.arange(1, n + 1)[:, None]
    adjacent[nodes, neighbors[1:]] = True
    adjacent[neighbors[1:], nodes] = True
    return neighbors, adjacent


@njit(cache=True, inline="always")
def _overload(load):
    return max(0.0, load - 1.0)


@njit(cache=True, inline="always")
def _load_cost(a, b, limit, penalty, previous):
    if max(a, b) > limit + EPS:
        return np.inf
    return penalty * (_overload(a) + _overload(b) - previous)


@njit(cache=True, inline="always")
def _link(adjacent, a, b):
    # Depot edges are permitted but do not connect every route pair.
    return a > 0 and b > 0 and adjacent[a, b]


@njit(cache=True)
def _relocate(flat, a, na, b, nb, d, weights, adjacent, limit, penalty,
              load_a, load_b, previous, savings, best):
    ia, ib = -1, -1
    for i in range(na):
        u = flat[a + i]
        q = weights[u]
        load_delta = _load_cost(load_a - q, load_b + q, limit, penalty, previous)
        if not np.isfinite(load_delta):
            continue
        for j in range(nb + 1):
            left = _node(flat, b, nb, j - 1)
            right = _node(flat, b, nb, j)
            if nb and not (_link(adjacent, u, left) or _link(adjacent, u, right)):
                continue
            delta = d[left, u] + d[u, right] - d[left, right] - savings[i] + load_delta
            if delta < best - EPS:
                best, ia, ib = delta, i, j
    return best, ia, ib


@njit(cache=True)
def _best_pair(flat, a, na, b, nb, d, weights, adjacent, limit, penalty, exact,
               savings_a, savings_b, prefix_a, prefix_b, positions, deltas):
    _removal_data(flat, a, na, d, weights, savings_a, prefix_a)
    _removal_data(flat, b, nb, d, weights, savings_b, prefix_b)
    la, lb = prefix_a[na], prefix_b[nb]
    previous = _overload(la) + _overload(lb)
    best, kind, ia, ib = 0.0, 0, -1, -1
    if na > 1 or not exact:
        best, i, j = _relocate(flat, a, na, b, nb, d, weights, adjacent, limit,
                               penalty, la, lb, previous, savings_a, best)
        if i >= 0:
            kind, ia, ib = 1, i, j
    if nb > 1 or not exact:
        best, j, i = _relocate(flat, b, nb, a, na, d, weights, adjacent, limit,
                               penalty, lb, la, previous, savings_b, best)
        if j >= 0:
            kind, ia, ib = 2, i, j

    for i in range(na + 1):
        pa, sa = _node(flat, a, na, i - 1), _node(flat, a, na, i)
        ha, ta = prefix_a[i], la - prefix_a[i]
        for j in range(nb + 1):
            pb, sb = _node(flat, b, nb, j - 1), _node(flat, b, nb, j)
            hb, tb = prefix_b[j], lb - prefix_b[j]
            removed = d[pa, sa] + d[pb, sb]
            if ((_link(adjacent, pa, sb) or _link(adjacent, pb, sa))
                    and (not exact or (i + nb - j > 0 and j + na - i > 0))):
                delta = d[pa, sb] + d[pb, sa] - removed
                delta += _load_cost(ha + tb, hb + ta, limit, penalty, previous)
                if delta < best - EPS:
                    best, kind, ia, ib = delta, 4, i, j
            if ((_link(adjacent, pa, pb) or _link(adjacent, sa, sb))
                    and (not exact or (i + j > 0 and na + nb - i - j > 0))):
                delta = d[pa, pb] + d[sa, sb] - removed
                delta += _load_cost(ha + hb, ta + tb, limit, penalty, previous)
                if delta < best - EPS:
                    best, kind, ia, ib = delta, 5, i, j

    offset_b = 3 * na
    # Insertion caches are populated only for nodes with an eligible Swap* pair.
    positions[:3 * (na + nb)] = -2
    insert_a, insert_b = -1, -1
    for i in range(na):
        u = flat[a + i]
        pa, sa = _node(flat, a, na, i - 1), _node(flat, a, na, i + 1)
        for j in range(nb):
            v = flat[b + j]
            pb, sb = _node(flat, b, nb, j - 1), _node(flat, b, nb, j + 1)
            if _link(adjacent, u, v):
                q = weights[v] - weights[u]
                load_delta = _load_cost(la + q, lb - q, limit, penalty, previous)
                if np.isfinite(load_delta):
                    base = load_delta - savings_a[i] - savings_b[j]
                    merged_a = d[pa, v] + d[v, sa] - d[pa, sa]
                    merged_b = d[pb, u] + d[u, sb] - d[pb, sb]
                    if base + merged_a + merged_b < best - EPS:
                        best, kind, ia, ib = base + merged_a + merged_b, 3, i, j
                    at_a, at_b = offset_b + 3 * j, 3 * i
                    if positions[at_a] == -2:
                        _top_insertions(flat, a, na, v, d, positions, deltas, at_a, EPS)
                    if positions[at_b] == -2:
                        _top_insertions(flat, b, nb, u, d, positions, deltas, at_b, EPS)
                    lower = min(merged_a, deltas[at_a]) + min(merged_b, deltas[at_b])
                    if base + lower < best - EPS:
                        da, posa = _insertion_after_remove(positions, deltas, at_a, i, pa, v, sa, d, EPS)
                        db, posb = _insertion_after_remove(positions, deltas, at_b, j, pb, u, sb, d, EPS)
                        if base + da + db < best - EPS:
                            best, kind, ia, ib = base + da + db, 6, i, j
                            insert_a, insert_b = posa, posb
            if i + 1 >= na or j + 1 >= nb:
                continue
            if not (_link(adjacent, u, v) or _link(adjacent, u, sb)
                    or _link(adjacent, sa, v) or _link(adjacent, sa, sb)):
                continue
            ea, eb = _node(flat, a, na, i + 2), _node(flat, b, nb, j + 2)
            q = weights[v] + weights[sb] - weights[u] - weights[sa]
            delta = d[pa, v] + d[sb, ea] + d[pb, u] + d[sa, eb]
            delta -= d[pa, u] + d[sa, ea] + d[pb, v] + d[sb, eb]
            delta += _load_cost(la + q, lb - q, limit, penalty, previous)
            if delta < best - EPS:
                best, kind, ia, ib = delta, _CROSS, i, j
    return kind, ia, ib, insert_a, insert_b


@njit(cache=True, nogil=True)
def _search(flat, sizes, stride, pending, d, weights, neighbors, adjacent, limit, penalty, exact):
    n, count = len(weights) - 1, len(sizes)
    savings_a, savings_b = np.empty(n), np.empty(n)
    prefix_a, prefix_b = np.empty(n + 1), np.empty(n + 1)
    positions, deltas = np.empty(3 * n, dtype=np.int32), np.empty(3 * n)
    scratch = np.empty(n, dtype=np.int32)
    versions = np.zeros(count, dtype=np.int64)
    checked = np.full((count, count), -1, dtype=np.int64)
    owner = np.full(n + 1, -1, dtype=np.int32)
    linked = np.empty(count, dtype=np.bool_)
    excursions = 0
    for r in range(count):
        base = r * stride
        if pending[r]:
            _intra(flat, base, sizes[r], d, EPS)
        for i in range(sizes[r]):
            owner[flat[base + i]] = r
    # Use outgoing neighbors to mark unordered route pairs once per search round.
    # An incoming-only edge is still visited from its source route.
    while True:
        improved = False
        for r in range(count):
            if sizes[r] == 0:
                continue
            linked[:] = False
            for i in range(sizes[r]):
                u = flat[r * stride + i]
                for v in neighbors[u]:
                    linked[owner[v]] = True
            for s in range(count):
                if not linked[s] or r == s or not (pending[r] or pending[s]):
                    continue
                ra, rb = min(r, s), max(r, s)
                version = versions[ra] + versions[rb]
                if checked[ra, rb] == version:
                    continue
                a, b = ra * stride, rb * stride
                na, nb = sizes[ra], sizes[rb]
                move = _best_pair(flat, a, na, b, nb, d, weights, adjacent, limit, penalty,
                                  exact, savings_a, savings_b, prefix_a, prefix_b, positions, deltas)
                checked[ra, rb] = version
                kind, i, j, _, _ = move
                if kind == 0:
                    continue
                if kind == _CROSS:
                    for p in range(2):
                        flat[a + i + p], flat[b + j + p] = flat[b + j + p], flat[a + i + p]
                else:
                    na, nb = _apply_pair(flat, a, na, b, nb, move, scratch)
                sizes[ra], sizes[rb] = na, nb
                versions[ra] += 1
                versions[rb] += 1
                pending[ra], pending[rb] = True, True
                for route, base, size in ((ra, a, na), (rb, b, nb)):
                    load = 0.0
                    for p in range(size):
                        node = flat[base + p]
                        owner[node] = route
                        load += weights[node]
                    excursions += load > 1.0 + EPS
                    _intra(flat, base, size, d, EPS)
                improved = True
                break
        if not improved:
            return excursions


def local_search(routes, distances, weights, neighbors, adjacent, *, dirty=None,
                 exact=False, limit=1.0, penalty=0.0):
    if not routes:
        return [], 0
    sizes = np.asarray([len(route) for route in routes], dtype=np.int32)
    stride = int(sizes.sum())
    flat = np.empty((len(routes), stride), dtype=np.int32)
    for row, route in enumerate(routes):
        flat[row, :len(route)] = route
    pending = np.full(len(routes), dirty is None, dtype=np.bool_)
    if dirty is not None:
        pending[list(dirty)] = True
    excursions = _search(flat.ravel(), sizes, stride, pending, distances, weights,
                         neighbors, adjacent, limit, penalty, exact)
    return [row[:size].tolist() for row, size in zip(flat, sizes) if size], excursions


@njit(cache=True, nogil=True)
def refresh_insertions(d, weights, pending, alive, route, load, dest, limit, deltas, positions):
    for index, u in enumerate(pending):
        if not alive[index]:
            continue
        best, best_pos = np.inf, 0
        if load + weights[u] <= limit + EPS:
            left = 0
            for p in range(len(route) + 1):
                right = route[p] if p < len(route) else 0
                delta = d[left, u] + d[u, right] - d[left, right]
                if delta < best - EPS:
                    best, best_pos = delta, p
                left = right
        deltas[index, dest], positions[index, dest] = best, best_pos


@njit(cache=True, nogil=True)
def insertion_actions(deltas, alive, pending, singleton, loads, radii, weights, depot_radii,
                      count, target, penalty, features, customers, destinations):
    written = 0
    slack = (target - count) / target if target else 0.0
    for index, u in enumerate(pending):
        if not alive[index]:
            continue
        best = second = third = np.inf
        r1 = r2 = r3 = -1
        for dst in range(count):
            load = loads[dst]
            increment = _overload(load + weights[u]) - _overload(load)
            cost = deltas[index, dst] + penalty * increment
            if cost < best - EPS:
                third, r3 = second, r2
                second, r2 = best, r1
                best, r1 = cost, dst
            elif cost < second - EPS:
                third, r3 = second, r2
                second, r2 = cost, dst
            elif cost < third - EPS:
                third, r3 = cost, dst
        new_allowed = not target or count < target or r1 < 0
        new_delta = singleton[index]
        if new_allowed:
            best, second = min(best, new_delta), min(second, max(best, new_delta))
        regret = second - best if np.isfinite(second) else 0.0
        for dst in (r1, r2, r3, count if new_allowed else -1):
            if dst < 0:
                continue
            new = dst == count
            delta = new_delta if new else deltas[index, dst]
            radius = max(0.0, depot_radii[u] - radii[dst])
            after = loads[dst] + weights[u]
            features[written, 0] = delta
            features[written, 1] = regret
            features[written, 2] = delta - 2.0 * radius
            features[written, 3] = radius
            features[written, 4] = depot_radii[u]
            features[written, 5] = after
            features[written, 6] = _overload(after)
            features[written, 7] = new
            features[written, 8] = slack
            customers[written], destinations[written] = index, dst
            written += 1
    return written
