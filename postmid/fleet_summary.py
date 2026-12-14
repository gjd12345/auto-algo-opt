"""Independent route audit and paired summaries for the public regression."""
from pathlib import Path
import argparse
import json
import math
from statistics import mean

import numpy as np


def audit(case, routes):
    nodes = [0, *case["demands"]]
    points = [case["depot"], *case["customer_coordinates"]]
    assert len(routes) == case["k_vehicles"]
    assert sorted(v for r in routes for v in r) == list(range(1,len(points)))
    assert all(r and sum(nodes[v] for v in r) <= case["capacity"] for r in routes)
    return sum(math.floor(math.dist(points[a],points[b])+.5)
               for r in routes for a,b in zip([0,*r],[*r,0]))


def describe(rows):
    feasible = [r for r in rows if "objective" in r]
    strict = [r for r in rows if r["strict"]]
    paired_refs = [r for r in strict if r["ref_k_match"]]
    called = [r for r in rows if "pair_steps" in r]
    return dict(n=len(rows), feasible=len(feasible), strict=len(strict),
                initial_on_time=sum(r["initial_on_time"] for r in rows),
                failed=sum("failure" in r for r in rows),late=sum(r["late"] for r in rows),
                branches=sum(r["branch_called"] for r in rows),pair_calls=len(called),
                pair_success=sum(r["pair_ok"] for r in called),
                pair_ms=mean(r["pair_ms"] for r in called) if called else None,
                mean_init_ms=1000*mean(r["init_s"] for r in rows),
                mean_remaining_ms=1000*mean(r["remaining_s"] for r in rows),
                mean_elapsed_ms=1000*mean(r["elapsed_s"] for r in rows),
                mean_loss=mean(r["loss"] for r in rows),
                mean_strict_length=mean(r["objective"] for r in strict) if strict else None,
                ref_n=len(paired_refs),
                ref_gap_pct=100*mean(r["objective"]/r["reference"]-1 for r in paired_refs)
                if paired_refs else None)


def paired(a,b,key):
    assert [r["case"] for r in a] == [r["case"] for r in b]
    if not a:
        return dict(n=0)
    x,y = (np.array([r[key] for r in rows],dtype=float) for rows in (a,b))
    idx = np.random.default_rng(121296).integers(len(x),size=(10000,len(x)))
    def ci(v):
        return np.quantile(v,[.025,.975]).tolist()
    gain = 100*(x-y)/x
    return dict(n=len(x), mean_a=x.mean(),mean_b=y.mean(),
                wins=int(sum(y<x)), ties=int(sum(x==y)), losses=int(sum(y>x)),
                relative_sum_pct=100*(1-y.sum()/x.sum()),
                relative_sum_ci=ci(100*(1-y[idx].sum(1)/x[idx].sum(1))),
                mean_pct=gain.mean(), mean_ci=ci(gain[idx].mean(1)))


def main(path):
    from tools.eval_bilevel_v3 import load_suite
    cases = load_suite("cvrp", "cvrp_ext_cvrplib_x_100")["instances"]
    cases = {c["instance_id"]:c for c in cases}
    rows = [json.loads(line) for line in (path/"public.jsonl").read_text().splitlines()]
    for row in rows:
        case = cases[row["case"]]
        for field,cost in [("initial_routes","initial_cost"),("routes","objective")]:
            if field in row:
                assert audit(case,row[field]) == row[cost]
        assert row["strict"] == ("objective" in row and row["elapsed_s"]<=row["seconds"])
        assert row["loss"] == (row["objective"] if row["strict"] else row["penalty"])
    modes = ["original","extend","late","early"]
    assert len(rows)==len(cases)*len(modes)
    grouped = {m:{r["case"]:r for r in rows if r["mode"]==m} for m in modes}
    assert all(set(grouped[m])==set(cases) for m in modes)
    report = {}
    for group,keys in [
        ("all",list(cases)), ("original_failed",[i for i in cases if "failure" in grouped["original"][i]]),
        ("common",[i for i in cases if all(grouped[m][i]["strict"] for m in modes)])]:
        part = {m:[grouped[m][i] for i in keys] for m in modes}
        report[group] = {m:describe(part[m]) for m in modes}
    for a,b in [("original","early"),("extend","late"),("late","early")]:
        common = [i for i in cases if grouped[a][i]["strict"] and grouped[b][i]["strict"]]
        report[a+"-"+b] = {
            key:paired(*([grouped[m][i] for i in ids] for m in (a,b)),key)
            for key,ids in [("loss",cases),("objective",common)]}
    report["original_failures"] = sorted(i for i in cases if "failure" in grouped["original"][i])
    report["early_not_strict"] = sorted(i for i in cases if not grouped["early"][i]["strict"])
    (path/"report.json").write_text(json.dumps(report,indent=2,allow_nan=False))
    print(json.dumps(report["all"],indent=2))


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("out",type=Path)
    main(parser.parse_args().out)
