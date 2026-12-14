"""Fit limited extra repair opportunities from paired incumbent improvements."""
from pathlib import Path
import json,sys
from time import perf_counter
from random import Random
import numpy as np
from .recombine import matched

class Alternative:
    def __init__(self,policy):
        self.schedule={int(t):k for t,k in policy['second'].items()}
        self.seed=policy['second_seed']
        self.visits=0
        self.wins=0
        self.saved=0.
        self.elapsed=0.
    def attempt(self,t,state,d,w,demands,capacity,deadline,neighbors,adjacent,incumbent):
        from .routing import cv
        if cv._expired(deadline):return None
        start=perf_counter()
        try:
            routes,removed,dirty,penalty=state
            mode=self.schedule[t]
            if mode=='single':groups=[[u] for u in removed]
            else:
                rng=Random(self.seed+t) if mode.startswith('rand') else None
                groups,_,_,_=matched(removed,d,w,.5 if mode.endswith('half') else 1.,rng)
            dirty.update(range(len(routes),len(routes)+len(groups)))
            routes.extend(groups)
            if cv._expired(deadline):return None
            self.visits+=1
            candidate,_=cv.kernels.local_search(routes,d,w,neighbors,adjacent,dirty=dirty,
                exact=False,limit=cv.kernels.MAX_LOAD,penalty=penalty)
            if cv._expired(deadline):return None
            if cv._overload(candidate,w)>cv.kernels.EPS:
                candidate=cv._repair(candidate,d,w,demands,capacity,None,deadline)
            if candidate is None or cv._expired(deadline):return None
            cost=cv._cost(candidate,d)
            if cost<incumbent-cv.kernels.EPS:
                self.wins+=1
                self.saved+=incumbent-cost
                return candidate
            return None
        finally:self.elapsed+=perf_counter()-start
    def stats(self):
        return dict(visits=self.visits,wins=self.wins,saved_normalized=self.saved,elapsed=self.elapsed)

names=['single','half','full','randhalf','randfull']
def cube(rows):
    v=np.zeros((24,6,len(names)))
    filled=set()
    for r in rows:
        t=r['t']
        if t>=6:continue
        obs=r['obs']
        v[r['i'],t]=[max(0.,obs['recent']['inc']-obs[k]['inc']) for k in names]
        filled.add((r['i'],t))
    assert len(filled)==144
    return v

def choose(v,slots,kind):
    means=v.mean(0)
    if kind=='shared':
        # Choose one operation and its best subset of rounds.
        score=np.sort(means,axis=0)[-slots:].sum(0)
        op=int(score.argmax())
        use=np.argsort(-means[:,op],kind='stable')[:slots]
        return {int(t):op for t in use}
    if kind=='static':
        op=int(means.sum(0).argmax())
        return {t:op for t in range(slots)}
    if kind=='mixed':
        j=means.argmax(1)
        return {int(t):int(j[t]) for t in np.argsort(-means.max(1),kind='stable')[:slots]}
    raise ValueError(kind)

def design(rows,slots=2):
    v=cube(rows)
    out={}
    for mode in ['static','shared','mixed']:
        folds=[]
        for i in range(len(v)):
            picked=choose(np.delete(v,i,0),slots,mode)
            folds.append(float(sum(v[i,t,j] for t,j in picked.items())))
        plan=choose(v,slots,mode)
        out[mode]=dict(schedule={str(t):names[j] for t,j in plan.items()},
                       loo=sum(folds),training=float(sum(v[:,t,j].sum() for t,j in plan.items())),by_case=folds)
    return dict(methods=out,selection=max(out,key=lambda k:out[k]['loo']),slots=slots)

if __name__=='__main__':
    from .search import write
    result=design(list(map(json.loads,Path(sys.argv[1]).read_bytes().splitlines())))
    write(Path(sys.argv[2]),result)
    for k,v in result['methods'].items():print(k,v['schedule'],v['training'],v['loo'])