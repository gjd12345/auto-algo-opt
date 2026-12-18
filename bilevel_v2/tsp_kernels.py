"""Compiled high-speed Numba kernels for TSP multi-start, incremental DLB local search, and math-guided ILS."""
from __future__ import annotations

import numpy as np
from numba import njit


@njit(nogil=True)
def tour_cost(dmat: np.ndarray, tour: np.ndarray) -> float:
    n = len(tour)
    s = 0.0
    for i in range(n - 1):
        s += dmat[tour[i], tour[i + 1]]
    s += dmat[tour[n - 1], tour[0]]
    return s


@njit(nogil=True)
def build_pos(tour: np.ndarray) -> np.ndarray:
    n = len(tour)
    pos = np.empty(n, np.int64)
    for i in range(n):
        pos[tour[i]] = i
    return pos


@njit(nogil=True)
def tour_edge_distance(tour_a: np.ndarray, tour_b: np.ndarray) -> float:
    """Symmetric undirected edge distance 1 - |E(A) cap E(B)| / n."""
    n = len(tour_a)
    if n <= 3:
        return 0.0
    pos_b = build_pos(tour_b)
    shared = 0
    for i in range(n):
        u = tour_a[i]
        v = tour_a[(i + 1) % n]
        pb = pos_b[u]
        if tour_b[(pb + 1) % n] == v or tour_b[(pb - 1 + n) % n] == v:
            shared += 1
    return 1.0 - shared / float(n)


@njit(nogil=True)
def nn_tour_from(dmat: np.ndarray, start: int) -> np.ndarray:
    n = len(dmat)
    used = np.zeros(n, np.bool_)
    tour = np.empty(n, np.int64)
    cur = start
    used[cur] = True
    tour[0] = cur
    for i in range(1, n):
        best = -1
        bd = np.inf
        row = dmat[cur]
        for j in range(n):
            if not used[j] and row[j] < bd:
                bd = row[j]
                best = j
        used[best] = True
        tour[i] = best
        cur = best
    return tour


@njit(nogil=True)
def greedy_edge_tour(dmat: np.ndarray, neighbors: np.ndarray, priority: np.ndarray, use_priority: bool) -> np.ndarray:
    """Build a degree-2 greedy tour from candidate edges ordered by priority (alpha) or distance."""
    n = len(dmat)
    k = neighbors.shape[1]
    cap = n * k
    eu = np.empty(cap, np.int64)
    ev = np.empty(cap, np.int64)
    key = np.empty(cap, np.float64)
    cnt = 0
    for u in range(n):
        for t in range(k):
            v = neighbors[u, t]
            if v < 0:
                break
            if u < v:
                eu[cnt] = u
                ev[cnt] = v
                if use_priority:
                    key[cnt] = priority[u, v] + 1e-9 * dmat[u, v]
                else:
                    key[cnt] = dmat[u, v]
                cnt += 1
    order = np.argsort(key[:cnt])
    deg = np.zeros(n, np.int64)
    adj = np.full((n, 2), -1, np.int64)
    parent = np.arange(n, dtype=np.int64)
    used = 0
    for oi in range(cnt):
        idx = order[oi]
        u = eu[idx]
        v = ev[idx]
        if deg[u] >= 2 or deg[v] >= 2:
            continue
        ru = u
        while parent[ru] != ru:
            parent[ru] = parent[parent[ru]]
            ru = parent[ru]
        rv = v
        while parent[rv] != rv:
            parent[rv] = parent[parent[rv]]
            rv = parent[rv]
        if ru == rv and used < n - 1:
            continue
        adj[u, deg[u]] = v
        deg[u] += 1
        adj[v, deg[v]] = u
        deg[v] += 1
        if ru != rv:
            parent[ru] = rv
        used += 1
        if used == n - 1:
            break
    ends = np.empty(n, np.int64)
    n_ends = 0
    for i in range(n):
        if deg[i] < 2:
            ends[n_ends] = i
            n_ends += 1
    while n_ends > 1:
        bi = 0
        bj = 1
        bd = np.inf
        for a in range(n_ends):
            ua = ends[a]
            ra = ua
            while parent[ra] != ra:
                parent[ra] = parent[parent[ra]]
                ra = parent[ra]
            for b in range(a + 1, n_ends):
                ub = ends[b]
                rb = ub
                while parent[rb] != rb:
                    parent[rb] = parent[parent[rb]]
                    rb = parent[rb]
                if ra == rb and n_ends > 2:
                    continue
                dd = dmat[ua, ub]
                if dd < bd:
                    bd = dd
                    bi = a
                    bj = b
        u = ends[bi]
        v = ends[bj]
        adj[u, deg[u]] = v
        deg[u] += 1
        adj[v, deg[v]] = u
        deg[v] += 1
        ru = u
        while parent[ru] != ru:
            ru = parent[ru]
        rv = v
        while parent[rv] != rv:
            rv = parent[rv]
        if ru != rv:
            parent[ru] = rv
        n_ends = 0
        for i in range(n):
            if deg[i] < 2:
                ends[n_ends] = i
                n_ends += 1
    tour = np.empty(n, np.int64)
    vis = np.zeros(n, np.bool_)
    cur = 0
    tour[0] = 0
    vis[0] = True
    for i in range(1, n):
        nxt = -1
        for slot in range(2):
            cand = adj[cur, slot]
            if cand >= 0 and not vis[cand]:
                nxt = cand
                break
        if nxt < 0:
            for j in range(n):
                if not vis[j]:
                    nxt = j
                    break
        tour[i] = nxt
        vis[nxt] = True
        cur = nxt
    return tour


@njit(inline="always")
def _reverse_range(tour: np.ndarray, pos: np.ndarray, start: int, stop: int) -> None:
    """Reverse cyclic index range [start..stop] (inclusive, start <= stop) in place."""
    n = len(tour)
    while start < stop:
        l = start % n
        r = stop % n
        a = tour[l]
        b = tour[r]
        tour[l] = b
        tour[r] = a
        pos[a] = r
        pos[b] = l
        start += 1
        stop -= 1


@njit(nogil=True)
def _two_opt_at(tour: np.ndarray, pos: np.ndarray, dmat: np.ndarray,
                neighbors: np.ndarray, active: np.ndarray, a: int, tol: float) -> bool:
    n = len(tour)
    i = pos[a]
    for direction in (1, -1):
        b = tour[(i + direction) % n]
        dab = dmat[a, b]
        for t in range(neighbors.shape[1]):
            c = neighbors[a, t]
            if c < 0:
                break
            j = pos[c]
            d = tour[(j + direction) % n]
            if c == b or d == a:
                continue
            if dmat[a, c] + dmat[b, d] < dab + dmat[c, d] - tol:
                offset = (j - i) % n
                start = i + 1 if direction == 1 else i
                _reverse_range(tour, pos, start, start + offset - 1)
                active[a] = True
                active[b] = True
                active[c] = True
                active[d] = True
                return True
    return False


@njit(nogil=True)
def _or_opt_at(tour: np.ndarray, pos: np.ndarray, dmat: np.ndarray,
               neighbors: np.ndarray, active: np.ndarray, anchor: int, tol: float) -> bool:
    """In-place zero-allocation Or-opt (lengths 1..3, forward and reversed)."""
    n = len(tour)
    k = neighbors.shape[1]
    for length in range(1, min(3, n - 3) + 1):
        for endpoint in (0, 1):
            if endpoint == 1 and length == 1:
                continue
            start = (pos[anchor] - endpoint * (length - 1)) % n
            a = tour[start]
            b = tour[(start + length - 1) % n]
            left = tour[(start - 1) % n]
            right = tour[(start + length) % n]
            removed = dmat[left, a] + dmat[b, right] - dmat[left, right]
            if removed <= tol:
                continue
            for t in range(k):
                v = neighbors[anchor, t]
                if v < 0:
                    break
                offset = (pos[v] - endpoint - start) % n
                if offset < length or offset >= n - 1:
                    continue
                c = tour[(start + offset) % n]
                d = tour[(start + offset + 1) % n]
                dcd = dmat[c, d]
                ins_fwd = dmat[c, a] + dmat[b, d] - dcd
                ins_rev = dmat[c, b] + dmat[a, d] - dcd if length > 1 else np.inf
                if ins_fwd <= ins_rev:
                    if ins_fwd < removed - tol:
                        # Move [start..start+length-1] after start+offset keeping orientation
                        _reverse_range(tour, pos, start, start + length - 1)
                        _reverse_range(tour, pos, start + length, start + offset)
                        _reverse_range(tour, pos, start, start + offset)
                        active[a] = True; active[b] = True
                        active[left] = True; active[right] = True
                        active[c] = True; active[d] = True
                        return True
                else:
                    if ins_rev < removed - tol:
                        # Move [start..start+length-1] after start+offset REVERSED:
                        # reverse middle [start+length..start+offset], then reverse full [start..start+offset]
                        _reverse_range(tour, pos, start + length, start + offset)
                        _reverse_range(tour, pos, start, start + offset)
                        active[a] = True; active[b] = True
                        active[left] = True; active[right] = True
                        active[c] = True; active[d] = True
                        return True
    return False


@njit(nogil=True)
def _three_opt_at(tour: np.ndarray, pos: np.ndarray, dmat: np.ndarray,
                  neighbors: np.ndarray, active: np.ndarray, a: int, tol: float, k3: int) -> bool:
    """Fast candidate 3-opt WITHOUT requiring 3rd edge membership in candidate mask."""
    n = len(tour)
    if n < 6:
        return False
    i = pos[a]
    b = tour[(i + 1) % n]
    dab = dmat[a, b]
    lim = min(k3, neighbors.shape[1])
    for t1 in range(lim):
        v = neighbors[a, t1]
        if v < 0:
            break
        v_off = (pos[v] - i) % n
        if v_off < 2 or v_off == n - 1:
            continue
        dav = dmat[a, v]
        if dav >= dab + 1e-12 and t1 >= 8:
            # Skip unpromising distant first edges after top-8 alpha candidates
            continue
        for t2 in range(lim):
            w = neighbors[b, t2]
            if w < 0:
                break
            w_off = (pos[w] - i) % n
            # Allow w_off == n - 1 because mode 2 uses k = w_off - 1 = n - 2 (valid when j <= n - 4).
            if w_off < 2:
                continue
            dbw = dmat[b, w]
            for mode in range(4):
                if mode == 0:    # X rev, Y rev: (a,c)+(b,e)+(d,f) -> v=c, w=e
                    j = v_off; k = w_off
                elif mode == 1:  # Y, X: (a,d)+(e,b)+(c,f) -> v=d, w=e
                    j = v_off - 1; k = w_off
                elif mode == 2:  # Y, X rev: (a,d)+(b,f)+(c,e) -> v=d, w=f
                    j = v_off - 1; k = w_off - 1
                else:            # Y rev, X: (a,e)+(d,b)+(c,f) -> v=e, w=d
                    j = w_off - 1; k = v_off
                if j < 2 or k < j + 2 or k >= n - 1:
                    continue
                c = tour[(i + j) % n]
                d = tour[(i + j + 1) % n]
                e = tour[(i + k) % n]
                f = tour[(i + k + 1) % n]
                if mode == 0:
                    x, y = d, f
                elif mode == 2:
                    x, y = c, e
                else:
                    x, y = c, f
                removed = dab + dmat[c, d] + dmat[e, f]
                if dav + dbw + dmat[x, y] < removed - tol:
                    if mode != 2:
                        _reverse_range(tour, pos, i + 1, i + j)
                    if mode != 3:
                        _reverse_range(tour, pos, i + j + 1, i + k)
                    if mode != 0:
                        _reverse_range(tour, pos, i + 1, i + k)
                    active[a] = True; active[b] = True
                    active[c] = True; active[d] = True
                    active[e] = True; active[f] = True
                    return True
    return False


@njit(nogil=True)
def local_search_dlb(
    dmat: np.ndarray,
    tour: np.ndarray,
    neighbors: np.ndarray,
    active: np.ndarray,
    tol: float,
    use_or_opt: bool,
    use_three_opt: bool,
    max_passes: int = 40,
    k3: int = 12,
) -> int:
    """In-place incremental Don't-Look-Bits descent (2-opt + Or-opt + optional 3-opt)."""
    n = len(tour)
    if n < 4:
        return 0
    pos = build_pos(tour)
    moves = 0
    for _ in range(max_passes):
        changed = False
        for a in range(n):
            if not active[a]:
                continue
            if _two_opt_at(tour, pos, dmat, neighbors, active, a, tol):
                changed = True
                moves += 1
            elif use_or_opt and _or_opt_at(tour, pos, dmat, neighbors, active, a, tol):
                changed = True
                moves += 1
            elif use_three_opt and _three_opt_at(tour, pos, dmat, neighbors, active, a, tol, k3):
                changed = True
                moves += 1
            else:
                active[a] = False
        if not changed:
            break
    return moves


@njit(nogil=True)
def kick_double_bridge(tour: np.ndarray, c0: int, c1: int, c2: int, c3: int) -> tuple[np.ndarray, np.ndarray]:
    """Standard 4-cut double-bridge perturbation (c0 < c1 < c2 < c3). Returns (new_tour, touched_cities)."""
    n = len(tour)
    out = np.empty(n, np.int64)
    idx = 0
    for t in range(0, c0):
        out[idx] = tour[t]; idx += 1
    for t in range(c2, c3):
        out[idx] = tour[t]; idx += 1
    for t in range(c1, c2):
        out[idx] = tour[t]; idx += 1
    for t in range(c0, c1):
        out[idx] = tour[t]; idx += 1
    for t in range(c3, n):
        out[idx] = tour[t]; idx += 1
    touched = np.empty(8, np.int64)
    touched[0] = tour[(c0 - 1) % n]; touched[1] = tour[c0 % n]
    touched[2] = tour[(c1 - 1) % n]; touched[3] = tour[c1 % n]
    touched[4] = tour[(c2 - 1) % n]; touched[5] = tour[c2 % n]
    touched[6] = tour[(c3 - 1) % n]; touched[7] = tour[c3 % n]
    return out, touched


@njit(nogil=True)
def kick_segment_swap(tour: np.ndarray, c0: int, c1: int, c2: int) -> tuple[np.ndarray, np.ndarray]:
    """3-cut adjacent segment swap A-B-C-D -> A-C-B-D (c0 < c1 < c2). Returns (new_tour, touched_cities)."""
    n = len(tour)
    out = np.empty(n, np.int64)
    idx = 0
    for t in range(0, c0):
        out[idx] = tour[t]; idx += 1
    for t in range(c1, c2):
        out[idx] = tour[t]; idx += 1
    for t in range(c0, c1):
        out[idx] = tour[t]; idx += 1
    for t in range(c2, n):
        out[idx] = tour[t]; idx += 1
    touched = np.empty(6, np.int64)
    touched[0] = tour[(c0 - 1) % n]; touched[1] = tour[c0 % n]
    touched[2] = tour[(c1 - 1) % n]; touched[3] = tour[c1 % n]
    touched[4] = tour[(c2 - 1) % n]; touched[5] = tour[c2 % n]
    return out, touched


@njit(nogil=True)
def build_geometric_knn_fast(dmat: np.ndarray, k: int) -> np.ndarray:
    """Symmetric geometric k-NN candidate list (fast insertion top-k, symmetric union)."""
    n = len(dmat)
    kk = min(k, n - 1)
    directed = np.empty((n, kk), np.int64)
    for u in range(n):
        cnt = 0
        row = dmat[u]
        for v in range(n):
            if u == v:
                continue
            dv = row[v]
            idx = min(kk - 1, cnt)
            if cnt == kk and dv >= row[directed[u, idx]]:
                continue
            while idx > 0 and dv < row[directed[u, idx - 1]]:
                directed[u, idx] = directed[u, idx - 1]
                idx -= 1
            directed[u, idx] = v
            if cnt < kk:
                cnt += 1
    present = np.zeros((n, n), np.bool_)
    deg = np.zeros(n, np.int64)
    for u in range(n):
        for t in range(kk):
            v = directed[u, t]
            if not present[u, v]:
                present[u, v] = True
                present[v, u] = True
                deg[u] += 1
                deg[v] += 1
    max_d = int(deg.max()) if n > 0 else 0
    neighbors = np.full((n, max_d), -1, np.int64)
    deg[:] = 0
    for u in range(n):
        for t in range(kk):
            v = directed[u, t]
            if present[u, v]:
                neighbors[u, deg[u]] = v
                deg[u] += 1
                present[u, v] = False
        for v in range(n):
            if present[u, v]:
                neighbors[u, deg[u]] = v
                deg[u] += 1
    return neighbors
