"""Deterministic kernels for the symmetric TSP quality template."""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np

try:
    from numba import njit
    from numba.extending import register_jitable
except ImportError:
    njit = None

    def register_jitable(function):
        return function


def _compile(function):
    if njit is None:
        return function
    return njit(cache=True, nogil=True)(function)


@register_jitable
def _stable_distances(dmat, scale):
    # A binary grid keeps distance ties stable under changes of units.
    grid = float(1 << 42)
    return np.rint(dmat / scale * grid) / grid


def _build_knn_table(dmat, k):
    n = len(dmat)
    count = min(k, n - 1)
    ranks = np.full((n, n), k + 1, dtype=np.int64)
    for u in range(n):
        distances = dmat[u].copy()
        distances[u] = np.inf
        order = np.argsort(distances, kind="mergesort")
        start = 0
        while start < count:
            stop = start + 1
            distance = distances[order[start]]
            # Pool numerical ties before applying the city-ID tie break, even
            # when a tie straddles the k-neighbor cutoff.
            while stop < n - 1 and distances[order[stop]] - distance <= 4e-15 * distance:
                stop += 1
            if stop > start + 1:
                order[start:stop] = np.sort(order[start:stop])
            for i in range(start, min(stop, count)):
                ranks[u, order[i]] = i + 1
            start = stop

    degrees = np.zeros(n, dtype=np.int64)
    for u in range(n):
        for v in range(u + 1, n):
            if ranks[u, v] <= k or ranks[v, u] <= k:
                degrees[u] += 1
                degrees[v] += 1
    neighbors = np.full((n, np.max(degrees)), -1, dtype=np.int64)
    degrees[:] = 0
    for u in range(n):
        for v in range(u + 1, n):
            if ranks[u, v] <= k or ranks[v, u] <= k:
                neighbors[u, degrees[u]] = v
                neighbors[v, degrees[v]] = u
                degrees[u] += 1
                degrees[v] += 1
    return neighbors, ranks


_build_knn_table_compiled = _compile(_build_knn_table)


def build_knn_table(dmat, k=24, *, use_numba=True):
    """Return the symmetric candidate union and the directed nearest ranks.

    Neighbor rows are ordered by city ID and padded with -1. Self edges and
    neighbors missing from a directed list have rank k + 1.
    """
    if k < 0:
        raise ValueError("k must be nonnegative")
    distances = np.asarray(dmat, dtype=np.float64)
    if len(distances) == 0:
        empty = np.empty((0, 0), dtype=np.int64)
        return empty, empty.copy()
    run = _build_knn_table_compiled if use_numba else _build_knn_table
    return run(distances, k)


@register_jitable
def _farthest_insertion(dmat):
    n = len(dmat)
    tour = np.empty(n, dtype=np.int64)
    if n == 0:
        return tour
    tour[0] = 0
    nearest = dmat[0].copy()
    nearest[0] = -np.inf
    tolerance = 1e-12 * np.max(dmat)
    for length in range(1, n):
        city = -1
        farthest = -np.inf
        for v in range(n):
            if nearest[v] > farthest + tolerance:
                city = v
                farthest = nearest[v]
        position = 0
        best_delta = np.inf
        for i in range(length):
            u, v = tour[i], tour[(i + 1) % length]
            delta = dmat[u, city] + dmat[city, v] - dmat[u, v]
            if delta < best_delta - tolerance:
                best_delta = delta
                position = i + 1
        for i in range(length, position, -1):
            tour[i] = tour[i - 1]
        tour[position] = city
        nearest[city] = -np.inf
        for v in range(n):
            nearest[v] = min(nearest[v], dmat[city, v])
    return tour


_farthest_insertion_compiled = _compile(_farthest_insertion)


def farthest_insertion(dmat, *, use_numba=True):
    """Construct a deterministic farthest-insertion tour rooted at city 0."""
    run = _farthest_insertion_compiled if use_numba else _farthest_insertion
    return run(np.asarray(dmat, dtype=np.float64))


@register_jitable
def _minimum_one_tree(dmat, pi):
    n = len(dmat)
    in_tree = np.zeros(n, dtype=np.bool_)
    closest_weight = np.full(n, np.inf)
    closest_parent = np.full(n, -1, dtype=np.int64)
    parent = np.full(n, -1, dtype=np.int64)
    parent_weight = np.full(n, -np.inf)
    depth = np.zeros(n, dtype=np.int64)
    degrees = np.zeros(n, dtype=np.int64)

    # Dense Prim on cities 1..n-1. Parents are set before their children.
    closest_weight[1] = 0.0
    total = 0.0
    for _ in range(n - 1):
        u = -1
        weight = np.inf
        for v in range(1, n):
            if not in_tree[v] and closest_weight[v] < weight:
                u, weight = v, closest_weight[v]
        in_tree[u] = True
        p = closest_parent[u]
        if p >= 0:
            parent[u] = p
            parent_weight[u] = weight
            depth[u] = depth[p] + 1
            degrees[u] += 1
            degrees[p] += 1
            total += weight
        for v in range(1, n):
            if not in_tree[v]:
                reweighted = dmat[u, v] + (pi[u] + pi[v])
                if reweighted < closest_weight[v]:
                    closest_weight[v] = reweighted
                    closest_parent[v] = u

    roots = np.zeros(2, dtype=np.int64)
    first, second = np.inf, np.inf
    for v in range(1, n):
        reweighted = dmat[0, v] + (pi[0] + pi[v])
        if reweighted < first:
            roots[1], second = roots[0], first
            roots[0], first = v, reweighted
        elif reweighted < second:
            roots[1], second = v, reweighted
    total += first + second
    degrees[0] = 2
    degrees[roots[0]] += 1
    degrees[roots[1]] += 1
    for v in range(n):
        total -= 2.0 * pi[v]
    return total, parent, parent_weight, depth, roots, second, degrees


def _compute_held_karp_1tree(dmat, steps):
    n = len(dmat)
    scale = np.max(dmat)
    pi = np.zeros(n)
    best_pi = pi.copy()
    if scale > 0 and steps > 0:
        distances = _stable_distances(dmat, scale)
        mean = 0.0
        for u in range(n):
            for v in range(u + 1, n):
                mean += distances[u, v]
        mean /= n * (n - 1) / 2
        tour = _farthest_insertion(distances)
        upper_bound = 0.0
        for i in range(n):
            upper_bound += distances[tour[i], tour[(i + 1) % n]]

        best_value = -np.inf
        for iteration in range(steps + 1):
            bound, _, _, _, _, _, degrees = _minimum_one_tree(distances, pi)
            if bound > best_value + 1e-12:
                best_value = bound
                best_pi[:] = pi
            squared_norm = 0
            for degree in degrees:
                squared_norm += (degree - 2) ** 2
            if squared_norm == 0 or upper_bound - bound <= 1e-12:
                best_pi[:] = pi
                break
            # Polyak ascent with a decaying cap proportional to mean edge length.
            remaining = 1.0 - iteration / steps
            step = min(mean * 0.25, (upper_bound - bound) / squared_norm)
            step *= 0.2 + 1.6 * remaining
            for v in range(n):
                pi[v] += step * (degrees[v] - 2)
        best_pi *= scale

    # Rebuild the certificate at the chosen potentials on the original matrix.
    # The grid used during ascent never enters the reported weights or excesses.
    lower, parent, parent_weight, depth, roots, threshold, _ = _minimum_one_tree(dmat, best_pi)
    levels = 1
    while (1 << levels) <= n - 1:
        levels += 1
    ancestors = np.empty((levels, n), dtype=np.int64)
    max_weights = np.full((levels, n), -np.inf)
    mst = np.empty((n - 2, 2), dtype=np.int64)
    for v in range(n):
        ancestors[0, v] = v if parent[v] < 0 else parent[v]
        max_weights[0, v] = parent_weight[v]
        if v >= 2:
            mst[v - 2, 0] = parent[v]
            mst[v - 2, 1] = v
    for level in range(1, levels):
        for v in range(n):
            midpoint = ancestors[level - 1, v]
            ancestors[level, v] = ancestors[level - 1, midpoint]
            max_weights[level, v] = max(max_weights[level - 1, v], max_weights[level - 1, midpoint])

    root_edges = np.zeros((2, 2), dtype=np.int64)
    root_edges[:, 1] = roots
    return best_pi, lower, mst, root_edges, ancestors, max_weights, depth, threshold


_compute_held_karp_1tree_compiled = _compile(_compute_held_karp_1tree)


@register_jitable
def _edge_excess(dmat, u, v, pi, ancestors, max_weights, depth, root_threshold):
    if u == v:
        return 0.0
    weight = dmat[u, v] + (pi[u] + pi[v])
    if u == 0 or v == 0:
        # Forcing a root edge replaces at most the heavier selected root edge.
        return max(0.0, weight - root_threshold)
    if depth[u] < depth[v]:
        u, v = v, u
    beta = -np.inf
    difference = depth[u] - depth[v]
    for level in range(len(ancestors)):
        if difference & (1 << level):
            beta = max(beta, max_weights[level, u])
            u = ancestors[level, u]
    if u != v:
        for level in range(len(ancestors) - 1, -1, -1):
            if ancestors[level, u] != ancestors[level, v]:
                beta = max(beta, max_weights[level, u], max_weights[level, v])
                u, v = ancestors[level, u], ancestors[level, v]
        beta = max(beta, max_weights[0, u], max_weights[0, v])
    return max(0.0, weight - beta)


_edge_excess_compiled = _compile(_edge_excess)


def _edge_excesses(dmat, edges, pi, ancestors, max_weights, depth, root_threshold):
    excesses = np.empty(len(edges))
    for i in range(len(edges)):
        u, v = edges[i]
        excesses[i] = _edge_excess(dmat, u, v, pi, ancestors, max_weights, depth, root_threshold)
    return excesses


_edge_excesses_compiled = _compile(_edge_excesses)


@dataclass(frozen=True)
class OneTreeDual:
    """A minimum 1-tree at the best potentials and its binary-lifting index."""

    pi: np.ndarray
    lower_bound: float
    mst_edges: np.ndarray
    root_edges: np.ndarray
    ancestors: np.ndarray
    max_weights: np.ndarray
    depth: np.ndarray
    root_threshold: float

    def edge_excess(self, dmat, u, v, *, use_numba=True):
        """Return the exact forced-inclusion excess of an edge in O(log n)."""
        run = _edge_excess_compiled if use_numba else _edge_excess
        return run(dmat, u, v, self.pi, self.ancestors, self.max_weights, self.depth, self.root_threshold)

    def edge_excesses(self, dmat, edges, *, use_numba=True):
        """Return forced-inclusion excesses for an array of (u, v) city pairs."""
        run = _edge_excesses_compiled if use_numba else _edge_excesses
        return run(
            dmat, np.asarray(edges, dtype=np.int64).reshape(-1, 2),
            self.pi, self.ancestors, self.max_weights, self.depth, self.root_threshold,
        )


def compute_held_karp_1tree(dmat, steps=35, *, use_numba=True):
    """Run scale-equivariant Held–Karp ascent and index the resulting 1-tree."""
    distances = np.asarray(dmat, dtype=np.float64)
    if distances.ndim != 2 or distances.shape[0] != distances.shape[1] or len(distances) < 3:
        raise ValueError("a 1-tree requires a square distance matrix with at least three cities")
    if steps < 0:
        raise ValueError("steps must be nonnegative")
    run = _compute_held_karp_1tree_compiled if use_numba else _compute_held_karp_1tree
    return OneTreeDual(*run(distances, steps))


@register_jitable
def _edge_cost(dmat, penalty_mat, lam, u, v):
    if penalty_mat is None:
        return dmat[u, v]
    return dmat[u, v] + lam * penalty_mat[u, v]


@register_jitable
def _two_opt_delta(tour, dmat, penalty_mat, lam, i, j):
    n = len(tour)
    a, b = tour[i], tour[(i + 1) % n]
    c, d = tour[j], tour[(j + 1) % n]
    return (
        _edge_cost(dmat, penalty_mat, lam, a, c) + _edge_cost(dmat, penalty_mat, lam, b, d)
        - _edge_cost(dmat, penalty_mat, lam, a, b) - _edge_cost(dmat, penalty_mat, lam, c, d)
    )


@register_jitable
def _or_opt_delta(tour, dmat, penalty_mat, lam, first, last, insert):
    left, right = tour[insert], tour[(insert + 1) % len(tour)]
    return (
        _edge_cost(dmat, penalty_mat, lam, left, first) + _edge_cost(dmat, penalty_mat, lam, last, right)
        - _edge_cost(dmat, penalty_mat, lam, left, right)
    )


def _knn_local_search(tour, dmat, knn, penalty_mat, lam, max_passes):
    current = tour.copy()
    n = len(current)
    if n < 4:
        return current
    position = np.empty(n, dtype=np.int64)
    scratch = np.empty_like(current)
    tolerance = np.max(dmat) * 1e-12
    for _ in range(max_passes):
        for i in range(n):
            position[current[i]] = i

        best = 0.0
        start, stop = -1, -1
        for i in range(n):
            for neighbor in knn[current[i]]:
                if neighbor < 0:
                    break
                j = position[neighbor]
                if j <= i + 1 or j - i == n - 1:
                    continue
                # The candidate edge can join either the two heads or the two tails.
                delta = _two_opt_delta(current, dmat, penalty_mat, lam, i, j)
                if delta < best - tolerance:
                    best, start, stop = delta, i, j
                a, b = (i - 1) % n, (j - 1) % n
                delta = _two_opt_delta(current, dmat, penalty_mat, lam, a, b)
                if delta < best - tolerance:
                    best, start, stop = delta, min(a, b), max(a, b)
        if start >= 0:
            lo, hi = start + 1, stop
            while lo < hi:
                current[lo], current[hi] = current[hi], current[lo]
                lo += 1
                hi -= 1
            continue

        best_length, best_start, best_insert = 0, -1, -1
        for length in range(1, min(3, n - 2) + 1):
            for i in range(n):
                previous = (i - 1) % n
                after = (i + length) % n
                first, last = current[i], current[(after - 1) % n]
                old_left, old_right = current[previous], current[after]
                remove_delta = (
                    _edge_cost(dmat, penalty_mat, lam, old_left, old_right)
                    - _edge_cost(dmat, penalty_mat, lam, old_left, first)
                    - _edge_cost(dmat, penalty_mat, lam, last, old_right)
                )
                for neighbor in knn[first]:
                    if neighbor < 0:
                        break
                    j = position[neighbor]
                    if j == previous or (j - i) % n < length:
                        continue
                    delta = remove_delta + _or_opt_delta(current, dmat, penalty_mat, lam, first, last, j)
                    if delta < best - tolerance:
                        best, best_length, best_start, best_insert = delta, length, i, j
                for neighbor in knn[last]:
                    if neighbor < 0:
                        break
                    j = (position[neighbor] - 1) % n
                    if j == previous or (j - i) % n < length:
                        continue
                    delta = remove_delta + _or_opt_delta(current, dmat, penalty_mat, lam, first, last, j)
                    if delta < best - tolerance:
                        best, best_length, best_start, best_insert = delta, length, i, j
        if best_length == 0:
            break

        cursor = 0
        for i in range(n):
            if (i - best_start) % n >= best_length:
                scratch[cursor] = current[i]
                cursor += 1
                if i == best_insert:
                    for offset in range(best_length):
                        scratch[cursor] = current[(best_start + offset) % n]
                        cursor += 1
        current, scratch = scratch, current
    return current


_knn_local_search_compiled = _compile(_knn_local_search)


def knn_local_search(tour, dmat, knn, penalty_mat=None, lam=0.0, max_passes=100, *, use_numba=True):
    """Descend until candidate-neighborhood optimal or out of passes.

    A 2-opt move requires either added edge to be a candidate. An Or-opt
    relocation of a chain of length 1–3 requires either edge that attaches
    the chain at its new position to be a candidate.
    """
    if max_passes < 0:
        raise ValueError("max_passes must be nonnegative")
    run = _knn_local_search_compiled if use_numba else _knn_local_search
    return run(
        np.asarray(tour, dtype=np.int64), np.asarray(dmat, dtype=np.float64), knn,
        penalty_mat, lam, max_passes,
    )


def _double_bridge_kick(tour, rng_ints):
    n = len(tour)
    if n < 4:
        return tour.copy()
    cuts = np.sort(rng_ints)
    if len(cuts) != 4 or cuts[0] < 0 or cuts[-1] >= n:
        raise ValueError("double bridge needs four in-range cut indices")
    a, b, c, d = cuts
    if a == b or b == c or c == d:
        raise ValueError("double bridge cut indices must be distinct")
    result = np.empty_like(tour)
    cursor = 0
    # Each cut is the index of a deleted edge's tail. Keep the first vertex
    # at the start and reverse the order of the three interior segments.
    for start, stop in ((0, a + 1), (c + 1, d + 1), (b + 1, c + 1), (a + 1, b + 1), (d + 1, n)):
        for i in range(start, stop):
            result[cursor] = tour[i]
            cursor += 1
    return result


_double_bridge_kick_compiled = _compile(_double_bridge_kick)


def double_bridge_kick(tour, rng_ints, *, use_numba=True):
    """Apply a deterministic double bridge at four distinct tour-edge indices."""
    run = _double_bridge_kick_compiled if use_numba else _double_bridge_kick
    return run(np.asarray(tour, dtype=np.int64), np.asarray(rng_ints, dtype=np.int64))
