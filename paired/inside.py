"""Executed only in the isolated Linux namespace by box.evaluate."""
import json
import math
import os
import random
import signal
import sys
import time
import traceback

import numpy as np
from numba import njit


clock = time.perf_counter


def expired(*args):
    raise TimeoutError("case exceeded wall watchdog")


def solve_case(solve, case, seed, warmup=False):
    xy, w, q, budget = case
    random.seed(seed)
    np.random.seed(seed % 2**32)
    start = clock()
    signal.setitimer(signal.ITIMER_REAL, 45. if warmup else budget + 0.5)
    try:
        x, y = np.asarray(xy, dtype=np.float64).T
        d = np.empty((len(x), len(x)))
        for i in range(0, len(x), 128):
            d[i:i + 128] = np.floor(.5 + np.hypot(x[i:i+128,None]-x, y[i:i+128,None]-y))
        demands = None if w is None else np.asarray(w, dtype=np.int64)
        solution = solve(d, demands, q, seed, start + .94 * budget)
        elapsed = clock() - start
        def encode(v):
            if isinstance(v, (np.integer, np.ndarray)):
                return v.tolist()
            raise TypeError("solution should be a sequence of integer indices")
        return dict(solution=json.loads(json.dumps(solution, default=encode, allow_nan=False)), elapsed=elapsed)
    except BaseException as exc:
        return dict(solution=None, elapsed=clock()-start, error=describe(exc))
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)


def describe(exc):
    where = traceback.extract_tb(exc.__traceback__)
    line = next((f.lineno for f in reversed(where) if f.filename=="<candidate>"), None)
    return f"{type(exc).__name__} at line {line}: {str(exc)[:400]}"


def run(task, source, cases, seed):
    signal.signal(signal.SIGALRM, expired)
    context = dict(np=np, njit=njit, random=random, time=time, math=math, __name__="candidate")
    try:
        exec(compile(source, "<candidate>", "exec"), context)
        solve = context["solve"]
        if not callable(solve):
            raise ValueError("missing solve")
    except BaseException as exc:
        return [dict(solution=None, elapsed=0., error=describe(exc)) for _ in cases]
    # Fixed development-only warm-up, with separate inputs and no scored output.
    warm = (np.random.default_rng(123).integers(0, 1000, (40,2)).tolist(),
            None if task=="tsp" else [0]+[1]*39, 10 if task=="cvrp" else 0, .15)
    # Give compilation its own watchdog without extending the warm solve deadline.
    solve_case(solve, warm, seed, warmup=True)
    return [solve_case(solve, case, seed) for case in cases]


if __name__ == "__main__":
    request = json.loads(input())
    output = os.dup(1)
    with open(os.devnull, "w") as null:
        os.dup2(null.fileno(), 1)
        os.dup2(null.fileno(), 2)
        rows = run(**request)
    with os.fdopen(output, "w") as f:
        print(json.dumps(rows, allow_nan=False), file=f)
