from .data import *
from pathlib import Path
import argparse, sys, os, subprocess


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument('session')
    parser.add_argument('stage', choices=('fixed', 'train', 'select', 'confirm'))
    parser.add_argument('--out-dir', default=None)
    parser.add_argument('--max-concurrent', type=int, default=None)
    args = parser.parse_args(argv)
    base_dir = Path(args.out_dir) if args.out_dir else OUT
    # Timed evaluations default to strict serial exclusive execution (max-concurrent=1).
    max_conc = args.max_concurrent if args.max_concurrent is not None else (1 if args.stage != 'fixed' else 2)
    jobs = []
    for task in ('cvrp', 'tsp'):
        if args.stage == 'confirm':
            specs = [
                ['decision.linux', task, k] + ([str(base_dir)] if args.out_dir else [])
                for k, v in read(base_dir / 'lock.json')['plans'][task].items()
                if v is not None and (k != 'new' or v)
            ]
        else:
            specs = [['decision.design', task, args.stage]]
        for spec in specs:
            jobs.append(dict(
                id=task + '-' + spec[2],
                cwd=str(ROOT),
                command=[sys.executable, '-B', '-m', *spec],
                env={
                    k: os.environ[k]
                    for k in ('PYTHONPATH', 'OPENBLAS_NUM_THREADS', 'MKL_NUM_THREADS',
                              'NUMBA_NUM_THREADS', 'OMP_NUM_THREADS', 'PYTHONIOENCODING')
                    if k in os.environ
                },
            ))
    f = base_dir / (args.session + '.json')
    if f.exists():
        raise FileExistsError(f'Session manifest already exists: {f}')
    write(f, jobs)
    subprocess.run(
        [sys.executable, '-B', 'tools/multi_task_mux.py', '--base-dir', str(base_dir / 'jobs'),
         'start', '--session', args.session, '--manifest', str(f), '--max-concurrent', str(max_conc)],
        check=True,
    )


if __name__ == '__main__':
    main()