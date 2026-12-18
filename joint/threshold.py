"""Sharp Euclidean insertion envelope and realizable witnesses in the real reinsert code."""
from math import sin, asin, cos
from pathlib import Path
import numpy as np
from .routing import cv,_insert
from .search import write

def limit(alpha):
    if not 0 <= alpha <= 2:raise ValueError
    return 2-2*sin(2*asin(alpha/4))

def witness(alpha):
    t=asin(alpha/4)
    R=cos(2*t)/cos(t)
    a=R*np.array([sin(t),cos(t)])
    points=np.array([[0,0],a,[-a[0],a[1]],[0,1.]])
    dist=np.linalg.norm(points[:,None]-points[None,:],axis=-1)
    delta=float(dist[1,3]+dist[3,2]-dist[1,2])
    threshold=2-alpha*R-delta
    assert abs(threshold-limit(alpha))<1e-12
    w=np.array([0.,.00001,.00001,.1])
    realized=threshold-.3*sum(w[1:3])
    def old(beta):
        routes=[[1,2]]
        hook=lambda *x:_insert(alpha,beta,*x)
        ok=cv._recreate(routes,[3],set(),dist,w,dist[0],None,2.,hook,None)
        assert ok
        return routes==[[1,3,2]]
    assert old(realized-1e-5) and not old(realized+1e-5)
    return dict(alpha=alpha,R=R,delta=delta,sharp=threshold,at_load=realized,
                old_at_point4=old(.4))
if __name__=='__main__':
    import sys
    data=[witness(a) for a in [.6,1.0995591169535646,1.7,2.]]
    write(Path(sys.argv[1]),data)
    print(data)
