"""Fixed-round TSP transfer on existing development data only. Run as a module."""
import json
import os
import sys
import time
from pathlib import Path

for key in ("OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS", "OMP_NUM_THREADS", "NUMBA_NUM_THREADS"):
    os.environ[key] = "1"

import numpy as np
from tools import eval_tsp_quality as quality, eval_tsp_v2 as evaluation
from agent_skill_loop.interface_design.tsp_v2 import tsp_v2_alpha_gls, _STAGNATION_LIMIT

SOURCE = Path("experiments/quality_v2/tsp_live/solvers_eval.json")
FROZEN = "ours_v2_math_tsp_s20261124"
PERIOD = _STAGNATION_LIMIT
ROUNDS = 8 * PERIOD
OPTIONS = dict(seed=20261124, max_iterations=ROUNDS)
ARMS = ("classic", "full", "early", "stall", "analytic")


def solve(matrix, arm, hooks):
    trace = []
    def schedule(*x):
        start = time.perf_counter_ns()
        if arm == "early":
            rule = "full" if len(trace) < PERIOD else "classic"
        elif arm == "stall":
            rule = "full" if x[7][0] >= 1 else "classic"
        else:
            rule = arm
        score = hooks[rule](*x)
        trace.append((x, rule, time.perf_counter_ns() - start))
        return score

    start = time.perf_counter_ns()
    tour, meta = tsp_v2_alpha_gls(matrix, schedule, template_options=OPTIONS, capture_merge_sequence=True)
    elapsed = (time.perf_counter_ns() - start) / 1e6
    cost = float(matrix[tour, np.roll(tour, -1)].sum())
    assert sorted(tour) == list(range(len(matrix))) and np.isclose(cost, meta["best_cost"], rtol=1e-12)
    lower = meta["diagnostics"]["L_1T"]
    assert 0 < lower <= cost + 1e-9 and len(trace) == ROUNDS
    unit = lower / len(matrix)
    rows = []
    for (x, rule, ns), action in zip(trace, meta["construction_actions"], strict=True):
        c, f = [int(np.argmax(hooks[k](*x))) for k in ("classic", "full")]
        rows.append(dict(best=float(lower + x[4][0]*unit), stagnation=float(x[7][0]),
                         mode=rule, ns=ns, edge=action, changed=c != f,
                         alpha_classic=float(x[1][c]), alpha_full=float(x[1][f]),
                         gap=float(x[4][0])))
    path = [r["best"] for r in rows] + [cost]
    assert max(np.diff(path)) <= 1e-9
    return dict(cost=cost, lower=lower, ms=elapsed, kicks=meta["kicks"], trace=rows)


def paired(data, key, rng):
    delta = np.array([100*(1-r[key]["cost"]/r["classic"]["cost"]) for r in data])
    return dict(gain=float(delta.mean()), ci=np.quantile(
        rng.choice(delta, (10000,len(delta))).mean(1), [.025,.975]).tolist(),
        wtl=[int(np.sum(x)) for x in (delta>1e-8,abs(delta)<=1e-8,delta< -1e-8)],
        elapsed_ms=float(np.mean([r[key]["ms"] for r in data])),
        score_us=float(np.mean([t["ns"] for r in data for t in r[key]["trace"]])/1000),
        non_classic=sum(t["mode"]!="classic" for r in data for t in r[key]["trace"]))


def main(out):
    suite = quality.load_tsp_quality_suite(quality.DEV_SUITE)
    roster = evaluation._load_manifests(SOURCE)
    solvers = {k:evaluation._compile_solver(k,m,OPTIONS) for k,m in {
        "classic":evaluation.BUILTINS[evaluation.CLASSIC], "full":roster[FROZEN],
        "analytic":evaluation.BUILTINS[evaluation.THEOREM]}.items()}
    hooks = {k:s.run.keywords["hook"] for k,s in solvers.items()}
    warm = np.random.default_rng(0).random((12,2))
    solve(np.linalg.norm(warm[:,None]-warm[None,:],axis=2), "classic", hooks)
    data = []
    for i,instance in enumerate(suite["instances"]):
        matrix = quality.compute_tsp_distance_matrix(instance["coordinates"],
            distance_convention=suite["distance_convention"])
        row = dict(id=instance["instance_id"], n=len(matrix))
        order = i % len(ARMS)
        for key in ARMS[order:]+ARMS[:order]:
            row[key] = solve(matrix,key,hooks)
        assert len({row[key]["trace"][0]["best"] for key in ARMS}) == 1
        for a,b in zip(row["early"]["trace"][:PERIOD],row["full"]["trace"][:PERIOD]):
            assert (a["edge"],a["best"]) == (b["edge"],b["best"])
        for a,b in zip(row["stall"]["trace"],row["classic"]["trace"]):
            if a["mode"]=="full":
                break
            assert (a["edge"],a["best"]) == (b["edge"],b["best"])
        if i == 0:
            scaled = solve(matrix*8,"full",hooks)
            assert [t["edge"] for t in scaled["trace"]] == [t["edge"] for t in row["full"]["trace"]]
            assert abs(scaled["cost"]/8 - row["full"]["cost"]) < 1e-9
        data.append(row)
    rng = np.random.default_rng(601)
    summary = {k:paired(data,k,rng) for k in ARMS}
    for name,eligible in (("early",lambda j,s:j<PERIOD),("stalled",lambda j,s:s>=1),
                          ("other",lambda j,s:j>=PERIOD and s<1)):
        sample = [t for r in data for j,t in enumerate(r["classic"]["trace"])
                  if eligible(j,t["stagnation"])]
        summary[name+"_diagnostics"] = dict(n=len(sample), changed=sum(t["changed"] for t in sample),
            forced=[sum(t[k]>t["gap"]+1e-10 for t in sample) for k in ("alpha_classic","alpha_full")])
    result = dict(options=OPTIONS, suite=quality.DEV_SUITE, frozen=FROZEN,
                  provenance={k:s.provenance for k,s in solvers.items()}, summary=summary, data=data)
    with out.open("x",encoding="utf8") as stream:
        json.dump(result,stream,allow_nan=False)
    print(json.dumps(summary,indent=2))


if __name__ == "__main__":
    main(Path(sys.argv[1]))
