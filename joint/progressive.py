"""Monotone prefix of a priced graph. One new route vertex closes each new cycle once."""
import numpy as np
from time import perf_counter
from numba import njit
from .chains import setup,fill,materialize
from .residual import tails

@njit(cache=True,nogil=True)
def extend(mat,order,lo,hi,minout,record,three):
    b2,b3=record
    i2,j2,c2=b2
    i3,j3,k3,c3=b3
    for t in range(lo,hi):
        i=order[t]
        inc=np.inf
        out=np.inf
        for h in range(t):
            j=order[h]
            inc=min(inc,mat[j,i])
            out=min(out,mat[i,j])
            val=mat[i,j]+mat[j,i]
            if val<c2:i2,j2,c2=i,j,val
        if three:
            for h in range(t):
                j=order[h]
                first=mat[i,j]
                if first+minout[j]+inc>min(c2,c3)+1.e-10:continue
                for l in range(t):
                    k=order[l]
                    delta=first+mat[j,k]+mat[k,i]
                    if delta<c3:i3,j3,k3,c3=i,j,k,delta
        for h in range(t):
            j=order[h]
            minout[j]=min(minout[j],mat[j,i])
        minout[i]=out
    return (i2,j2,c2),(i3,j3,k3,c3)

@njit(cache=True,nogil=True)
def priorities(x,d,desc):
    z=np.zeros((len(desc),3))
    for i in range(len(desc)):
        r,h,t,w=desc[i]
        if not t:continue
        a=x[r,h-1]
        b=x[r,h+t]
        u=x[r,h]
        v=x[r,h+t-1]
        external=d[a,u]+d[v,b]-d[a,b]
        z[i,0]=external
        z[i,1]=external+d[u,v]
        z[i,2]=min(d[a,u],d[v,b])
    return z

def improve(paths,d,w,q,mode='detour',deadline=float('inf'),three=True,trace=None,chunk=32):
    start=perf_counter()
    if len(paths)<2:return paths,0.,'none'
    if not np.all(w==np.rint(w)) or q!=int(q):raise ValueError('integer demands required')
    n=np.array([len(r)-2 for r in paths],np.int64)
    x=np.zeros((len(n),max(n)+2),np.int64)
    for i,p in enumerate(paths):x[i,:len(p)]=p
    weights=np.asarray(w,np.int64)
    tail=tails(x,n,d,weights,int(q),-1)
    desc,offset,load=setup(x,n,weights,2)
    if mode=='short':
        order=np.argsort(desc[:,2],kind='stable')
    elif mode=='natural':order=np.arange(len(desc))
    else:
        h={'external':0,'detour':1,'boundary':2}[mode]
        order=np.argsort(-priorities(x,d,desc)[:,h],kind='stable')
    size=len(desc)
    mat=np.full((size,size),np.inf)
    ins=np.zeros((size,size),np.int32)
    minout=np.full(size,np.inf)
    record=((-1,-1,-1.e-9),(-1,-1,-1,-1.e-9))
    if trace is not None:
        trace.append((0,size,-tail[-1] if tail[-1]< -1.e-9 else 0.,perf_counter()-start))
    elapsed=0.
    for lo in range(0,size,chunk):
        hi=min(size,lo+chunk)
        if perf_counter()+max(.00015,elapsed*1.3)>=deadline:break
        t=perf_counter()
        fill(x,n,d,weights,int(q),2,desc,offset,load,mat,ins,order[lo:hi])
        record=extend(mat,order,lo,hi,minout,record,three)
        elapsed=perf_counter()-t
        if trace is not None:
            best=min(tail[-1],record[0][-1],record[1][-1])
            trace.append((hi,size,-best if best< -1.e-9 else 0.,perf_counter()-start))
    return materialize(paths,desc,ins,record[1],record[0],tail)