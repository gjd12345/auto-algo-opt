"""Offline one-move interventions. Only the unchanged adaptive trajectory advances."""
from pathlib import Path
from random import Random
from unittest.mock import patch
import sys,json
import numpy as np
from . import routing as rt
from .discover import make
from .sample import sample
from .search import write
from .recombine import matched
from .fast import fast_recreate
cv=rt.cv

def collect(case,i,seed,rounds):
    raw,dem,cap=rt.prepare_instance_arrays(case)
    scale=float(raw[0].max()) or 1.
    original=rt._Policy._compiled
    search=cv.kernels.local_search
    forks=[]
    pending=[]
    def save(policy,routes,removed,dirty,d,w,radii,penalty):
        if policy.generated:
            pending.append((policy.started-1,[r[:] for r in routes],list(removed),set(dirty),radii,policy.events[-1][2]))
        return original(policy,routes,removed,dirty,d,w,radii,penalty)
    def branch(routes,d,w,neighbors,adj,**kw):
        result=search(routes,d,w,neighbors,adj,**kw)
        if not pending:return result
        step,base,u,dirty,radii,best=pending.pop()
        def record(paths,after):
            tail=after[0]
            load=cv._overload(tail,w)
            ok=all(sum(w[j] for j in z)<=1+cv.kernels.EPS for z in tail)
            feasible=tail if ok else cv._repair(tail,d,w,dem,cap,None,None)
            val=None if feasible is None else cv._cost(feasible,d)*scale
            if feasible is not None:
                assert sorted(j for r in feasible for j in r)==list(range(1,len(w)))
                assert all(sum(dem[j] for j in r)<=cap for r in feasible)
            return dict(pre=cv._cost(paths,d)*scale,post=cv._cost(tail,d)*scale,over=load,
                        valid=bool(ok),repair=val,inc=min(best,val) if val is not None else best,
                        moves=int(after[1]),fleet=len(paths))
        observed=dict(recent=record(routes,result))
        def apply(x,b):
            return record(x,search(x,d,w,neighbors,adj,**dict(kw,dirty=b)))
        x=[z[:] for z in base]
        b=set(dirty)
        fast_recreate(x,u,b,d,w,radii,kw['penalty'],False,0.,0.)
        observed['classic']=apply(x,b)
        pairs={}
        for name,ratio,randomized in [('single',0,False),('half',.5,False),('randhalf',.5,True),
                                     ('full',1.,False),('randfull',1.,True)]:
            rng=Random(seed+1000*i+step) if randomized else None
            groups,n,saved,_=matched(u,d,w,ratio,rng)
            pairs[name]={tuple(sorted(g)) for g in groups if len(g)==2}
            x=base+groups
            obs=apply(x,dirty.union(range(len(base),len(x))))
            assert abs(observed.get('single',obs)['pre']-obs['pre']-saved*scale)<1e-7
            obs['pairs']=n
            if randomized:obs['changed']=len(pairs[name]-pairs[name[4:]])
            observed[name]=obs
        forks.append(dict(i=i,t=step,n=len(dem)-1,q=len(u),best=best,obs=observed))
        return result
    with patch.object(rt._Policy,'_compiled',save),patch.object(cv.kernels,'local_search',branch):
        r=rt.solve('cvrp',dict(make('recent'),compiled=True),case,seed,None,rounds)
    assert not pending and len(forks)==r['used'][1]
    return forks

def describe(rows):
    print('states',len(rows),'cases',len(set(t['i'] for t in rows)))
    for a in rows[0]['obs']:
        z=[t['obs'][a] for t in rows]
        print(a,*[round(sum(o[k] for o in z),3) for k in ('pre','post','valid','inc','moves')],
              sum(o['repair'] is None for o in z),round(sum(t['best']-o['inc'] for t,o in zip(rows,z)),3),
              sum(t['best']-o['inc']>1e-7 for t,o in zip(rows,z)),sum(o.get('changed',0) for o in z),
              sum(o.get('pairs',0) for o in z))
def run(dest):
    dest.mkdir()
    write(dest/'setup.json',dict(generator=9350718,n=24,seed=72318,rounds=36,protocol='adaptive trajectory, paired one-step branches, incumbent after repair'))
    rows=[]
    with (dest/'forks.jsonl').open('x') as f:
        for i,c in enumerate(sample(9350718,24)):
            for t in collect(c,i,72318,36):
                f.write(json.dumps(t,allow_nan=False)+'\n')
                rows.append(t)
    describe(rows)
if __name__=='__main__':run(Path(sys.argv[1]))