"""Deployment adapters for bounded free-fleet CVRP. No data reads in evaluate."""
import json
from pathlib import Path
from time import perf_counter as clock

import numpy as np
from agent_skill_loop.interface_design import cvrp_sisr_v2 as cv
from finalbench.pilot import matrix
from joint.fast import fast_recreate
from joint import segments, triple, residual, bounded


def plans():
    path = Path(__file__).resolve().parents[1] / 'docs/heuristic-design-research/plans/pathwise.json'
    policy = json.loads(path.read_bytes())['candidate']['finish']
    return [dict(name=name, adaptive=active, pulse=pulse, projection=projection,
                 finish=policy if finish else None)
            for name, active, pulse, projection, finish in (
                ('compiled_neutral', False, False, False, False),
                ('adaptive', True, False, False, False),
                ('pathwise', True, False, False, True),
                ('pulse_projection', True, True, True, True))]


def _neutral(*x):
    return np.zeros_like(x[0])


def _guided(radial, saving, detour, angular, shell, slack, scale, rho, frac, stagnation):
    return 1.8 * saving - 1.1 * shell - 1.2 * detour


class _Controller:
    def __init__(self, plan, stop):
        self.plan = plan
        self.stop = stop
        self.start_value = None
        self.started = self.guided = self.repaired = self.actions = self.improvements = 0

    def initial(self, value):
        self.start_value = float(value)

    def update(self, iteration, value, best):
        self.improvements += 1

    def choose(self, i, features, best, gap):
        self.restart = i < 6 or (gap >= 20 and gap % 20 < 4)
        self.generated = self.plan['adaptive'] and self.restart and clock() <= self.stop
        self.started += 1
        self.guided += int(self.generated)
        return {cv._RUIN.name: _guided if self.generated else _neutral}

    def span(self, n, lo, hi, i, gap):
        if not self.plan['pulse'] or self.restart:
            return lo, hi
        upper = min(hi, max(4, round(n ** .5)))
        return max(1, min(upper, max(3, upper // 3))), upper

    def compiled(self, routes, removed, dirty, d, weights, radii, penalty):
        _, actions = fast_recreate(routes, removed, dirty, d, weights, radii, penalty,
                                   self.generated, 1.7, .4)
        self.repaired += int(self.generated)
        self.actions += int(actions)


def _action(paths, d, w, q, op, deadline):
    if op == 'T':
        return triple.improve(paths, d)[0]
    if op == 'L':
        z, _ = cv.kernels.local_search([r[1:-1] for r in paths], d, w/q,
                                      *cv.kernels.build_neighbors(d), exact=False,
                                      limit=1., penalty=0.)
        return [[0] + r + [0] for r in z]
    if op == 'R':
        return residual.improve(paths, d, w, q)[0]
    if op == 'G':
        return bounded.improve(paths, d, w, q, deadline=deadline)[0]
    if op not in ('4', '8'):
        raise ValueError(op)
    return segments.improve(paths, d, w, q, int(op))[0]


def _finish(paths, d, w, q, plan, deadline):
    policy = plan['finish']
    log = dict(status='disabled', steps=[], gain=0, projection='off')
    if not policy:
        return paths, log
    if len(w)-1 > min(policy['largest'], 210):
        log['status'] = 'size'
        return paths, log
    if not np.all(w == np.rint(w)) or int(q) != q:
        log['status'] = 'noninteger'
        return paths, log

    def cost(routes):
        return int(sum(d[i, j] for r in routes for i, j in zip(r, r[1:])))

    def apply(op):
        nonlocal paths
        candidate = _action(paths, d, w, q, op, deadline)
        gain = cost(paths) - cost(candidate)
        log['steps'].append([op, gain])
        if gain > 0:
            paths = candidate
            log['gain'] += gain
        return gain > 0

    ms = 1000 * (deadline-clock()-.0004)
    budget = max((int(k) for k in policy['plans'] if int(k) <= ms), default=None)
    node = policy['plans'][str(budget)] if budget is not None else None
    while node and node['op']:
        op = node['op']
        if clock() + node.get('required', policy['limits'][op]) + .0004 > deadline:
            break
        node = node['branches'][int(apply(op))]
    if plan['projection']:
        log['projection'] = 'time'
        if deadline - clock() > .012:
            # Rounding can break the triangle inequality. Verify the actual metric.
            if np.any(d[~np.eye(len(d), dtype=bool)] == 0) or not all(
                    np.all(d <= d[:, i, None] + d[i]) for i in range(len(d))):
                log['projection'] = 'nonmetric'
            elif deadline - clock() > .008:
                apply('G')
                log['projection'] = 'executed'
    log['status'] = 'executed' if log['steps'] else 'time'
    return paths, log


def _run(plan, case, seed, rounds):
    xy, weights, q, seconds = case
    start = clock()
    d = matrix(xy)
    w = np.asarray(weights, dtype=np.float64)
    ctl = _Controller(plan, start+.85*seconds if rounds is None else float('inf'))
    paths, stats = cv.run_sisr_v2(
        d, w, float(q), program={'_policy': ctl}, seed=seed,
        max_iterations=1000 if rounds is None else rounds,
        time_budget_ms=max(0., (start+.94*seconds-clock())*1000) if rounds is None else 1e6)
    main = clock()-start
    paths, terminal = _finish(paths, d, w, q, plan, start+.99*seconds if rounds is None else float('inf'))
    return dict(solution=paths, elapsed=clock()-start, rounds=int(stats['iterations_completed']),
                main_seconds=main, initial=ctl.start_value, improvements=ctl.improvements,
                active=ctl.guided, calls=ctl.started,
                scoring=dict(started=ctl.started, guided=ctl.guided, guided_repairs=ctl.repaired,
                             repair_actions=ctl.actions), terminal=terminal)


def evaluate(plan, cases, seed=141, rounds=None):
    cases = list(cases)
    if not cases:
        return []
    # Warm fixed signatures only. No deployment data or retained solver state.
    xy = np.random.default_rng(732).integers(0, 10001, (41, 2)).tolist()
    w = np.array([0] + [5]*40, dtype=float)
    paths = _run(dict(plan, finish=None), (xy, w, 50, 1.), seed, 2)['solution']
    if plan['finish'] and any(len(c[0]) <= 211 for c in cases):
        for op in ('T48LRG' if plan['projection'] else 'T48LR'):
            _action(paths, matrix(xy), w, 50, op, float('inf'))
    return [_run(plan, case, seed, rounds) for case in cases]