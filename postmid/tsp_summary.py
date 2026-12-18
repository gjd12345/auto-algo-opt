"""Compute TSP decision, potential, and scale results from the audit records."""
import json
from pathlib import Path
import sys

import numpy as np


def analyze(dev):
    by = {}
    for row in dev["data"]:
        by.setdefault((row["config"], row["rule"]), {})[row["case"]] = row
    names = sorted(by[0, "base"])
    def scores(j, name):
        return np.array([by[j, name][x]["cost"] for x in names])
    base = scores(0, "base")
    generators = {}
    for name, ts in dev["generators"].items():
        labels = ["base"] + [f"{name}{i}" for i in range(len(ts))]
        values = [scores(0, key) for key in labels]
        # Select by mean of instance ratios to the same default solution.
        loss = np.array([np.mean(x/base) for x in values])
        best = int(loss.argmin())
        body = [r for k in labels[1:] for r in by[0, k].values()]
        w, t, l, diverged = 0, 0, 0, 0
        for r in body:
            diff = r["cost"]/by[0, "base"][r["case"]]["cost"] - 1
            w += diff < -1.e-10
            t += abs(diff) <= 1.e-10
            l += diff > 1.e-10
            diverged += r["first_changed"] is not None
        generators[name] = dict(labels=labels, gain_pct=((1-loss)*100).tolist(),
            best=labels[best], theta=0 if not best else ts[best-1],
            aggregate_pct=100*(1-values[best].sum()/base.sum()), states=len(body)*dev["steps"],
            ranks=sum(r["changed_order"] for r in body), hits=sum(r["changed_choice"] for r in body),
            wtl=[w,t,l], divergent=diverged, evaluations=len(body),
            sum_task_sec=sum(r["seconds"] for r in body))
    arr = np.array([[np.mean(scores(j,k)/base) for k in dev["pool"]] for j in range(len(dev["configs"]))])
    d = arr[:,0]
    v = arr.min(axis=1)
    gain = d-v
    assert np.allclose(v - v.min(), (gain[None,:]-gain[:,None] - (d[None,:]-d[:,None])).max(axis=1))
    structures = []
    for j in range(len(arr)):
        structures.append(dict(j=j, default=d[j], optimum=v[j], potential=gain[j],
            default_rank=int((d < d[j]-1.e-10).sum()+1), best_rank=int((v < v[j]-1.e-10).sum()+1),
            regret=v[j]-v.min(), winner=dev["pool"][int(arr[j].argmin())],
            best_curve=np.minimum.accumulate(arr[j]).tolist(), losses=arr[j].tolist()))
    tie = np.flatnonzero(d <= d.min()+1.e-4)
    return dict(generators=generators, structures=structures, ties_1bp=tie.tolist(),
                tie_regret=(v[tie]-v.min()).tolist(), dev_cases=len(names),
                total_solves=len(dev["data"]), wall=dev["wall"], overhead=dev["overhead"])


def scale_summary(rows):
    out = []
    for stable in (False, True):
        for grid in (False, True):
            r = [s for s in rows if s["stable"] == stable and s["case"].startswith("grid")==grid]
            out.append(dict(stable=stable, grid=grid, n=len(r),
                pi=sum(s["pi_error"]>1.e-10 for s in r), alpha=sum(s["alpha_error"]>1.e-10 for s in r),
                ranks=sum(s["rank_flips"]>0 for s in r), decisions=sum(not s["same_actions"] for s in r),
                tours=sum(not s["same_tour"] for s in r),
                cost=sum(abs(s["cost"]/s["base_cost"]-1)>1.e-10 for s in r)))
    return out


if __name__ == "__main__":
    root = Path(sys.argv[1])
    results = analyze(json.loads((root/"dev.json").read_bytes()))
    results["scale"] = scale_summary(json.loads((root/"scale.json").read_bytes()))
    with (root/"summary.json").open("x") as f:
        json.dump(results, f, indent=2, allow_nan=False)
