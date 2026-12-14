"""Projection and deadline-aware capacity-preserving exchanges. Exploratory regression only."""
from .rescue import *
from .fleet_summary import audit
from numba import njit
import numpy as np

@njit(cache=True)
def sweep(x,d,w,q,length,load):
    gain=0.
    for i in range(len(x)):
        for a in range(1,length[i]+1):
            for b in range(a+1,length[i]+1):
                u,v,p,r=x[i,a-1],x[i,a],x[i,b],x[i,b+1]
                g=d[u,v]+d[p,r]-d[u,p]-d[v,r]
                if g>0:
                    x[i,a:b+1]=x[i,a:b+1][::-1].copy()
                    gain+=g
            for j in range(i+1,len(x)):
                for b in range(1,length[j]+1):
                    u,v=x[i,a],x[j,b]
                    t=w[u]-w[v]
                    if load[i]-t>q or load[j]+t>q:continue
                    l,r,s,h=x[i,a-1],x[i,a+1],x[j,b-1],x[j,b+1]
                    g=d[l,u]+d[u,r]+d[s,v]+d[v,h]-d[l,v]-d[v,r]-d[s,u]-d[u,h]
                    if g>0:
                        x[i,a],x[j,b]=v,u
                        load[i]-=t
                        load[j]+=t
                        gain+=g
    return gain

def bounded(c,sec=.5):
    t=perf_counter()
    d,w,q=prepare_instance_arrays(c,'euc_2d_nint')
    k=c['k_vehicles']
    p=project(d,w,q,k,seed=121296,deadline=t+.1)
    if p is None:return dict(case=c['instance_id'],strict=False,elapsed=perf_counter()-t)
    initial=check(p,d,w,q,k)
    size=np.array(list(map(len,p)))
    x=np.zeros((k,2+size.max()),dtype=np.int64)
    for i,r in enumerate(p):x[i,1:len(r)+1]=r
    load=w[x].sum(1)
    init=perf_counter()-t
    gain=0.
    n=0
    while n<80 and perf_counter()-t<sec*.88:
        g=sweep(x,d,w,q,size,load)
        n+=1
        if g<=0:break
        gain+=g
    paths=[r[1:j+1].tolist() for r,j in zip(x,size)]
    length=check(paths,d,w,q,k)
    elapsed=perf_counter()-t
    assert initial-gain==length==audit(c,paths)
    return dict(case=c['instance_id'],strict=elapsed<=sec,initial=initial,length=length,
                init=init,elapsed=elapsed,n=n,routes=paths)

if __name__=='__main__':
    root=Path(sys.argv[1])
    from .fleet_study import synthetic
    bounded(synthetic(1))
    cases=load_suite('cvrp','cvrp_ext_cvrplib_x_100')['instances']
    with (root/'bounded.jsonl').open('x') as f:
        for c in cases:
            f.write(json.dumps(bounded(c))+'\n')
            f.flush()
