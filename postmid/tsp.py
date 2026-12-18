"""TSP development study. Run at repository root, passing a fresh output path."""
from concurrent.futures import ThreadPoolExecutor
from functools import partial
import hashlib
import json
from pathlib import Path
import sys
import time

import numpy as np

from agent_skill_loop.bilevel_v3.solver_spaces import enumerate_legal_configs
from agent_skill_loop.bilevel_v3.task_adapters import _compile_tsp, run_tsp_configured
from agent_skill_loop.interface_design import tsp_v2 as tsp
from tools.eval_tsp_quality import DEV_SUITE, compute_tsp_distance_matrix, load_tsp_quality_suite


CONFIGS = enumerate_legal_configs("tsp")
SEED = 612120
STEPS = 32
LO, HI = -1., 6.
COUNT = 6
HISTORY = Path("experiments/bilevel_v3/stage2/tsp_stage2_final.json")


def historical():
    out = {}
    for row in json.loads(HISTORY.read_bytes())["runs"]:
        report = row["report"]
        c = report["champion"]
        assert c["solver_config"]["config_id"] == CONFIGS[0].config_id
        assert hashlib.sha256(c["program"].encode()).hexdigest() == c["program_sha256"]
        out[str(report["seed"])] = _compile_tsp(c["program"])
    return out


def dev():
    return [(r["instance_id"], compute_tsp_distance_matrix(r["coordinates"]))
            for r in load_tsp_quality_suite(DEV_SUITE)["instances"]]


def verify(matrix, tour):
    if sorted(tour) != list(range(len(matrix))):
        raise ValueError("non-Hamiltonian tour")
    return float(matrix[tour, np.roll(tour, -1)].sum())


def terms(features):
    length, alpha, _, _, _, count, *_ = features
    return length / (1 + count), alpha / (1 + count)


def affine(theta, *features):
    b, u = terms(features)
    return b + theta * u


def envelope(b, u, lo=LO, hi=HI):
    """Ordered breakpoints of upper hull. Parallel ties use earliest position."""
    if not np.isfinite([b, u]).all() or not lo < hi:
        raise ValueError("invalid lines")
    hull = []
    for i in np.lexsort((np.arange(len(u)), -b, u)):
        if hull and u[i] == u[hull[-1][0]]:
            continue
        start = -np.inf
        while hull:
            j, prev = hull[-1]
            start = ((np.longdouble(b[j]) - b[i]) / (np.longdouble(u[i]) - u[j]))
            if start > prev:
                break
            hull.pop()
        hull.append((i, start if hull else -np.inf))
    return [float(x) for _, x in hull if lo < float(x) < hi]


def proposals(states, count=COUNT):
    points = sorted(x for b, u in states for x in envelope(b, u))
    bounds = np.array([LO, *points, HI])
    gaps = np.diff(bounds)
    # Cluster near-coincident intersections and sample by changes in action,
    # not parameter distance. If too few intervals, fill with grid controls.
    usable = np.flatnonzero(gaps > 1e-12 * (HI - LO))
    indices = sorted(set(int(usable[np.argmin(abs(usable - t))])
                         for t in (np.arange(count) + .5) * len(points) / count))
    chosen = [float(bounds[i] + gaps[i] / 2) for i in indices]
    grid = np.linspace(LO, HI, count).tolist()
    chosen += [x for x in grid if x not in chosen][:count-len(chosen)]
    return chosen, len(points), len(indices)


def solve(matrix, config, hook, trace=False):
    tour, meta = run_tsp_configured(matrix, hook=hook, config=CONFIGS[config],
        template_options={"seed": SEED, "max_iterations": STEPS},
        capture_merge_sequence=trace)
    score = verify(matrix, tour)
    assert np.isclose(score, meta["best_cost"], atol=0, rtol=1e-12)
    return score, tour, meta.get("construction_actions")


def evaluate(case, config, rule, hook):
    start = time.perf_counter()
    score, tour, _ = solve(case[1], config, hook)
    return dict(case=case[0], config=config, rule=rule, cost=score, tour=tour,
                seconds=time.perf_counter()-start)


def pilot(case):
    states = []

    def collect(*features):
        states.append(terms(features))
        return states[-1][0]

    t = time.perf_counter()
    score, tour, actions = solve(case[1], 0, collect, True)
    row = dict(case=case[0], config=0, rule="base", cost=score, tour=tour,
               seconds=time.perf_counter()-t, actions=actions)
    return row, states


def decision(case, baseline, states, name, theta):
    t = time.perf_counter()
    same_rank = same_choice = 0
    for b, u in states:
        candidate = b + theta * u
        same_rank += int(np.array_equal(b.argsort(kind="stable"), candidate.argsort(kind="stable")))
        same_choice += int(b.argmax() == candidate.argmax())
    score, tour, actions = solve(case[1], 0, partial(affine, theta), True)
    first = next((i for i, (a, b) in enumerate(zip(baseline["actions"], actions))
                  if sorted(a) != sorted(b)), None)
    assert (first is None) == (same_choice == STEPS)
    return dict(case=case[0], config=0, rule=name, cost=score, tour=tour,
                seconds=time.perf_counter()-t, actions=actions,
                changed_order=STEPS-same_rank, changed_choice=STEPS-same_choice,
                first_changed=first)


def main(path):
    if path.exists():
        raise FileExistsError(path)
    t0 = time.perf_counter()
    cases, history = dev(), historical()
    for j in (0, 11):
        solve(cases[0][1], j, None)  # exclude compilation from steady-state timing
    t1 = time.perf_counter()
    with ThreadPoolExecutor(3) as pool:
        pilots = list(pool.map(pilot, cases))
        rows = [p[0] for p in pilots]
        generators = {}
        overhead = {}
        for name in ("critical", "random", "grid"):
            t = time.perf_counter()
            if name == "critical":
                values, crossings, effective = proposals([s for _, states in pilots for s in states])
            elif name == "random":
                values = np.random.default_rng(SEED).uniform(LO, HI, COUNT).tolist()
            else:
                values = np.linspace(LO, HI, COUNT).tolist()
            generators[name] = values
            overhead[name] = time.perf_counter() - t
        jobs = [pool.submit(decision, case, base, states, f"{name}{i}", x)
                for case, (base, states) in zip(cases, pilots)
                for name, values in generators.items() for i, x in enumerate(values)]
        pool_rules = {"base": None, **history, "analytic": _compile_tsp(tsp.THEOREM_B2_ANALYTICAL_PROGRAM),
                      **{f"critical{i}": partial(affine, x)
                         for i, x in enumerate(generators["critical"])}}
        jobs += [pool.submit(evaluate, case, j, name, fn)
                 for j in range(len(CONFIGS)) for name, fn in pool_rules.items()
                 if j or not (name == "base" or name.startswith("critical"))
                 for case in cases]
        rows.extend(job.result() for job in jobs)
    assert len(rows) == len(cases)*(len(CONFIGS)*len(pool_rules)+2*COUNT)
    with path.open("x") as f:
        json.dump(dict(data=rows, configs=[c.to_dict() for c in CONFIGS], generators=generators,
                       steps=STEPS, seed=SEED, crossings=crossings, effective=effective,
                       overhead=overhead, warmup=t1-t0, wall=time.perf_counter()-t1,
                       calls=0, pool=list(pool_rules)), f, allow_nan=False)


if __name__ == "__main__":
    main(Path(sys.argv[1]))
