from .data import *
from paired import linux
from pathlib import Path
import sys, time


def sha(p):
    return hashlib.sha256(p.read_bytes()).hexdigest()


def select_winner(task, rows):
    """Pick the best valid selection plan, falling back to classic on tie or no improvement."""
    if not rows:
        return {'name': 'classic'}, 1.0
    valid_rows = [
        r for r in rows
        if isinstance(r, dict)
        and isinstance(r.get('costs'), list)
        and r['costs']
        and all(c is not None and c > 0 for c in r['costs'])
        and isinstance(r.get('score'), (int, float))
    ]
    if not valid_rows:
        return {'name': 'classic'}, 1.0
    best_row = min(
        valid_rows,
        key=lambda r: (float(r['score']), 0 if r.get('plan', {}).get('name') in ('0-neutral', 'classic') else 1),
    )
    score = float(best_row['score'])
    plan = best_row.get('plan')
    if score >= 1.0 or not isinstance(plan, dict) or plan.get('name') in ('0-neutral', 'classic'):
        return {'name': 'classic'}, min(score, 1.0)
    # Validate candidate policy eagerly so invalid policies cannot slip into lock.json.
    linux.policy_kind(task, plan)
    return plan, score


def lock(out_dir=None, *, seed=71835391, tasks=('cvrp', 'tsp'), include_frozen=True):
    from .design import load
    base_dir = Path(out_dir) if out_dir is not None else OUT
    path = base_dir / 'lock.json'
    if path.exists():
        raise FileExistsError(f'Refusing to overwrite existing lock: {path}')
    plans = {}
    for task in tasks:
        rows = load(task, 'select', out_dir=base_dir)
        if not rows:
            raise ValueError(f'Missing selection records for task={task} in {base_dir}')
        winner, score = select_winner(task, rows)
        linux.policy_kind(task, winner)
        base_plans = frozen(task) if include_frozen else {'classic': {}}
        plans[task] = {**base_plans, 'new': winner}
        print(task, winner.get('name', 'classic'), score)
    linux.BASE = base_dir
    linux.stage()
    files = (
        list((base_dir / 'lib').rglob('*.py'))
        + list((ROOT / 'decision').glob('*.py'))
        + list((ROOT / 'paired').glob('*.py'))
        + list((ROOT / 'bilevel_v2').rglob('*.py'))
        + list(base_dir.glob('*-select-??.json'))
    )
    sources = {}
    for p in sorted(set(files)):
        try:
            key = str(p.relative_to(ROOT.parent))
        except ValueError:
            key = str(p)
        sources[key] = sha(p)
    write(path, dict(seed=seed, plans=plans, sources=sources))
    h = sha(path)
    print(h)
    return h


def deploy(task, name, *, out_dir=None, panel=None, seed=141):
    base_dir = Path(out_dir) if out_dir is not None else OUT
    linux.BASE = base_dir
    spec = read(base_dir / 'lock.json')
    for k, h in spec['sources'].items():
        p = Path(k)
        target = p if p.is_absolute() else (ROOT.parent / k)
        if sha(target) != h:
            raise RuntimeError(f'Source integrity mismatch: {k}')
    out = base_dir / f'{task}-{name}.json'
    if out.exists():
        raise FileExistsError(f'Refusing to overwrite existing result: {out}')
    entry = spec['plans'][task][name]
    if entry is None:
        raise ValueError(f'No product available for {task}/{name}')
    linux.policy_kind(task, entry)
    eval_panel = panel if panel is not None else cases(task, 'confirm')
    t = time.perf_counter()
    rows = linux.evaluate(task, entry, eval_panel, seed)
    valid(eval_panel, rows)
    write(out, rows)
    print(task, name, len(rows), time.perf_counter() - t)
    return rows


if __name__ == '__main__':
    if sys.argv[1] == 'lock':
        lock(sys.argv[2] if len(sys.argv) > 2 else None)
    else:
        out_arg = sys.argv[3] if len(sys.argv) > 3 else None
        deploy(sys.argv[1], sys.argv[2], out_dir=out_arg)