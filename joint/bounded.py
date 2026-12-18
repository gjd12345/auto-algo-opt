"""Route-projected, interruptible two- and three-route search with a bound on unexplored gain."""
import numpy as np
from time import perf_counter
from .route_bound import pack,bounds
from .residual import tails
from .chains import fill,materialize
from .progressive import extend,priorities

def improve(paths,d,w,q,mode='upper',deadline=float('inf'),chunk=32,trace=None):
    if len(paths)<2:return paths,0.,'none'
    if not np.all(w==np.rint(w)) or q!=int(q):raise ValueError('integer demands required')
    start=perf_counter()
    bundle=pack(paths,d,w,q)
    x,n,weights,desc,offset,load=bundle
    tail=tails(x,n,d,weights,int(q),-1)
    b,e=bounds(bundle,d,q)
    threshold=-tail[-1]-1.e-10
    active=b>=threshold
    mask=e>=threshold
    ids=np.flatnonzero(active)
    if mode=='upper':score=b
    elif mode=='boundary':score=priorities(x,d,desc)[:,2]
    else:raise ValueError(mode)
    ids=ids[np.argsort(-score[ids],kind='stable')]
    remaining=np.maximum.accumulate(b[ids[::-1]])[::-1]
    m=len(desc)
    cost=np.full((m,m),np.inf)
    ins=np.zeros((m,m),np.int32)
    minout=np.full(m,np.inf)
    best=((-1,-1,-1.e-9),(-1,-1,-1,-1.e-9))
    done=0
    last=0.
    incumbent=-tail[-1]
    while done<len(ids) and remaining[done]>=incumbent-1.e-10:
        end=min(done+chunk,len(ids))
        t=perf_counter()
        if t+max(.00015,last*1.25)>=deadline:break
        fill(x,n,d,weights,int(q),2,desc,offset,load,cost,ins,ids[done:end],mask,active)
        best=extend(cost,ids,done,end,minout,best,True)
        incumbent=-min(best[0][-1],best[1][-1],tail[-1])
        done=end
        last=perf_counter()-t
        if trace is not None:
            trace.append((done,incumbent if incumbent>1.e-9 else 0.,
                          max(0.,remaining[done]) if done<len(ids) else 0.,perf_counter()-start))
    return materialize(paths,desc,ins,best[1],best[0],tail)