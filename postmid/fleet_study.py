"""Synthetic development and preregistered public regressions for exact-k SISR."""
import argparse
import hashlib
import json
import math
import random
from pathlib import Path
from statistics import mean
from time import perf_counter

import numpy as np

from agent_skill_loop.cvrp_workbench.protocol import prepare_instance_arrays
from postmid.fleet import MODES, project, solve_exact


def synthetic(seed):
    rng = random.Random(seed)
    k = (12, 24, 48)[seed % 3]
    q = 100
    items = []
    for _ in range(k):
        # A planted packing with zero or small integral slack.
        total = q - (rng.randrange(4) if seed % 2 else 0)
        m = (4, 6, 10)[seed // 3 % 3]
        cuts = [0, *sorted(rng.sample(range(1, total), m - 1)), total]
        items.extend(b - a for a, b in zip(cuts, cuts[1:]))
    rng.shuffle(items)
    points = [[rng.randrange(1000), rng.randrange(1000)] for _ in items]
    return dict(instance_id=f"synthetic-{seed}", k_vehicles=k, capacity=q, demands=items,
                depot=[500, 500], customer_coordinates=points)


def check(routes, d, w, q, k):
    if len(routes) != k or sorted(v for r in routes for v in r) != list(range(1, len(w))):
        raise ValueError("partition mismatch")
    if any(not r or sum(w[v] for v in r) > q for r in routes):
        raise ValueError("capacity violation")
    return float(sum(d[a,b] for r in routes for a,b in zip([0,*r], [*r,0])))


def development(path):
    rows = []
    for seed in range(54):
        instance = synthetic(seed)
        k = instance["k_vehicles"]
        d,w,q = prepare_instance_arrays(instance, "euc_2d_nint")
        row = dict(seed=seed)
        for name, kwargs in [("balance",dict(spatial=False, steps=0, restarts=1)),
                             ("pair",dict(spatial=False)), ("spatial",dict(spatial=True))]:
            log = {}
            routes = project(d,w,q,k,seed=121296,log=log,**kwargs)
            row[name] = None if routes is None else check(routes,d,w,q,k)
            row[name+"_steps"] = log["pair_steps"]
        rows.append(row)
    with (path/"development.json").open("x") as f:
        json.dump(rows, f, indent=2)
    both = [r for r in rows if r["pair"] is not None and r["spatial"] is not None]
    print([sum(r[key] is not None for r in rows) for key in ["balance","pair","spatial"]])
    print(len(both),*[mean(r[key] for r in both) for key in ["pair","spatial"]])


def run_case(case, mode, seconds, seed=121296, iterations=120):
    k = case["k_vehicles"]
    row = dict(case=case["instance_id"], k=k, mode=mode, seconds=seconds, seed=seed)
    start = perf_counter()
    cutoff = start + seconds * .90
    d,w,q = prepare_instance_arrays(case, "euc_2d_nint")

    def initial(routes):
        row["initial_cost"] = check(routes, d,w,q,k)
        row["initial_routes"] = [list(map(int,r)) for r in routes]
        row["init_s"] = perf_counter() - start

    try:
        paths,stats = solve_exact(d,w,q,k,mode=mode,seed=seed,deadline=cutoff,log=row,
                                  on_initial=initial,max_iterations=iterations)
    except ValueError as exc:
        if not str(exc).startswith("exact_k_repair_failed:"):
            raise
        row["failure"] = "repair_failed"
    else:
        if not all(r[0]==r[-1]==0 for r in paths):
            raise ValueError("missing depot")
        tours = [r[1:-1] for r in paths]
        row["objective"] = check(tours,d,w,q,k)
        if row["objective"] != stats["tour_length"]:
            raise ValueError("route length mismatch")
        row["routes"] = [list(map(int,r)) for r in tours]
        row["iterations"] = int(stats["iterations_completed"])
    elapsed = perf_counter() - start
    pen = 1 + 2 * (len(w)-1) * float(d.max())
    init = row.get("init_s",elapsed)
    strict = "objective" in row and elapsed <= seconds
    row.update(init_s=init, elapsed_s=elapsed, remaining_s=max(0., seconds*.9-init)
               if "initial_cost" in row else 0., penalty=pen, strict=strict,
               loss=row["objective"] if strict else pen,
               initial_on_time="initial_cost" in row and init <= seconds,
               late="objective" in row and not strict)
    return row


def fingerprint():
    files = [Path(__file__),Path("postmid/fleet.py"), Path("agent_skill_loop/cvrp_workbench/protocol.py")]
    files.extend(Path("agent_skill_loop/interface_design") / n for n in
                 ("cvrp_sisr_v2.py","_sisr_kernels.py","_sisr_v2_kernels.py"))
    return {p.name:hashlib.sha256(p.read_bytes()).hexdigest() for p in files}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("phase", choices=["dev","freeze","public"])
    parser.add_argument("out", type=Path)
    args = parser.parse_args()
    if args.phase == "dev":
        return development(args.out)
    protocol = dict(files=fingerprint(), suite="cvrp_ext_cvrplib_x_100",
                    method="early", controls=list(MODES[:-1]), seconds=.5,
                    branch_ms=100, extra_ms=50, reserve=.1, seed=121296, max_iterations=120,
                    primary="strict penalty loss, old versus early",
                    secondary="extend versus late with common base and equal extra time",
                    summaries="paired case bootstrap 10000 draws 95% percentile, seed 121296; descriptive regression")
    frozen = args.out/"freeze.json"
    if args.phase == "freeze":
        with frozen.open("x") as h:
            json.dump(protocol,h,indent=2)
        return
    if json.loads(frozen.read_text()) != protocol:
        raise ValueError("solver version changed")
    from tools.eval_bilevel_v3 import load_suite
    instances = load_suite("cvrp", protocol["suite"])["instances"]
    assert len(instances)==len({case['instance_id'] for case in instances})==100
    # Warm up only synthetic inputs; all arms serial for timing isolation.
    for mode in MODES:
        run_case(synthetic(1),mode,2.,iterations=2)
    rng = random.Random(protocol["seed"])
    rng.shuffle(instances)
    with (args.out/"public.jsonl").open("x") as h:
        for i,case in enumerate(instances):
            order = MODES[i%4:] + MODES[:i%4]
            for mode in order:
                row = run_case(case,mode,protocol["seconds"])
                row["ref_k_match"] = len(case["bks_routes"]) == row["k"]
                row["reference"] = case["reference_objective"]
                h.write(json.dumps(row,allow_nan=False)+"\n")
                h.flush()
            if i%10==9:
                print(i+1,flush=True)


if __name__ == "__main__":
    main()
