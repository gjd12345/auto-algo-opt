"""Strictly causal integer-stream experiments. Units: bins; one hook per arrival."""
import argparse
from bisect import bisect_right, insort
from collections import Counter
import gzip
import hashlib
from itertools import product
import json
from pathlib import Path
import time

import numpy as np
from agent_skill_loop.interface_design import obp_v2 as v
from postmid.obp_proof import State
from postmid.breakpoints import hull


def digest(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def reference(items, q):
    return v.run_obp_v2(iter(items), q)[0]


def affine(theta):
    return lambda *f: -f[1] - theta*f[9]


class Risk:
    """An independent causal load model used to see actual unreserved room.
    The shadow runner still makes and validates each placement.
    """
    def __init__(self, q, k):
        self.q, self.k = q, k
        self.seen = []
        self.state = State()
        self.slots = []
        self.risk = 0

    def __call__(self, *f):
        q = self.q
        w = round(float(f[0][0])*q)
        insort(self.seen, w)
        choices = list(self.state.moves(w, q, self.k))
        assert len(choices) == len(f[1]) and w > 0
        n = len(choices)-int(f[-1][-1])
        # Recover free space just after BF reserved its suffix and before committing.
        ref = choices[0][2].shadow
        slack = [(ref[i] or q) - self.state.physical[i] for _, i, _ in choices[:n]]
        winner = min(range(n), key=slack.__getitem__) if n else 0
        if n and n < len(choices) and not choices[-1][2].shadow[-1] and choices[-1][1] == len(self.state.shadow):
            # Reserve the last large slot, or split a medium item if several
            # empirical large complements would fit in the newly created slot.
            hits = bisect_right(self.seen, q-w) - bisect_right(self.seen, q//2)
            large = sum(2*x > q for x in slack)
            if (len(self.seen) >= 16 and 2*w < q and hits*6 >= len(self.seen)
                    and (large == 0 or (large == 1 and 2*slack[winner] > q >= 2*(slack[winner]-w)))):
                winner = n
                self.risk += 1
        _, slot, self.state = choices[winner]
        self.slots.append(slot)
        scores = np.zeros(len(choices))
        scores[winner] = 1.
        return scores


def method(name, q, theta=0.):
    if name == "bf":
        return v.ANYFIT, affine(0.), 0, 0
    if name == "mix":
        return v.ANYFIT, affine(theta), 0, 0
    if name == "forced":
        return v.ANYFIT, v.THEOREM_C2_ANALYTICAL_AF, 0, 0
    if name == "active":
        return v.OPEN_AWARE, v.THEOREM_C2_GUARDED_OA, 0, 0
    if name == "protected":
        return v.GUARDED_ANYFIT, v.THEOREM_C2_ANALYTICAL_AF, 8, 0
    if name == "adaptive":
        return v.GUARDED_OPEN_AWARE, Risk(q, 8), 8, 0
    if name in ("k1", "k2", "k8", "growing"):
        return v.GUARDED_OPEN_AWARE, v.THEOREM_C2_GUARDED_OA, (
            1 if name == "growing" else int(name[1:])), .005 if name == "growing" else 0
    raise ValueError(name)


class Observe:
    def __init__(self, score, collect=False):
        self.score = score
        self.states = [] if collect else None
        self.counts = Counter()
        self.arrivals = 0

    def __call__(self, *f):
        self.arrivals += 1
        scores = self.score(*f)
        n = len(scores)
        self.counts["options"] += n
        if n > 1:
            j = int(np.argmax(scores))
            self.counts["choice_steps"] += 1
            self.counts["distinct_residual_steps"] += int(np.ptp(f[1]) > 0)
            self.counts["not_tightest"] += int(np.argmin(f[1]) != j)
            self.counts["proactive"] += int(f[-1][j])
            if self.states is not None:
                self.states.append((-f[1], -f[9]))
        return scores


def solve(d, name, theta=0., collect=False):
    q, items = d["capacity"], d["items"]
    space, score, k, rate = method(name, q, theta)
    obs = Observe(score, collect)

    def arrivals():
        for t, x in enumerate(items):
            assert obs.arrivals == t
            yield x
    a, m = v.run_obp_v2(arrivals(), q, obs, action_space=space, b0=k, eps=rate, capture_merge_sequence=True)
    check = v.verify_obp_v2(items, q, a, action_space=space)
    assert check["valid"] and obs.arrivals == len(items)
    if isinstance(score, Risk):
        assert m["placement_slot_trace"] == score.slots
    bf = d["bf"]
    if name in ("bf","protected"):
        assert a == bf
    delta = np.maximum.accumulate(a) - np.maximum.accumulate(bf)
    first = next((t for t, x in enumerate(delta) if x > 0), None)
    catch = None if first is None else next((t+1 for t in range(first+1,len(items)) if delta[t] <= 0), None)
    result = dict(id=d["instance_id"], regime=d["obp_regime"], method=name, theta=theta,
                  bins=max(a)+1, bf=max(bf)+1, n=len(items), max_excess=int(max(0, delta.max())),
                  first_behind=first+1 if first is not None else None, first_catch=catch,
                  end_behind=bool(delta[-1]>0), ever_unrecovered=first is not None and catch is None,
                  first_diff=next((t+1 for t, (x,y) in enumerate(zip(a,bf)) if x!=y), None),
                  diff=sum(x!=y for x,y in zip(a,bf)), **obs.counts)
    trace = dict(id=d["instance_id"], method=name, theta=theta, assignments=a)
    if "placement_slot_trace" in m:
        trace.update(actual=m["placement_slot_trace"], shadow=m["shadow_slot_trace"])
        mapped, active = set(), set()
        diverted = 0
        for j, i, gap, limit in zip(trace["shadow"],trace["actual"],delta,m["allowance_prefix"],strict=True):
            mapped.add(j)
            active.add(i)
            diverted += int(i!=j)
            e, u = len(active-mapped), len(mapped-active)
            assert gap == e-u and e <= limit and -gap <= max(0,e-1)
        result.update(extra=e, unactivated=u, diverted=diverted)
    return result, trace, obs.states


def proposals(states, count):
    roots = []
    for b, u in states:
        points = hull(b,u,0.,2.)
        for i,x in enumerate(points):
            left, right = (x+(points[i-1] if i else 0.))/2, (x+(points[i+1] if i+1<len(points) else 2.))/2
            if len({int(np.argmax(b+z*u)) for z in (left,x,right)}) > 1:
                roots.append(x)
    roots = np.sort(roots)
    grid = np.linspace(0.,2.,count+1)[1:].tolist()
    critical = []
    if len(roots):
        for i in range(count):
            x = roots[int((i+.5)*len(roots)/count)]
            j = np.searchsorted(roots,x,side="right")
            y = float((x+(roots[j] if j < len(roots) else 2.))/2)
            if y not in critical and y > 0:
                critical.append(y)
    critical += [x for x in grid if x not in critical][:count-len(critical)]
    return dict(critical=critical, grid=grid,
                random=np.random.default_rng(20261212).uniform(0.,2.,count).tolist()), len(roots)


def intervention(states, theta):
    out = Counter()
    for b, u in states:
        s = b+theta*u
        out["rank"] += int(not np.array_equal(np.argsort(-s,kind="stable"), np.argsort(-b,kind="stable")))
        out["action"] += int(np.argmax(s)!=np.argmax(b))
        out["scale_error"] += int(np.argmax(s)!=np.argmax(2*s))
    return dict(states=len(states), **out)


def prepare(samples):
    for d in samples:
        d["bf"] = reference(d["items"], d["capacity"])
    return samples


def develop(out):
    samples = prepare(v.load_obp_v2_stream_suite(v.DEV_SUITE)["instances"])
    states = []
    rows = []
    def evaluate(name, theta=0., source="baseline"):
        start = time.process_time()
        runs = [solve(d, name, theta, name=="bf") for d in samples]
        if name == "bf":
            states.extend(s for _,_,ss in runs for s in ss)
        for r, trace, _ in runs:
            rows.append(dict(source=source,**r))
            tracefile.write(json.dumps(dict(source=source,**trace))+"\n")
        return dict(method=name, source=source, theta=theta, bins=sum(r["bins"] for r,_,_ in runs),
                    cpu_s=time.process_time()-start)
    with gzip.open(out/"dev-traces.jsonl.gz","xt",encoding="utf8") as tracefile:
        scores = [evaluate(name) for name in BASE]
        start = time.process_time()
        candidates, events = proposals(states, 6)
        cost = time.process_time()-start
        for src, values in candidates.items():
            scores.extend(evaluate("mix",x,src) for x in values)
    summary = dict(events=events, features_cpu_s=cost, scores=scores, rows=rows,
                   intervention=[dict(theta=x, **intervention(states,x)) for x in sum(candidates.values(),[])])
    (out/"dev.json").write_text(json.dumps(summary,indent=1))
    print(events, [(r["source"], r["method"], round(r["theta"],4), r["bins"]) for r in scores])


BASE = ["bf","forced","active","protected","k1","k2","k8","growing","adaptive"]


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("out",type=Path)
    develop(parser.parse_args().out)
