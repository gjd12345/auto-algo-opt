"""Compiled free-fleet SISR repair for the two trusted built-in score families."""
import numpy as np
from numba import njit
from agent_skill_loop.interface_design import _sisr_v2_kernels as kernels


@njit(cache=True, nogil=True)
def _pick(f, destinations, n, loads, penalty, generated, radius, opening, scores):
    low, high = np.inf, -np.inf
    for j in range(n):
        v = .7 * f[j, 1] - f[j, 0]
        if generated:
            v = v + radius * f[j, 3] - .3 * f[j, 5] + opening * f[j, 7]
        added = f[j, 6] - max(0., loads[destinations[j]] - 1.)
        v -= penalty * added
        if not np.isfinite(v):
            raise ValueError("nonfinite repair score")
        scores[j] = v
        low = min(low, v)
        high = max(high, v)
    # Same centering, binary64 decimal quantization and first-maximum tie
    # breaker as the generic hook. No fastmath or fused multiply-add.
    center = .5 * low + .5 * high
    scale = max(high - center, center - low)
    if scale == 0.:
        return 0
    # np.round(z, 12) uses rint(z*1e12)/1e12. Division is retained for ties.
    best = -np.inf
    choice = 0
    for j in range(n):
        z = (scores[j] - center) / scale
        value = np.rint(z * 1.e12) / 1.e12
        if value > best:
            best, choice = value, j
    return choice


@njit(cache=True, nogil=True)
def _repair(matrix, sizes, touched, loads, outer, count, pending, d, weights,
            radii, penalty, generated, radius, opening, split_mode, quota):
    q, slots = len(pending), len(sizes)
    alive = np.ones(q, dtype=np.bool_)
    deltas = np.empty((q, slots))
    positions = np.empty((q, slots), dtype=np.int64)
    features = np.empty((4 * q, 9))
    customers = np.empty(4 * q, dtype=np.int64)
    destinations = np.empty(4 * q, dtype=np.int64)
    scores = np.empty(4 * q)
    singleton = 2. * d[0, pending]
    for dst in range(count):
        kernels.refresh_insertions(d, weights, pending, alive, matrix[dst, :sizes[dst]],
                                   loads[dst], dst, kernels.MAX_LOAD, deltas, positions)
    total = 0
    start_count = count
    for step in range(q):
        n = kernels.insertion_actions(deltas, alive, pending, singleton, loads, outer,
                                      weights, radii, count, 0, penalty, features,
                                      customers, destinations)
        if not n:
            raise ValueError("no permitted repair")
        total += n
        # The quota only limits the bonus, never feasibility. Classic may still open.
        guide = generated
        if generated and split_mode == 1:
            guide = count-start_count < quota
        elif generated and split_mode == 2:
            guide = q-step <= quota
        elif generated and split_mode == 3:
            guide = ((step+1)*quota)//q > (step*quota)//q
        chosen = _pick(features, destinations, n, loads, penalty, guide,
                       radius, opening, scores)
        idx, dst = customers[chosen], destinations[chosen]
        u = pending[idx]
        alive[idx] = False
        if dst == count:
            count += 1
            pos = 0
        else:
            pos = positions[idx, dst]
            for k in range(sizes[dst], pos, -1):
                matrix[dst, k] = matrix[dst, k - 1]
        matrix[dst, pos] = u
        sizes[dst] += 1
        touched[dst] = True
        loads[dst] += weights[u]
        outer[dst] = max(outer[dst], radii[u])
        if step + 1 < q:
            kernels.refresh_insertions(d, weights, pending, alive, matrix[dst, :sizes[dst]],
                                       loads[dst], dst, kernels.MAX_LOAD, deltas, positions)
    return count, total


def fast_recreate(routes, removed, dirty, d, weights, radii, penalty, generated,
                  radius, opening, split_mode=0, quota=0):
    """Return (new route count, action count). Caller checks deadline around this call.

    Assumes the strong free-fleet solver's valid 1-based customer indices and
    nonempty retained routes. Computation runs on private buffers, so a kernel
    exception leaves both candidate and dirty set untouched for fallback.
    """
    q, start = len(removed), len(routes)
    if not q:
        return 0, 0
    slots = start + q + 1
    matrix = np.empty((slots, max(map(len, routes), default=0) + q), dtype=np.int64)
    sizes = np.zeros(slots, dtype=np.int64)
    loads, outer = np.zeros(slots), np.zeros(slots)
    touched = np.zeros(slots, dtype=np.bool_)
    for j, row in enumerate(routes):
        sizes[j] = len(row)
        seq = matrix[j, :len(row)]
        seq[:] = row
        # Preserve NumPy's pairwise sum order, even near load thresholds.
        loads[j], outer[j] = weights[seq].sum(), radii[seq].max()
    count, total = _repair(matrix, sizes, touched, loads, outer, start,
                           np.asarray(removed, dtype=np.int64), d, weights, radii,
                           float(penalty), bool(generated), float(radius), float(opening),int(split_mode),int(quota))
    edits = [(int(j), matrix[j, :sizes[j]].tolist()) for j in np.flatnonzero(touched)]
    for j, row in edits:
        if j < start:
            routes[j] = row
        else:
            routes.append(row)
        dirty.add(j)
    return count - start, total

