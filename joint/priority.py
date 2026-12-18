"""Order-only repair with incrementally maintained destination regret."""
import numpy as np
from numba import njit
from agent_skill_loop.interface_design import _sisr_v2_kernels as k

@njit(cache=True,inline='always')
def add(a,b,v):
    if v<a-k.EPS:return v,a
    if v<b-k.EPS:return a,v
    return a,b

@njit(cache=True,nogil=True)
def kernel(ids,flat,ends,loads,d,w,penalty,coef,freeze,trace):
    q=len(ids)
    low=np.full(q,np.inf)
    high=np.full(q,np.inf)
    for j,u in enumerate(ids):
        begin=0
        for h,end in enumerate(ends):
            load=loads[h]
            if load+w[u]<=k.MAX_LOAD+k.EPS:
                left=0
                best=np.inf
                for t in range(begin,end+1):
                    right=flat[t] if t<end else 0
                    v=d[left,u]+d[u,right]-d[left,right]
                    if v<best-k.EPS:best=v
                    left=right
                v=best+penalty*(max(0.,load+w[u]-1.)-max(0.,load-1.))
                low[j],high[j]=add(low[j],high[j],v)
            begin=end
    alive=np.ones(q,np.bool_)
    order=np.empty(q,np.int64)
    for t in range(q):
        score=-np.inf
        pick=-1
        for j,u in enumerate(ids):
            if not alive[j]:continue
            new=2*d[0,u]
            first=min(low[j],new)
            second=min(high[j],max(low[j],new))
            gap=second-first if np.isfinite(second) else 0.
            v=coef[0]*gap+coef[1]*d[0,u]+coef[2]*w[u]
            if trace.shape[0]:
                trace[t,j,0]=gap
                trace[t,j,1]=d[0,u]
                trace[t,j,2]=w[u]
            if v>score:
                score=v
                pick=j
        alive[pick]=False
        a=ids[pick]
        order[t]=pick
        if freeze:continue
        for j,u in enumerate(ids):
            if not alive[j] or w[a]+w[u]>k.MAX_LOAD+k.EPS:continue
            v=d[0,u]+d[u,a]-d[0,a]+penalty*max(0.,w[a]+w[u]-1.)
            low[j],high[j]=add(low[j],high[j],v)
    return order

def priority(routes,removed,d,w,penalty,coef=(.7,-.3,-.3),freeze=False,record=False):
    ids=np.asarray(removed,dtype=np.int64)
    ends=np.cumsum([len(r) for r in routes],dtype=np.int64)
    flat=np.fromiter((u for r in routes for u in r),dtype=np.int64)
    loads=np.asarray([w[flat[s:e]].sum() for s,e in zip([0,*ends],ends)],float)
    trace=np.full((len(ids),len(ids),3) if record else (0,0,3),np.nan)
    idx=kernel(ids,flat,ends,loads,d,w,float(penalty),np.asarray(coef,float),freeze,trace)
    if record:return ids[idx].tolist(),idx,trace
    return ids[idx].tolist()

def interval(idx,trace,origin,direction):
    # Maximal open interval around zero retaining all strict decisions.
    # If there are ties return endpoints of the closed weak-preference cone.
    lo,hi=-np.inf,np.inf
    for step,j in enumerate(idx):
        x=trace[step]
        diff=x[j]-x[np.isfinite(x[:,0])]
        a=diff@origin
        b=diff@direction
        if np.any(b>0):lo=max(lo,float(max(-a[b>0]/b[b>0])))
        if np.any(b<0):hi=min(hi,float(min(-a[b<0]/b[b<0])))
    return lo,hi