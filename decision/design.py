"""Bounded incremental design. Run fixed, train and select in order."""
from .create import *
from .solver import evaluate
from pathlib import Path
import sys, time


def _eval_plan(task, plan, panel, rounds, use_linux=False, out_dir=None):
    if use_linux and rounds is None:
        from paired import linux
        linux.BASE = Path(out_dir) if out_dir is not None else OUT
        return linux.evaluate(task, plan, panel, 141)
    return evaluate(task, plan, panel, rounds=rounds)


def run(task, stage, plans, *, out_dir=None, panel=None, use_linux=False):
    base_dir = Path(out_dir) if out_dir is not None else OUT
    eval_panel = panel if panel is not None else cases(task, 'train' if stage == 'fixed' else stage)
    records = []
    start = time.perf_counter()
    cpu = time.process_time()
    for j, p in enumerate(plans):
        file = base_dir / f'{task}-{stage}-{j:02}.json'
        if file.exists():
            r = read(file)
            if digest(r['plan']) != digest(p):
                raise RuntimeError(f'Plan digest mismatch for {file}')
        else:
            before = time.perf_counter()
            c = time.process_time()
            rows = _eval_plan(task, p, eval_panel, rounds=12 if stage == 'fixed' else None,
                              use_linux=use_linux, out_dir=base_dir)
            costs = valid(eval_panel, rows, stage != 'fixed')
            ref = records[0]['costs'] if records else costs
            if not all(ref):
                raise RuntimeError(f'Invalid classical reference costs in {task}/{stage}')
            score = sum(a / b if a else 10 for a, b in zip(costs, ref)) / len(ref)
            r = dict(plan=p, rows=rows, costs=costs, score=score,
                     wall=time.perf_counter() - before, cpu=time.process_time() - c)
            write(file, r)
        records.append(r)
        print(j, p['name'], round(r['score'], 6), r['costs'],
              [x.get('rounds') for x in r['rows']], flush=True)
    print('wall/cpu', time.perf_counter() - start, time.process_time() - cpu)
    return records


def grid(task, *, out_dir=None):
    base_dir = Path(out_dir) if out_dir is not None else OUT
    bank = build(task)
    write(base_dir / f'{task}-bank.json', bank)
    return [dict(**rule, structure=i, name=str(i) + '-' + rule['rule'], solver_config=c.to_dict(), use='always')
            for i, c in enumerate(structures(task)) for rule in bank['rules']]


def load(task, stage, *, out_dir=None):
    base_dir = Path(out_dir) if out_dir is not None else OUT
    return [read(p) for p in sorted(base_dir.glob(f'{task}-{stage}-??.json'))]


def best(rs):
    return min(rs, key=lambda r: (r['score'], 0 if r.get('plan', {}).get('name') in ('0-neutral', 'classic') else 1))


def schedule(p, k):
    return dict(p, use=k, name=p['name'] + '-' + k)


def train(task, *, out_dir=None, panel=None, use_linux=False):
    base_dir = Path(out_dir) if out_dir is not None else OUT
    fixed = load(task, 'fixed', out_dir=base_dir)
    if len(fixed) != 24:
        raise ValueError(f'Expected 24 fixed probe records, got {len(fixed)}')
    slate = []
    signals = []
    for i in range(4):
        group = fixed[6 * i:6 * i + 6]
        a = group[0]
        b = best(group[1:])
        slate.extend([a['plan'], b['plan']])
        gain = max(0, a['score'] - b['score'])
        rate = sum(r['score'] < a['score'] for r in group[1:]) / 5
        distinct = len({tuple(r['costs']) for r in group})
        sec = sum(x['elapsed'] for r in group for x in r['rows'])
        signals.append(dict(i=i, neutral=a['score'], potential=gain, hits=rate, outcomes=distinct,
                            efficiency=gain / max(sec, 1e-9),
                            proxy=a['score'] - gain * (1 + rate * (distinct - 1) / 5)))
    order = sorted(range(4), key=lambda i: signals[i]['proxy'])
    write(base_dir / f'{task}-signals.json', signals)
    for i in order:
        if signals[i]['outcomes'] > 1:
            slate.append(schedule(slate[2 * i + 1], 'revisit'))
    if task == 'cvrp':
        from .vehicle import plans
        bank = plans()
        bank.append(dict(bank[2], adaptive=False, name='neutral_finish'))
        slate.extend(dict(name=v['name'], vehicle=v) for v in bank)
    else:
        for r in fixed[1:6]:
            if r['plan'] not in slate:
                slate.append(r['plan'])
    for i in dict.fromkeys([0] + order):
        if len(slate) < 18:
            slate.append(schedule(slate[2 * i + 1], 'early'))
    if len(slate) > 18:
        slate = slate[:18]
    return run(task, 'train', slate, out_dir=base_dir, panel=panel, use_linux=use_linux)


def build_select_slate(task, rs, max_candidates=6):
    """Build selection shortlist cleanly even when train has fewer than 18 candidates."""
    if not rs:
        raise ValueError('No training candidates available for selection')
    slate = [rs[0]['plan']]
    seen_digests = {digest(rs[0]['plan'])}

    def add(pred):
        if len(slate) >= max_candidates:
            return
        pool = [r for r in rs if digest(r['plan']) not in seen_digests and pred(r['plan'])]
        if pool:
            chosen = best(pool)['plan']
            slate.append(chosen)
            seen_digests.add(digest(chosen))

    add(lambda p: p.get('structure') == 0)
    add(lambda p: p.get('structure', 0) > 0)
    if task == 'cvrp':
        # Allow any top-scoring vehicle policies (including pulse_projection/compiled_neutral)
        # while prioritizing best overall vehicle candidate and distinct modes.
        add(lambda p: 'vehicle' in p)
        for n in ('adaptive', 'pathwise', 'pulse_projection', 'neutral_finish'):
            add(lambda p, target=n: p.get('name') == target)
    else:
        add(lambda p: p.get('structure') == 0)
        add(lambda p: p.get('structure', 0) > 0)
        add(lambda p: p.get('use', 'always') != 'always')
    # Backfill remaining slots with best unseen candidates if any category was empty.
    while len(slate) < min(max_candidates, len(rs)):
        before = len(slate)
        add(lambda _p: True)
        if len(slate) == before:
            break
    return slate


def select(task, *, out_dir=None, panel=None, use_linux=False, max_candidates=6):
    base_dir = Path(out_dir) if out_dir is not None else OUT
    rs = load(task, 'train', out_dir=base_dir)
    if not rs or len(rs) > 18:
        raise ValueError(f'Expected 1..18 train records, got {len(rs)}')
    slate = build_select_slate(task, rs, max_candidates=max_candidates)
    return run(task, 'select', slate, out_dir=base_dir, panel=panel, use_linux=use_linux)


if __name__ == '__main__':
    task, stage = sys.argv[1:3]
    if stage == 'fixed':
        run(task, stage, grid(task))
    elif stage == 'train':
        train(task)
    elif stage == 'select':
        select(task)
    else:
        raise ValueError(f'Unknown stage: {stage}')
