"""Learn coefficient perturbations by measured breakpoints in adaptive histories."""
from pathlib import Path
import json,sys
from unittest.mock import patch
import numpy as np
from .routing import _Policy,solve
from .sample import sample
from .discover import make
from .priority import priority,interval
from .search import write

ref=np.array([.7,-.3,-.3])
axes=np.eye(3)
def run(path):
    path.mkdir()
    cfg=dict(make('recent'),compiled=True)
    rows=[]
    old=_Policy._compiled
    def watch(policy,routes,removed,dirty,d,w,radii,penalty):
        if not policy.generated:return old(policy,routes,removed,dirty,d,w,radii,penalty)
        ids,idx,x=priority(routes,removed,d,w,penalty,record=True)
        static=priority(routes,removed,d,w,penalty,freeze=True)
        limits=[interval(idx,x,ref,axis) for axis in axes]
        n=len(routes)
        result=old(policy,routes,removed,dirty,d,w,radii,penalty)
        rows.append(dict(i=i,t=policy.started-1,q=len(ids),same=routes[n:]==[[u] for u in ids],
            frozen_equal=static==ids,limits=[[v if np.isfinite(v) else None for v in pair] for pair in limits]))
        return result
    with patch.object(_Policy,'_compiled',watch):
        for i,case in enumerate(sample(9350718,24)):
            solve('cvrp',cfg,case,72318,None,36)
    write(path/'limits.json',rows)
    # For each direction move just beyond a median finite boundary.
    candidates=[cfg,dict(cfg,priority=ref.tolist(),policy='order'),dict(cfg,priority=ref.tolist(),frozen_gap=True,policy='fixed_gap')]
    print(len(rows),sum(x['same'] for x in rows),sum(x['frozen_equal'] for x in rows))
    for k,name in enumerate(('gap','radius','load')):
        for j,sign in enumerate((-1,1)):
            v=[sign*x['limits'][k][j] for x in rows if x['limits'][k][j] is not None]
            if len(v)<len(rows)/2:continue
            step=sorted(v)[len(rows)//2]*1.001
            coef=ref+axes[k]*(sign*step)
            print(name,sign,len(v),step,coef)
            candidates.append(dict(cfg,priority=coef.tolist(),policy=name+('_inc' if sign==1 else '_dec')))
    write(path/'pool.json',candidates)
if __name__=='__main__':run(Path(sys.argv[1]))