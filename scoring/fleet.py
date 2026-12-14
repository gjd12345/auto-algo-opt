"""Development comparison of bounded construction with optional exact-k polishing."""
import hashlib
import json
import random
import sys
from pathlib import Path
from time import perf_counter

import numpy as np

from postmid.bounded import bounded
from postmid.fleet import balanced_split, legacy
from postmid.fleet_study import check, prepare_instance_arrays, synthetic
from postmid.fleet_summary import audit
from tools.eval_bilevel_v3 import load_suite


def cost(rows, d):
    return sum(d[u, v] for r in rows for u, v in zip([0, *r], [*r, 0]))


def polish(case, seconds=.5):
    """Commit verified strict improvements on small route blocks. Cooperative cutoff."""
    start = perf_counter()
    cutoff = start + seconds * .90
    row = bounded(case, seconds)
    row.update(blocks=0, updates=0, shakes=0)
    if 'routes' in row and perf_counter() < cutoff:
        d, w, q = prepare_instance_arrays(case, 'euc_2d_nint')
        weights = list(map(int, w))
        neighbors = legacy.build_neighbors(d)
        best = row['routes'].copy()
        row['bounded_length'] = row['length']
        rng = random.Random(121296)
        while perf_counter() < cutoff:
            # Limit atomic work. The neighbor kernel ignores nodes outside the block.
            ids = []
            size = 0
            for i in rng.sample(range(len(best)), min(6, len(best))):
                if size + len(best[i]) <= 120:
                    size += len(best[i])
                    ids.append(i)
            if not ids:
                if all(len(r) > 120 for r in best):
                    break
                continue
            old = [best[i] for i in ids]
            trial = old.copy()
            if len(ids) >= 2 and row['blocks'] % 2:
                nodes = old[0] + old[1]
                rng.shuffle(nodes)
                a, b, _ = balanced_split(nodes, weights)
                # Old loads fit. The most balanced partition cannot increase their maximum.
                trial[:2] = [a, b]
                row['shakes'] += 1
            candidate = legacy.local_search(trial, d, w, q, neighbors, exact_k=True)
            row['blocks'] += 1
            if cost(candidate, d) >= cost(old, d):
                continue
            merged = best.copy()
            for i, r in zip(ids, candidate, strict=True):
                merged[i] = r
            length = check(merged, d, w, q, len(best))
            if length < row['length']:
                best = merged
                row.update(length=length, routes=best, updates=row['updates']+1,
                           last_update_s=perf_counter()-start)
    row['elapsed'] = perf_counter()-start
    row['strict'] = 'routes' in row and row['elapsed'] <= seconds
    return row


def main(out):
    cases = load_suite('cvrp', 'cvrp_ext_cvrplib_x_100')['instances']
    cases.sort(key=lambda c: hashlib.sha256(c['instance_id'].encode()).digest())
    # Synthetic precompilation, no public warm-start information.
    warm = synthetic(1)
    bounded(warm)
    if not polish(warm).get("blocks"):
        raise RuntimeError("incomplete synthetic warmup")
    rows = []
    with (out/'fleet.jsonl').open('x') as f:
        for i, case in enumerate(cases[:16]):
            for solver in ([bounded, polish] if i % 2 == 0 else [polish, bounded]):
                row = solver(case, .5)
                if 'routes' in row and row['length'] != audit(case, row['routes']):
                    raise ValueError('independent audit failed')
                row.update(method=solver.__name__, k=case['k_vehicles'], n=len(case['demands']),
                           reference=case['reference_objective'],
                           same_k=len(case['bks_routes']) == case['k_vehicles'])
                f.write(json.dumps(row, allow_nan=False)+'\n')
                f.flush()
                rows.append(row)
    arms = [{r['case']: r for r in rows if r['method']==name} for name in ('bounded','polish')]
    a, b = arms
    common = [i for i in a if a[i]['strict'] and b[i]['strict']]
    gains = np.array([100*(1-b[i]['length']/a[i]['length']) for i in common])
    summary = dict(strict=[sum(r['strict'] for r in arm.values()) for arm in arms],
                   feasible=[sum('routes' in r for r in arm.values()) for arm in arms],
                   common=len(common), same_start=sum(a[i]['initial']==b[i]['initial'] for i in common),
                   same_base=sum(a[i]['length']==b[i].get('bounded_length') for i in common),
                   mean_ms=[1000*np.mean([r['elapsed'] for r in arm.values()]) for arm in arms])
    if common:
        means = np.random.default_rng(121296).choice(gains,(10000,len(common))).mean(1)
        summary.update(mean_pct=gains.mean(), ci=np.percentile(means,[2.5,97.5]).tolist(),
                       wtl=[int(x.sum()) for x in (gains>0,gains==0,gains<0)],
                       total=[sum(arm[i]['length'] for i in common) for arm in arms],
                       init_ms=1000*np.mean([b[i]['init'] for i in common]),
                       updates=np.mean([b[i]['updates'] for i in common]))
    print(summary)
    with (out/'fleet_summary.json').open('x') as f:
        json.dump(summary, f, indent=2, allow_nan=False)


if __name__ == '__main__':
    main(Path(sys.argv[1]))

