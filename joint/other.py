"""Development-only adapters. Validate after the solver clock, never use reference solutions."""
from functools import lru_cache
import math
from time import perf_counter

import numpy as np

from agent_skill_loop.interface_design import obp_v2 as online
from postmid.obp_study import method
from scoring import fleet, tsp_stage as tsp


def candidates(task):
    """Compatible pairs; no transfer of offline time schedules to online packing."""
    pairs = {
        'tsp': [('alpha', p) for p in ('classic', 'analytic', 'early', 'stall', 'full')],
        'obp': [('anyfit', 'classic'), ('anyfit', 'potential'),
                ('reserved', 'k1'), ('reserved', 'k2')],
        'fleet': [('projection', 'classic'), ('blocks', 'classic')],
    }[task]
    return [dict(structure=m, policy=h) for m, h in pairs]


def cases(task):
    if task == 'tsp':
        suite = tsp.quality.load_tsp_quality_suite(tsp.quality.DEV_SUITE)
        assert suite['distance_convention'] == 'euc_2d_float'
        by_size = {n: [c for c in suite['instances'] if len(c['coordinates']) == n]
                   for n in (50, 100, 200)}
        return [group[i] for i in range(4) for group in by_size.values()]
    if task == 'obp':
        data = online.load_obp_v2_stream_suite(online.DEV_SUITE)['instances']
        return [data[8 * regime + j] for j in (0, 5, 2) for regime in range(4)]
    if task == 'fleet':
        return [fleet.synthetic(i) for i in range(9)]
    raise ValueError(task)


@lru_cache(maxsize=1)
def _hooks():
    ev = tsp.evaluation
    roster = ev._load_manifests(tsp.SOURCE)
    programs = {'classic': ev.BUILTINS[ev.CLASSIC], 'analytic': ev.BUILTINS[ev.THEOREM],
                'full': roster[tsp.FROZEN]}
    return {k: ev._compile_solver(k, source, tsp.OPTIONS).run.keywords['hook']
            for k, source in programs.items()}


def _result(length, elapsed, it, solution, seconds, penalty, **extra):
    valid = solution is not None
    ok = valid and elapsed <= seconds
    return dict(length=length, elapsed=elapsed, it=int(it), solution=solution,
                loss=length if ok else penalty, ok=ok, feasible=valid, **extra)


def _tour(policy, case, seed, seconds, rounds):
    hooks = _hooks()
    start = perf_counter()
    iteration = uses = 0

    def score(*features):
        nonlocal iteration, uses
        name = policy
        if policy == 'early':
            name = 'full' if iteration < tsp.PERIOD else 'classic'
        elif policy == 'stall':
            name = 'full' if features[7][0] >= 1 else 'classic'
        iteration += 1
        uses += int(name != 'classic')
        return hooks[name](*features)

    d = tsp.quality.compute_tsp_distance_matrix(case['coordinates'],
                                                 distance_convention='euc_2d_float')
    tour, stats = tsp.tsp_v2_alpha_gls(d, score, template_options={
        'seed': seed, 'max_iterations': rounds})
    elapsed = perf_counter() - start
    value = float(d[tour, np.roll(tour, -1)].sum())
    if (sorted(tour) != list(range(len(d))) or iteration != rounds or
            not math.isclose(value, stats['best_cost'], abs_tol=1e-10, rel_tol=1e-12)):
        raise ValueError('invalid tour')
    return _result(value, elapsed, iteration, list(map(int, tour)), seconds, 1 + len(d)*float(d.max()),
                   math_calls=uses, kicks=int(stats['kicks']))


def _pack(policy, case, seconds):
    # Iteration consumes a one-way input. No stream length or future statistic enters a hook.
    start = perf_counter()
    q = case['capacity']
    if policy == 'classic':
        space, hook, k, rate = online.ANYFIT, online.CLASSIC_BEST_FIT_V2, 0, 0
    else:
        space, hook, k, rate = method('forced' if policy == 'potential' else policy, q)
    seen = []

    def arrivals():
        for item in case['items']:
            seen.append(item)
            yield item

    bins, meta = online.run_obp_v2(arrivals(), q, hook, action_space=space, b0=k,
                                   eps=rate, capture_merge_sequence=True)
    elapsed = perf_counter() - start
    if not online.verify_obp_v2(seen, q, bins, action_space=space)['valid']:
        raise ValueError('invalid online placement')
    if k:
        shadow = online.run_obp_v2(iter(seen), q)[0]
        reference = np.maximum.accumulate(shadow) + 1
        if not np.array_equal(reference, meta['shadow_bf_prefix']):
            raise ValueError('invalid reference prefix')
        delta = np.maximum.accumulate(bins) + 1 - reference
        if np.any(delta > k):
            raise ValueError('prefix allowance exceeded')
    return _result(int(max(bins)) + 1, elapsed, len(seen), list(map(int, bins)), seconds,
                   len(seen)+1, allowance=k, max_excess=int(delta.max()) if k else None)


def _routes(structure, case, seconds):
    # Preserve the original deterministic seed 121296 and cooperative time cutoffs.
    run = fleet.polish if structure == 'blocks' else fleet.bounded
    start = perf_counter()
    row = run(case, seconds)
    elapsed = perf_counter() - start
    paths = row.get('routes')
    d, _, _ = fleet.prepare_instance_arrays(case, 'euc_2d_nint')
    penalty = 1 + 2*len(case['demands'])*float(d.max())
    if paths is not None:
        paths = [list(map(int, route)) for route in paths]
        if fleet.audit(case, paths) != row['length']:
            raise ValueError('invalid fixed fleet solution')
    return _result(row.get('length'), elapsed, row.get('n', 0) + row.get('blocks', 0),
                   paths, seconds, penalty, blocks=row.get('blocks', 0),
                   updates=row.get('updates', 0), actual_seed=121296)


def solve(task, candidate, case, seed, seconds, rounds):
    """TSP checks time after fixed rounds, OBP after full stream, fleet uses a cooperative cut."""
    if not (math.isfinite(seconds) and seconds > 0):
        raise ValueError('expected a positive finite time budget')
    m, h = candidate['structure'], candidate['policy']
    if dict(structure=m, policy=h) not in candidates(task):
        raise ValueError('incompatible solver and policy')
    if task == 'tsp':
        return _tour(h, case, seed, seconds, rounds)
    if task == 'obp':
        return _pack(h, case, seconds)
    return _routes(m, case, seconds)


def warm(task):
    if task == 'fleet':
        case = fleet.synthetic(1)
        fleet.bounded(case)
        if not fleet.polish(case, .5).get('blocks'):
            raise RuntimeError('fixed fleet warmup failed')
    else:
        first = cases(task)[0]
        for c in candidates(task):
            solve(task, c, first, 12345, 120., 2)