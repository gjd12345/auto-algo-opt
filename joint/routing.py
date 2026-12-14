"""Joint free-fleet design: per-operation causal schedules on the two SISR structures."""
from math import isfinite, fsum
from time import perf_counter as clock

import numpy as np
from numba import njit

from .fast import fast_recreate
from .recombine import matched
from .priority import priority
from .portfolio import Alternative
from .finish import apply as finalize
from random import Random
from postmid.develop import (CONFIGS, cv, dev, prepare_instance_arrays,
                             run_cvrp_configured, verify_cvrp_solution)

R, I = cv._RUIN.name, cv._RECREATE.name
BASE = cv.compile_program(cv.CLASSIC_SISR_V2_PROGRAM)
STRUCTURES = {"strong": CONFIGS[0], "strict": CONFIGS[5]}


def _destroy(radial, saving, detour, angular, shell, slack, scale, rho, frac, stagnation):
    # Frozen generated coefficients, copied from the prior prospective protocol.
    return 1.8 * saving - 1.1 * shell - 1.2 * detour


@njit(cache=True)
def _insert(radius, opening, delta, regret, marginal, expansion, radial, load, overload, new, slack):
    out = np.empty(len(delta))
    for j in range(len(delta)):
        out[j] = (.7 * regret[j] - delta[j] + radius * expansion[j]
                  - .3 * load[j] + opening * new[j])
    return out


def _check(task):
    if task != "cvrp":
        raise ValueError("expected cvrp")


def candidates(task):
    _check(task)
    never, always = [0, 0, 0], [1000000, 0, 0]
    six, recent = [6, 0, 0], [6, 20, 4]
    choices = [
        ("classic", "classic", never, never, 1.7, 1.),
        ("static", "static", always, always, 1.7, 1.),
        ("static_radial", "static", always, always, 2., 1.),
        ("static_light", "static", always, always, .6, 1.),
        ("six", "shared", six, six, 1.7, .85),
        ("recent", "shared", recent, recent, 1.7, .85),
        ("early", "shared", [18, 0, 0], [18, 0, 0], 1.7, 1.),
        ("shorter", "shared", [3, 12, 2], [3, 12, 2], 1.7, .85),
        ("longer", "shared", [9, 30, 5], [9, 30, 5], 1.7, .85),
        ("recent_radial", "shared", recent, recent, 2., .85),
        ("recent_light", "shared", recent, recent, .6, .85),
        ("split_destroy", "split", recent, six, 1.7, .85),
        ("split_insert", "split", six, recent, 1.7, .85),
        ("split_lag", "split", recent, [6, 40, 2], 1.7, .85),
    ]
    return [dict(structure=m, policy=name, family=family, destroy=d.copy(), insert=i.copy(),
                 radius=radius, cutoff=cutoff)
            for m in STRUCTURES for name, family, d, i, radius, cutoff in choices]


def _active(schedule, i, gap):
    first, period, width = schedule
    return i < first or (period > 0 and gap >= period and gap % period < width)


class _Policy:
    def __init__(self, spec, start, seconds):
        self.degree = spec.get("degree", 0)
        self.mode = spec.get("ruin", "original")
        if not isinstance(self.degree,int) or self.degree < 0 or self.mode not in ("original","compact","pulse","scaled"):
            raise ValueError("invalid neighborhood")
        if spec['structure'] != 'strong' and (self.degree or self.mode!='original'):
            raise ValueError("requested geometry only supported by the strong kernel")
        self.span = None if self.mode == "original" else self._span
        self.direct = spec.get('direct','none')
        if self.direct not in ('none','near','far','index','radial_load','dispersion') or (
                self.direct!='none' and spec['structure']!='strong'):
            raise ValueError('incompatible singleton operator')
        self.alternative=Alternative(spec) if spec.get('second') else None
        self.explicit = 0
        self.matching=spec.get('matching','none')
        self.match_ratio=float(spec.get('match_ratio',1.))
        self.match_counts=[0,0,0.]
        self.priority=spec.get('priority')
        self.frozen_gap=bool(spec.get('frozen_gap',False))
        if self.priority is not None and (len(self.priority)!=3 or not np.isfinite(self.priority).all()
            or not spec.get('compiled') or self.direct!='none' or self.matching!='none'
            or spec.get('split','full')!='full'):
            raise ValueError('invalid order operator')
        self.exchange_rng=None
        if self.matching!='none':
            if (self.matching not in ('savings','exchange') or not spec.get('compiled')
                or self.direct!='none' or spec.get('split','full')!='full' or not 0<self.match_ratio<=1):
                raise ValueError('invalid matching operator')
            if self.matching=='exchange':
                self.exchange_rng=Random(int(spec['exchange_seed']))
        self.graph_mode = spec.get('graph_mode','static')
        self.full_count = 0
        self.split_mode = {"full":0,"head":1,"tail":2,"even":3}[spec.get("split","full")]
        self.fraction = float(spec.get("fraction",1))
        if self.split_mode and (not spec.get("compiled") or self.direct!="none" or not 0 < self.fraction <= 1):
            raise ValueError('incompatible split mode')
        self.compact = 0
        opening = float(spec.get("opening",.4))
        if not -2 <= opening <= 2:
            raise ValueError("invalid route incentive")
        self.d, self.i = spec["destroy"], spec["insert"]
        for schedule in (self.d, self.i):
            first, period, width = schedule
            if (not all(type(x) is int for x in schedule)
                    or first < 0 or not 0 <= width <= period):
                raise ValueError("invalid schedule")
        radius = float(spec["radius"])
        cutoff = float(spec["cutoff"])
        if not -2 <= radius <= 2 or not 0 <= cutoff <= 1:
            raise ValueError("invalid coefficient or cutoff")
        if spec.get('compiled') and spec["structure"]!='strong':
            raise ValueError('compiled recreate requires strong kernel')
        self.radius,self.opening=radius,opening
        self.compiled=self._compiled if spec.get('compiled') else None
        self.opened=[0,0]
        self.inserts=[0,0]
        self.repair_time=0.
        self.actions=0
        self.start = start
        self.stop = (float("inf") if seconds is None and cutoff else
                     start + (seconds or 0.) * cutoff)
        self.events = []
        self.used = [0, 0]
        self.calls = [0, 0]
        self.cost = [0., 0.]
        self.control = 0.
        self.started = 0
        self.both = 0
        self.bank = [{R: self.wrap(_destroy if d else BASE[R], 0),
                      I: self.wrap((lambda *x: _insert(radius, opening, *x)) if i else BASE[I], 1)}
                     for d in (False, True) for i in (False, True)]

    def _compiled(self,routes,removed,dirty,d,weights,radii,penalty):
        t=clock()
        if self.generated and self.priority is not None:
            ids=priority(routes,removed,d,weights,penalty,self.priority,self.frozen_gap)
            dirty.update(range(len(routes),len(routes)+len(ids)))
            routes.extend([u] for u in ids)
            self.explicit+=len(ids)
            self.opened[1]+=len(ids)
            self.inserts[1]+=len(ids)
            self.actions+=len(ids)*(len(ids)+1)//2
            self.repair_time+=clock()-t
            return
        if self.generated and self.matching!='none':
            groups,pairs,saved,edges=matched(removed,d,weights,self.match_ratio,self.exchange_rng)
            dirty.update(range(len(routes),len(routes)+len(groups)))
            routes.extend(groups)
            self.match_counts[0]+=1
            self.match_counts[1]+=pairs
            self.match_counts[2]+=saved
            self.opened[1]+=len(groups)
            self.inserts[1]+=len(removed)
            self.actions+=edges
            self.repair_time+=clock()-t
            return
        quota=max(1,round(len(removed)*self.fraction)) if self.split_mode else 0
        opened, actions=fast_recreate(routes,removed,dirty,d,weights,radii,penalty,
                                     self.generated,self.radius,self.opening,self.split_mode,quota)
        self.repair_time+=clock()-t
        self.actions+=actions
        self.opened[int(self.generated)]+=opened
        self.inserts[int(self.generated)]+=len(removed)

    def singleton_order(self, removed, radii, weights, d):
        # Ordering affects first-improvement search even when the partition is identical.
        if not self.direct_active:
            return None
        self.explicit += len(removed)
        if self.direct=='index':
            return removed
        if self.direct=='near':
            return sorted(removed,key=lambda u:radii[u])
        if self.direct=='far':
            return sorted(removed,key=lambda u:-radii[u])
        if self.direct=='radial_load':
            return sorted(removed,key=lambda u:radii[u]+weights[u])
        # Larger separation between the first and second unremoved neighbors first.
        keep=np.ones(len(d),dtype=bool)
        keep[removed]=False
        if keep.sum()<2:
            return removed
        nearest=np.partition(d[removed][:,keep],1,axis=1)
        utility=.7*(nearest[:,1]-nearest[:,0])-.3*(radii[removed]+weights[removed])
        return [removed[i] for i in np.argsort(-utility,kind="stable")]

    def _span(self, n, lo, hi, i, gap):
        # A large perturbation is available during opening and a stalled restart.
        if self.mode == "pulse" and (i < 6 or gap >= 20 and gap % 20 < 4):
            return lo, hi
        upper = min(hi, max(4, round(n ** .5 * (1.5 if self.mode == "scaled" else 1.))))
        self.compact += 1
        return max(1, min(upper, max(3, upper // 3))), upper

    def wrap(self, fn, index):
        def score(*x):
            t = clock()
            result = fn(*x)
            self.cost[index] += clock() - t
            self.calls[index] += 1
            return result
        return score

    def initial(self, value):
        self.events.append((0, clock() - self.start, value))

    def update(self, i, value, best):
        self.events.append((i + 1, clock() - self.start, value))

    def choose(self, i, features, best, gap):
        t = clock()
        d = t <= self.stop and _active(self.d, i, gap)
        r = t <= self.stop and _active(self.i, i, gap)
        self.generated=r
        self.direct_active = r and self.direct!="none"
        self.full = ((self.graph_mode=='intensify' and not r) or
                     (self.graph_mode=='explore' and r) or
                     (self.graph_mode=='after' and gap==0) or
                     (self.graph_mode=='refresh' and (i%12==11 or gap==0)))
        self.full_count += self.full
        self.started += 1
        self.used[0] += d
        self.used[1] += r
        self.both += d and r
        hooks = self.bank[2 * d + r]
        self.control += clock() - t
        return hooks


def cases(task):
    _check(task)
    return dev()


def solve(task, candidate, case, seed, seconds, rounds):
    """Time to return includes all control work; certificate checks are external."""
    _check(task)
    if seconds is not None and (not isfinite(seconds) or seconds <= 0):
        raise ValueError("expected a positive deadline")
    start = clock()
    d, w, q = prepare_instance_arrays(case)
    ctl = _Policy(candidate, start, seconds)
    # The finite deadline selects the same CW implementation for both protocols.
    share=float(candidate.get('main_share',.93))
    if not 0<share<=1:raise ValueError('invalid main share')
    ms = 1e6 if seconds is None else 1000 * max(0., share * seconds - (clock() - start))
    paths, info = run_cvrp_configured(d, w, q, config=STRUCTURES[candidate["structure"]],
                                      program={"_policy": ctl}, seed=seed, max_iterations=rounds,
                                      time_budget_ms=ms)
    length = float(info["tour_length"])
    final=None
    if candidate.get("finish"):
        if seconds is None:raise ValueError("terminal policy needs deployment time")
        paths,length,final=finalize(candidate["finish"],paths,length,d,w,q,start+seconds)
        if final["gain"]>0:
            ctl.update(info["iterations_completed"],length,paths)
    elapsed = clock() - start
    if not verify_cvrp_solution(case, paths)["valid"]:
        raise ValueError("invalid route certificate")
    reconstructed = fsum(d[a, b] for path in paths for a, b in zip(path, path[1:]))
    if abs(reconstructed - length) > 1e-7 or not isfinite(length):
        raise ValueError("inconsistent returned distance")
    if ctl.events and abs(ctl.events[-1][2] - length) > 1e-7:
        raise ValueError("inconsistent incumbent")
    ok = elapsed <= seconds if seconds is not None else info["iterations_completed"] == rounds
    return dict(length=length, loss=length if ok else 1 + 2 * (len(w) - 1) * float(d.max()),
                elapsed=elapsed, ok=ok, it=info["iterations_completed"], solution=paths,
                initial=ctl.events[0][2] if ctl.events else length, events=ctl.events,
                used=ctl.used, started=ctl.started, both=ctl.both, calls=ctl.calls,
                cost=ctl.cost, control=ctl.control, compact=ctl.compact, explicit=ctl.explicit,full_count=ctl.full_count,
                opened=ctl.opened,inserts=ctl.inserts,repair_seconds=ctl.repair_time,
                actions=ctl.actions,matching=ctl.match_counts,
                second=ctl.alternative.stats() if ctl.alternative else None,final=final)


def warm(task):
    c = cases(task)[0]
    for spec in candidates(task):
        if spec["policy"] in {"classic", "static"}:
            solve(task, spec, c, 141, None, 3)
            if spec['structure']=='strong':
                solve(task,dict(spec,compiled=True),c,141,None,3)