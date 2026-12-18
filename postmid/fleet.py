"""Integer two-route projection for the classic SISR exact-fleet initializer."""
from __future__ import annotations

import math
import random
from time import perf_counter

from agent_skill_loop.interface_design import _sisr_kernels as legacy
from agent_skill_loop.interface_design import cvrp_sisr_v2 as cv


def balanced_split(nodes, weights):
    """Best balanced positive split. Caller supplies positive integer demands.

    For W=sum(weights), maximize attainable left load up to floor(W/2).
    This minimizes total positive overload even if W > 2Q. Equal choices
    prefer earlier nodes in the supplied order.
    """
    if len(nodes) < 2:
        raise ValueError("two nonempty groups required")
    half = sum(weights[v] for v in nodes) // 2
    mask = (1 << (half + 1)) - 1
    reach = [1]
    for v in nodes:
        reach.append((reach[-1] | (reach[-1] << weights[v])) & mask)
    load = remaining = reach[-1].bit_length() - 1
    a, b = [], []
    for i in reversed(range(len(nodes))):
        v = nodes[i]
        if reach[i] >> remaining & 1:
            b.append(v)
        else:
            a.append(v)
            remaining -= weights[v]
    return a, b, load


def _order(bins, weights, d, spatial, deadline):
    # Same-demand substitutions preserve the entire load vector.
    pool = {}
    for row in bins:
        for v in row:
            pool.setdefault(weights[v], []).append(v)
    result = [[] for _ in bins]
    for i, row in enumerate(bins):
        if perf_counter() >= deadline:
            return None
        tour = result[i]
        for node in sorted(row, key=weights.__getitem__, reverse=True):
            if spatial:
                choices = pool[weights[node]]
                if tour and len(choices) > 1:
                    node = min(choices, key=lambda v: d[tour[-1], v])
                else:
                    node = choices[-1]
                choices.remove(node)
            _, p = legacy._best_insert(tour, node, d)
            tour.insert(p, node)
    return result


def project(d, demands, capacity, k, *, seed, deadline=math.inf,
            spatial=True, restarts=4, steps=1500, log=None):
    """Bounded fallback. No partial return on failure, no feasibility inference."""
    log = {} if log is None else log
    log.update(pair_steps=0, starts=0)
    if not (1 <= k < len(demands) and demands[0] == 0
            and 0 < capacity <= 100_000 and capacity == int(capacity)
            and all(0 < x <= capacity and x == int(x) for x in demands[1:])):
        return None
    w = list(map(int, demands))
    q = int(capacity)
    if sum(w) > k * q:
        return None
    rng = random.Random(seed)
    for r in range(restarts):
        if perf_counter() >= deadline:
            return None
        log['starts'] += 1
        bins, loads = [[] for _ in range(k)], [0] * k
        # Largest first, jitter on later starts.
        for v in sorted(range(1, len(w)), key=lambda v: -w[v] - (rng.random()*5 if r else 0)):
            i = min(range(k), key=loads.__getitem__)
            bins[i].append(v)
            loads[i] += w[v]
        for step in range(steps + 1):
            if perf_counter() >= deadline:
                return None
            bad = [i for i, x in enumerate(loads) if x > q]
            if not bad:
                return _order(bins, w, d, spatial, deadline)
            if step == steps:
                break
            i = rng.choice(bad) if step % 4 != 3 else rng.randrange(k)
            slack = [j for j, x in enumerate(loads) if x < q and j != i]
            j = rng.choice(slack) if slack and step % 3 else (i + rng.randrange(1, k)) % k
            nodes = bins[i] + bins[j]
            rng.shuffle(nodes)
            a, b, z = balanced_split(nodes, w)
            bins[i], bins[j] = a, b
            loads[i], loads[j] = z, loads[i] + loads[j] - z
            log['pair_steps'] += 1
    return None

MODES = ("original", "extend", "late", "early")


def solve_exact(d, demands, capacity, k, *, mode="original", seed=121296,
                deadline=math.inf, branch_ms=100, extra_ms=50, max_iterations=120,
                log=None, on_initial=None):
    """Run native SISR. Only the final initial-packing stage is interchangeable.

    Deadline is absolute perf_counter time. As in the underlying solver it is
    cooperative. Original retains the historical 200k DFS states, no time cap.
    Extend/late share min(200k states, branch_ms) and the same extra_ms.
    Early tries the same pair budget before the capped DFS.
    """
    if mode not in MODES or not all(math.isfinite(x) and x >= 0 for x in (branch_ms, extra_ms)):
        raise ValueError("invalid fleet options")
    log = {} if log is None else log
    log.update(mode=mode, pair_ms=0., dfs_ms=0., pair_ok=False, branch_called=False)

    def branch(routes, target, weights, q, scaled, distance):
        log["branch_called"] = True

        def pair():
            start = perf_counter()
            result = project(distance, weights, q, target, seed=seed,
                             deadline=min(deadline, start + extra_ms / 1000), log=log)
            log["pair_ms"] = (perf_counter() - start) * 1000
            log["pair_ok"] = result is not None
            return result

        if mode == "early":
            result = pair()
            if result is not None:
                return result
        start = perf_counter()
        end = min(deadline, start + branch_ms / 1000)
        extended = False

        def keep(remaining):
            nonlocal end, extended
            now = perf_counter()
            if not extended and (remaining <= 0 or now >= end):
                if mode != "extend":
                    return False
                extended = True
                end = min(deadline, now + extra_ms / 1000)
            return now < end

        packed = legacy._branch_pack(routes, target, weights, q, scaled, distance,
                                     continue_search=None if mode == "original" else keep)
        log["dfs_ms"] = (perf_counter() - start) * 1000
        log["extended"] = extended
        if packed is None and mode == "late":
            return pair()
        return packed

    def repair(routes, distance, w, q, target):
        return legacy.repair_exact_k(routes, distance, w, q, target, branch_pack=branch)

    budget = None if deadline == math.inf else max(0., (deadline - perf_counter()) * 1000)
    return cv.run_sisr_v2(d, demands, capacity, target_k=k, fleet_mode="exact_k", seed=seed,
                          time_budget_ms=budget, max_iterations=max_iterations,
                          initial_repair=repair, on_initial=on_initial)
