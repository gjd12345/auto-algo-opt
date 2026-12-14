"""Savings matching on customers just removed from a free-fleet solution."""
from math import fsum
import random

def matched(removed,d,w,ratio,rng):
    ids=list(map(int,removed))
    target=int((len(ids)//2)*ratio+.5)
    edges=[]
    for a,i in enumerate(ids):
        for j in ids[a+1:]:
            if w[i]+w[j]<=1.:
                s=float(d[0,i]+d[0,j]-d[i,j])
                if s>0:edges.append((s,i,j))
    edges.sort(key=lambda e:-e[0])
    used=set()
    chosen=[]
    for s,i,j in edges:
        if len(chosen)>=target:break
        if i not in used and j not in used:
            used.update((i,j))
            chosen.append([i,j])
    plan=chosen+[[i] for i in ids if i not in used]
    # Exchange endpoint labels, preserving every group size and pair feasibility.
    # Conditioned randomization, not a uniform draw on matchings.
    if rng is not None and chosen and len(plan)>1:
        for _ in range(2*len(ids)):
            a,b=rng.sample(range(len(plan)),2)
            x,y=plan[a],plan[b]
            u,v=rng.randrange(len(x)),rng.randrange(len(y))
            if len(x)==2 and w[x[1-u]]+w[y[v]]>1.:continue
            if len(y)==2 and w[y[1-v]]+w[x[u]]>1.:continue
            x[u],y[v]=y[v],x[u]
    saved=fsum(float(d[0,i]+d[0,j]-d[i,j]) for i,j in chosen)
    return plan,len(chosen),saved,len(edges)

def variants(base,seed):
    for degree in (0,12):
        for op in ('savings','exchange'):
            for ratio in (.5,1.):
                yield dict(base,compiled=True,degree=degree,matching=op,match_ratio=ratio,
                           exchange_seed=int(seed),policy=f'{op}_{degree}_{int(100*ratio)}')