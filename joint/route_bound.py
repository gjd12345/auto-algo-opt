"""Route-projected upper bounds for profitable cycles. Metric, symmetric, integer capacity."""
from numba import njit
import numpy as np
from .chains import setup,join

@njit(cache=True,nogil=True)
def envelope(x,n,d,q,desc,offset,load):
    m=len(n)
    size=len(desc)
    savings=np.zeros(size)
    # Cost and removal savings omit the internal edges of the string.
    for i in range(size):
        r,h,t,_=desc[i]
        if t:
            a,b=x[r,h-1],x[r,h+t]
            savings[i]=d[a,x[r,h]]+d[x[r,h+t-1],b]-d[a,b]
    route=np.full((m,m),-np.inf)
    value=np.full((size,m),-np.inf)
    maxw=np.zeros(m,np.int64)
    for r in range(m):
        for j in range(offset[r],offset[r+1]):
            maxw[r]=max(maxw[r],desc[j,3])
    for i in range(size):
        r,h,t,w=desc[i]
        u=x[r,h]
        v=x[r,h+t-1] if t else 0
        for s in range(m):
            if s==r:continue
            excess=load[s]+w-q
            if excess>maxw[s]:continue
            low=0.
            if t:
                low=np.inf
                # Relaxation: allow even gaps that disappear in the eventual deletion.
                for g in range(n[s]+1):
                    a,b=x[s,g],x[s,g+1]
                    price,_=join(d,a,b,u,v,t)
                    low=min(low,price-d[a,b])
                # A newly created gap exists only under its own feasible deletion.
                for j in range(offset[s]+1,offset[s+1]):
                    if desc[j,3]<excess:continue
                    pos,z=desc[j,1],desc[j,2]
                    a,b=x[s,pos-1],x[s,pos+z]
                    price,_=join(d,a,b,u,v,t)
                    low=min(low,price-d[a,b])
            value[i,s]=savings[i]-low
            route[r,s]=max(route[r,s],value[i,s])
    return value,route

@njit(cache=True,nogil=True)
def project(value,route,desc):
    m=len(route)
    # Return path of length one or two; diagonal -inf rules out duplicate routes.
    ret=route.copy()
    for i in range(m):
        for j in range(m):
            if i==j:continue
            for k in range(m):
                ret[i,j]=max(ret[i,j],route[i,k]+route[k,j])
    bound=np.full(len(desc),-np.inf)
    for i in range(len(desc)):
        r=desc[i,0]
        for s in range(m):
            bound[i]=max(bound[i],value[i,s]+ret[s,r])
    return bound,ret

def pack(paths,d,w,q):
    n=np.array([len(p)-2 for p in paths],np.int64)
    x=np.zeros((len(n),max(n)+2),np.int64)
    for i,p in enumerate(paths):x[i,:len(p)]=p
    weights=np.asarray(w,np.int64)
    desc,offset,load=setup(x,n,weights,2)
    return x,n,weights,desc,offset,load

def bounds(bundle,d,q):
    x,n,weights,desc,offset,load=bundle
    val,route=envelope(x,n,d,int(q),desc,offset,load)
    b,ret=project(val,route,desc)
    return b,val+ret[:,desc[:,0]].T