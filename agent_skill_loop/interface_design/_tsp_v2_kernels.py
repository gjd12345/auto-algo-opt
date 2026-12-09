"""Compiled Held–Karp certificates and candidate descent for symmetric TSP."""

from typing import NamedTuple

import numpy as np
from numba import njit


class AlphaGraph(NamedTuple):
    pi: np.ndarray
    lower_bound: float
    alpha: np.ndarray
    neighbors: np.ndarray
    ranks: np.ndarray
    ascent_steps: int


@njit(nogil=True)
def tour_cost(dmat, tour):
    cost = 0.0
    for i in range(len(tour)):
        cost += dmat[tour[i - 1], tour[i]]
    return cost


@njit(nogil=True)
def nearest_tour(dmat, priority):
    """Start at city zero and break priority ties by distance and city ID."""
    n = len(dmat)
    tour = np.empty(n, np.int64)
    used = np.zeros(n, np.bool_)
    tour[0] = 0
    used[0] = True
    for i in range(1, n):
        u = tour[i - 1]
        best, best_distance, city = np.inf, np.inf, -1
        for v in range(n):
            if not used[v]:
                p, distance = priority[u, v], dmat[u, v]
                if p < best or (p == best and distance < best_distance):
                    best, best_distance, city = p, distance, v
        tour[i] = city
        used[city] = True
    return tour


@njit(nogil=True)
def _one_tree(dmat, pi):
    n = len(dmat)
    key = np.full(n, np.inf)
    parent = np.full(n, -1, np.int64)
    degrees = np.zeros(n, np.int64)
    used = np.zeros(n, np.bool_)
    weight = np.zeros(n)
    u = 1
    total = 0.0
    # Relax and select the next vertex in a single pass over the active row.
    for i in range(n - 1):
        used[u] = True
        if i:
            total += key[u]
            weight[u] = key[u]
            degrees[u] += 1
            degrees[parent[u]] += 1
        next_city, best = -1, np.inf
        for v in range(1, n):
            if not used[v]:
                candidate = dmat[u, v] + (pi[u] + pi[v])
                if candidate < key[v]:
                    key[v] = candidate
                    parent[v] = u
                if key[v] < best:
                    best, next_city = key[v], v
        u = next_city

    first, second = np.inf, np.inf
    a, b = -1, -1
    for v in range(1, n):
        edge = dmat[0, v] + (pi[0] + pi[v])
        if edge < first:
            second, b = first, a
            first, a = edge, v
        elif edge < second:
            second, b = edge, v
    degrees[0] = 2
    degrees[a] += 1
    degrees[b] += 1
    return total + first + second - 2.0 * pi.sum(), parent, weight, second, degrees


@njit(nogil=True)
def _best_potential(dmat, steps, upper):
    n = len(dmat)
    pi = np.zeros(n)
    best_pi = pi.copy()
    best = -np.inf
    # A cap on the Polyak proposal prevents a loose primal bound from
    # sustaining large steps near the best dual value.
    average_edge = upper / n
    for iteration in range(steps + 1):
        value, _, _, _, degrees = _one_tree(dmat, pi)
        if value > best:
            best = value
            best_pi[:] = pi
        norm2 = 0
        for degree in degrees:
            norm2 += (degree - 2) ** 2
        gap = upper - value
        if norm2 == 0 or gap <= upper * 1e-14 or iteration == steps:
            break
        cap = average_edge * (0.65 * (1 - iteration / steps) ** 2 + 0.025)
        step = min(cap, gap / norm2) * 1.5
        for v in range(1, n):
            pi[v] += step * (degrees[v] - 2)
    return best_pi


@njit(nogil=True)
def _all_pair_alpha(dmat, pi, parent, weight, root_threshold):
    n = len(dmat)
    head = np.full(n, -1, np.int64)
    adjacent = np.empty(2 * (n - 2), np.int64)
    link = np.empty_like(adjacent)
    weights = np.empty(len(adjacent))
    for v in range(2, n):
        u = parent[v]
        edge = 2 * (v - 2)
        adjacent[edge], adjacent[edge + 1] = v, u
        link[edge], link[edge + 1] = head[u], head[v]
        weights[edge] = weights[edge + 1] = weight[v]
        head[u], head[v] = edge, edge + 1

    alpha = np.empty_like(dmat)
    stack = np.empty(n, np.int64)
    previous = np.empty_like(stack)
    maxima = np.empty(n)
    alpha[0, 0] = 0.0
    for u in range(1, n):
        root_excess = max(0.0, dmat[0, u] + (pi[0] + pi[u]) - root_threshold)
        alpha[0, u] = alpha[u, 0] = root_excess

        stack[0], previous[u], maxima[u] = u, -1, -np.inf
        pending = 1
        while pending:
            pending -= 1
            v = stack[pending]
            edge = head[v]
            while edge >= 0:
                w = adjacent[edge]
                if w != previous[v]:
                    maxima[w] = max(maxima[v], weights[edge])
                    previous[w] = v
                    stack[pending] = w
                    pending += 1
                edge = link[edge]
        alpha[u, u] = 0.0
        for v in range(1, n):
            if u != v:
                alpha[u, v] = max(0.0, dmat[u, v] + (pi[u] + pi[v]) - maxima[v])
    return alpha


@njit(nogil=True)
def _top_neighbors(priority, dmat, k):
    """Keep the first k edges by (priority, distance, city ID) in each row."""
    n = len(dmat)
    table = np.empty((n, k), np.int64)
    for u in range(n):
        count = 0
        for v in range(n):
            if u == v:
                continue
            p, distance = priority[u, v], dmat[u, v]
            index = min(k - 1, count)
            if count == k:
                last = table[u, index]
                if p > priority[u, last] or (p == priority[u, last] and distance >= dmat[u, last]):
                    continue
            while index:
                previous = table[u, index - 1]
                if p > priority[u, previous] or (p == priority[u, previous] and distance >= dmat[u, previous]):
                    break
                table[u, index] = previous
                index -= 1
            table[u, index] = v
            count = min(k, count + 1)
    return table


@njit(nogil=True)
def _symmetric_candidates(directed, geometric):
    n = len(directed)
    present = np.zeros((n, n), np.bool_)
    degree = np.zeros(n, np.int64)
    for table in (directed, geometric):
        for u in range(n):
            for v in table[u]:
                if not present[u, v]:
                    present[u, v] = present[v, u] = True
                    degree[u] += 1
                    degree[v] += 1
    neighbors = np.full((n, degree.max()), -1, np.int64)
    degree[:] = 0
    # Try directed candidates first (in priority order), then reverse-only edges.
    for u in range(n):
        for table in (directed, geometric):
            for v in table[u]:
                if present[u, v]:
                    neighbors[u, degree[u]] = v
                    degree[u] += 1
                    present[u, v] = False
        for v in range(n):
            if present[u, v]:
                neighbors[u, degree[u]] = v
                degree[u] += 1
    return neighbors


@njit(nogil=True)
def geometric_candidates(dmat, k=20):
    """Geometric candidate union used by the native GLS peer."""
    n = len(dmat)
    directed = _top_neighbors(dmat, dmat, min(k, n - 1))
    return _symmetric_candidates(directed, np.empty((n, 0), np.int64))


@njit(nogil=True)
def compute_held_karp_alpha_graph(dmat, k_alpha=20, k_geo=5, pi=None):
    """Build the fixed-root dual and exact alpha graph for a float64 matrix.

    A supplied potential skips ascent and directly certifies its 1-tree.
    Directed ranks start at one, with k_alpha+1 for unranked edges.
    """
    n = len(dmat)
    if dmat.ndim != 2 or dmat.shape[1] != n or n < 3 or k_alpha < 1 or k_geo < 0:
        raise ValueError("invalid alpha graph dimensions or candidate counts")
    steps = 0
    if pi is None:
        steps = 60 if n <= 400 else (35 if n <= 1200 else 20)
        upper = tour_cost(dmat, nearest_tour(dmat, dmat))
        potential = _best_potential(dmat, steps, upper)
    else:
        if pi.shape != (n,) or not np.isfinite(pi).all():
            raise ValueError("expected one finite potential per city")
        potential = pi.copy()
    lower, parent, weight, root_threshold, _ = _one_tree(dmat, potential)
    alpha = _all_pair_alpha(dmat, potential, parent, weight, root_threshold)
    directed = _top_neighbors(alpha, dmat, min(k_alpha, n - 1))
    geometric = _top_neighbors(dmat, dmat, min(k_geo, n - 1)) if k_geo else np.empty((n, 0), np.int64)
    ranks = np.full((n, n), k_alpha + 1, np.int32)
    for u in range(n):
        for index in range(directed.shape[1]):
            ranks[u, directed[u, index]] = index + 1
    return AlphaGraph(potential, lower, alpha, _symmetric_candidates(directed, geometric), ranks, steps)


@njit(inline="always")
def _cost(dmat, penalties, weight, a, b):
    if weight == 0.0:
        return dmat[a, b]
    return dmat[a, b] + weight * penalties[a, b]


@njit
def _reverse(tour, position, start, stop):
    n = len(tour)
    while start < stop:
        left, right = start % n, stop % n
        a, b = tour[left], tour[right]
        tour[left], tour[right] = b, a
        position[a], position[b] = right, left
        start += 1
        stop -= 1


@njit
def _two_opt_move(tour, position, dmat, penalties, weight, neighbors, active, a, tol):
    n = len(tour)
    i = position[a]
    for direction in (1, -1):
        b = tour[(i + direction) % n]
        ab = _cost(dmat, penalties, weight, a, b)
        for c in neighbors[a]:
            if c < 0:
                break
            j = position[c]
            d = tour[(j + direction) % n]
            if c == b or d == a:
                continue
            delta = _cost(dmat, penalties, weight, a, c) + _cost(dmat, penalties, weight, b, d)
            if delta < ab + _cost(dmat, penalties, weight, c, d) - tol:
                offset = (j - i) % n
                start = i + 1 if direction == 1 else i
                _reverse(tour, position, start, start + offset - 1)
                active[a] = active[b] = active[c] = active[d] = True
                return True
    return False


@njit
def _or_opt_move(tour, position, dmat, penalties, weight, neighbors, active, anchor, tol):
    n = len(tour)
    for length in range(1, min(3, n - 3) + 1):
        for endpoint in (0, 1):
            start = (position[anchor] - endpoint * (length - 1)) % n
            a, b = tour[start], tour[(start + length - 1) % n]
            left, right = tour[(start - 1) % n], tour[(start + length) % n]
            removed = (
                _cost(dmat, penalties, weight, left, a) + _cost(dmat, penalties, weight, b, right)
                - _cost(dmat, penalties, weight, left, right)
            )
            for v in neighbors[anchor]:
                if v < 0:
                    break
                offset = (position[v] - endpoint - start) % n
                if offset < length or offset == n - 1:
                    continue
                c, d = tour[(start + offset) % n], tour[(start + offset + 1) % n]
                inserted = (
                    _cost(dmat, penalties, weight, c, a) + _cost(dmat, penalties, weight, b, d)
                    - _cost(dmat, penalties, weight, c, d)
                )
                if inserted < removed - tol:
                    _reverse(tour, position, start, start + length - 1)
                    _reverse(tour, position, start + length, start + offset)
                    _reverse(tour, position, start, start + offset)
                    active[a] = active[b] = active[left] = active[right] = active[c] = active[d] = True
                    return True
    return False


@njit
def _three_opt_move(tour, position, dmat, penalties, weight, neighbors, present, active, a, tol):
    n = len(tour)
    i = position[a]
    b = tour[(i + 1) % n]
    ab = _cost(dmat, penalties, weight, a, b)
    # The four genuine reconnections of X=b..c and Y=d..e with f..a fixed.
    # In each, both a and b get new neighbors. Enumerate those two candidate
    # edges, then test the remaining edge with a constant-time lookup.
    for v in neighbors[a]:
        if v < 0:
            break
        v_offset = (position[v] - i) % n
        if v_offset < 2 or v_offset == n - 1:
            continue
        av = _cost(dmat, penalties, weight, a, v)
        for w in neighbors[b]:
            if w < 0:
                break
            w_offset = (position[w] - i) % n
            bw = _cost(dmat, penalties, weight, b, w)
            for mode in range(4):
                if mode == 0:    # X reversed, Y reversed
                    j, k = v_offset, w_offset
                elif mode == 1:  # Y, X
                    j, k = v_offset - 1, w_offset
                elif mode == 2:  # Y, X reversed
                    j, k = v_offset - 1, w_offset - 1
                else:            # Y reversed, X
                    j, k = w_offset - 1, v_offset
                if j < 2 or k < j + 2 or k >= n - 1:
                    continue
                c, d = tour[(i + j) % n], tour[(i + j + 1) % n]
                e, f = tour[(i + k) % n], tour[(i + k + 1) % n]
                x, y = (d, f) if mode == 0 else ((c, e) if mode == 2 else (c, f))
                if not present[x, y]:
                    continue
                removed = ab + _cost(dmat, penalties, weight, c, d) + _cost(dmat, penalties, weight, e, f)
                if av + bw + _cost(dmat, penalties, weight, x, y) >= removed - tol:
                    continue
                if mode != 2:
                    _reverse(tour, position, i + 1, i + j)
                if mode != 3:
                    _reverse(tour, position, i + j + 1, i + k)
                if mode != 0:
                    _reverse(tour, position, i + 1, i + k)
                active[a] = active[b] = active[c] = active[d] = active[e] = active[f] = True
                return True
    return False


@njit(nogil=True)
def candidate_mask(neighbors):
    present = np.zeros((len(neighbors), len(neighbors)), np.bool_)
    for u in range(len(neighbors)):
        for v in neighbors[u]:
            if v < 0:
                break
            present[u, v] = True
    return present


@njit(nogil=True)
def local_search(tour, dmat, neighbors, penalties, weight, tol, present=None,
                 use_two_opt=True, use_or_opt=False, use_three_opt=False, max_passes=40):
    """First-improvement descent with one don't-look bit per city."""
    tour = tour.copy()
    n = len(tour)
    active = np.ones(n, np.bool_)
    position = np.empty(n, np.int64)
    for i in range(n):
        position[tour[i]] = i
    for _ in range(max_passes):
        changed = False
        for a in range(n):
            if not active[a]:
                continue
            if use_two_opt and _two_opt_move(tour, position, dmat, penalties, weight, neighbors, active, a, tol):
                changed = True
            elif use_or_opt and _or_opt_move(tour, position, dmat, penalties, weight, neighbors, active, a, tol):
                changed = True
            elif use_three_opt and present is not None and n >= 6 and _three_opt_move(
                tour, position, dmat, penalties, weight, neighbors, present, active, a, tol,
            ):
                changed = True
            else:
                active[a] = False
        if not changed:
            break
    return tour

@njit(nogil=True)
def native_two_opt(tour, dmat, neighbors, penalties, weight, tol, max_passes=40):
    """Fixed 2-opt engine for the frozen native interface."""
    tour = tour.copy()
    position = np.argsort(tour)
    active = np.ones(len(tour), np.bool_)
    for _ in range(max_passes):
        changed = False
        for a in range(len(tour)):
            if active[a]:
                if _two_opt_move(tour, position, dmat, penalties, weight, neighbors, active, a, tol):
                    changed = True
                else:
                    active[a] = False
        if not changed:
            break
    return tour


