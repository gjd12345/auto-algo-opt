"""Stabilize the search metric only. Verify costs and dual on unrounded input."""
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import sys

import numpy as np

from .tsp import dev, solve, tsp, verify, compute_tsp_distance_matrix


def canonical(d):
    d = tsp._distance_matrix(d)
    unit = float(d.max()) or 1.
    grid = 1 << 36
    return np.rint(d / unit * grid) / grid, unit


def certify(d, pi, unit):
    return tsp.kernels.compute_held_karp_alpha_graph(d, pi=pi * unit)


def stabilized(d, hook=None, **kwargs):
    """Scores and guidance on relative grid, final objective on original distances."""
    q, scale = canonical(d)
    tour, meta = tsp.tsp_v2_alpha_gls(q, hook, **kwargs)
    graph = tsp.kernels.compute_held_karp_alpha_graph(q)
    certificate = certify(d, graph.pi, scale)
    return tour, {**meta, "best_cost": verify(d, tour),
                  "diagnostics": {"grid": meta["diagnostics"], "L_1T": certificate.lower_bound}}


def record(d, stable):
    q, unit = canonical(d) if stable else (d, 1.)
    graph = tsp.kernels.compute_held_karp_alpha_graph(q)
    _, tour, actions = solve(q, 0, None, True)
    c = certify(d, graph.pi, unit)
    cost = verify(d, tour)
    assert c.lower_bound <= cost * (1. + 1.e-12)
    return graph, unit, tour, actions, c.lower_bound, cost


def check(case):
    name, d = case
    out = []
    for stable in [False, True]:
        g, unit, tour, actions, lower, cost = record(d, stable)
        for r in (8., .1, 1.e-9, 1.e9):
            h, factor, alt, trace, bound, value = record(d*r, stable)
            out.append(dict(case=name, stable=stable, ratio=r, base_cost=cost, cost=value/r,
                lower=lower, alt_lower=bound/r, rank_flips=int(np.sum(g.ranks != h.ranks)),
                pi_error=float(abs(g.pi*unit - h.pi*(factor/r)).max() / (d.max() or 1.)),
                alpha_error=float(abs(g.alpha*unit - h.alpha*(factor/r)).max() / (d.max() or 1.)),
                same_actions=actions == trace, same_tour=tour == alt))
    return out


def lattice(k):
    return compute_tsp_distance_matrix(np.indices((k, k)).reshape(2, -1).T)


if __name__ == "__main__":
    cases = dev() + [(f"grid{k}", lattice(k)) for k in range(3, 9)]
    record(cases[0][1], False)
    with ThreadPoolExecutor(3) as pool, Path(sys.argv[1]).open("x") as f:
        json.dump([r for results in pool.map(check, cases) for r in results], f, allow_nan=False)
