"""A terminal policy learned from realized gains and time requirements on stored solutions."""
import json
from time import perf_counter
from math import fsum
from .closure import close

def fit(folder,margin=.001):
    rows=json.loads((folder/'closure.json').read_bytes())
    for r in json.loads((folder/'endfit.json').read_bytes()):
        rows.append(dict(r,steps=str(r['k'])))
    table=[]
    for steps in sorted(set(r['steps'] for r in rows)):
        obs=[r for r in rows if r['steps']==steps]
        cost=max(r['time'] for r in obs)+margin
        value=sum(r['gain'] for r in obs)
        table.append(dict(steps=steps,required=cost,value=value))
    # Retain only improvements of the best observed score as available time increases.
    best=0.
    opts=[]
    for t in sorted(table,key=lambda x:(x['required'],-x['value'])):
        if t['value']>best:
            opts.append(t)
            best=t['value']
    return opts

def apply(policy,paths,old,d,w,q,deadline):
    start=perf_counter()
    n=len(w)-1
    chosen=''
    if n<=policy['largest'] and q==int(q) and all(x==int(x) for x in w):
        if 'plans' in policy or 'elastic' in policy:
            from .program import execute,measure_length
            if 'elastic' in policy:
                from .elastic import execute
            result,code,changes=execute(paths,(d,w,q),policy,deadline)
            cost=measure_length(result,d)
            if cost<old-1.e-7:paths=result
            else:cost=old
            return paths,cost,dict(steps=code,seconds=perf_counter()-start,before=old,
                                   gain=old-cost,by_op=changes)
        remaining=deadline-perf_counter()
        for entry in policy['frontier']:
            if entry['required']<=remaining:
                chosen=entry['steps']
    if chosen:
        result=close(paths,d,w,q,chosen)
        cost=fsum(float(d[i,j]) for p in result for i,j in zip(p,p[1:]))
        if cost<old-1.e-7:
            paths=result
        else:cost=old
    else:cost=old
    return paths,cost,dict(steps=chosen,seconds=perf_counter()-start,before=old,gain=old-cost)