"""Exact oriented three-route exchange of one customer or vacancy per route."""
from numba import njit
import numpy as np

@njit(cache=True,nogil=True)
def price(x,size,d,w,q):
    # Each vertex is (route,removed customer), with depot 0 marking no removal.
    m=len(size)
    n=len(w)-1+m
    owner=np.empty(n,np.int64)
    pos=np.empty(n,np.int64)
    customer=np.empty(n,np.int64)
    load=np.zeros(m,np.int64)
    t=0
    for r in range(m):
        for j in range(size[r]+1):
            owner[t]=r
            pos[t]=j
            customer[t]=x[r,j]
            load[r]+=w[x[r,j]]
            t+=1
    arc=np.full((n,n),np.inf)
    ins=np.zeros((n,n),np.int64)
    # Three cheapest original gaps suffice: at most two are invalidated by a removal.
    top=np.empty(3)
    gap=np.empty(3,np.int64)
    for i in range(n):
        u=customer[i]
        base=0
        for r in range(m):
            nr=size[r]
            if r==owner[i]:
                base+=nr+1
                continue
            top[:]=np.inf
            gap[:]=-1
            if u:
                for g in range(nr+1):
                    a,b=x[r,g],x[r,g+1]
                    v=d[a,u]+d[u,b]-d[a,b]
                    for h in range(3):
                        if v<top[h]:
                            for p in range(2,h,-1):
                                top[p]=top[p-1]
                                gap[p]=gap[p-1]
                            top[h]=v
                            gap[h]=g
                            break
            for h in range(nr+1):
                j=base+h
                y=customer[j]
                if load[r]+w[u]-w[y]>q:continue
                if h==0:
                    if u:
                        arc[i,j]=top[0]
                        ins[i,j]=gap[0]
                    else:arc[i,j]=0.
                    continue
                a,b=x[r,h-1],x[r,h+1]
                old=d[a,y]+d[y,b]
                if not u:
                    arc[i,j]=d[a,b]-old
                    continue
                best=d[a,u]+d[u,b]-old
                where=h-1
                for l in range(3):
                    g=gap[l]
                    if g<0 or g==h or g==h-1:continue
                    v=d[a,b]-old+top[l]
                    if v<best:
                        best=v
                        where=g-int(g>h)
                    break
                arc[i,j]=best
                ins[i,j]=where
            base+=nr+1
    return arc,ins,owner,pos,customer

@njit(cache=True,nogil=True)
def find(arc):
    n=len(arc)
    # Canonical minimum vertex i. Infinite same-route arcs enforce distinct routes.
    best=-1.e-9
    u=v=w=-1
    # Minimum outgoing cost to a vertex strictly above i, updated in reverse.
    suffix=np.full(n,np.inf)
    for i in range(n-2,-1,-1):
        incoming=np.inf
        for j in range(i+1,n):
            incoming=min(incoming,arc[j,i])
        for j in range(n):
            suffix[j]=min(suffix[j],arc[j,i+1])
        for j in range(i+1,n):
            first=arc[i,j]
            if first+suffix[j]+incoming>best+1.e-10:continue
            for k in range(i+1,n):
                delta=first+arc[j,k]+arc[k,i]
                if delta<best:
                    best=delta
                    u,v,w=i,j,k
    return u,v,w,best

def improve(paths,d,w,q):
    if len(paths)<3:return paths,0.,[]
    if not np.all(w==np.rint(w)) or q!=int(q):raise ValueError('integer demands required')
    size=np.array([len(r)-2 for r in paths],dtype=np.int64)
    x=np.zeros((len(paths),max(size)+2),dtype=np.int64)
    for i,p in enumerate(paths):x[i,:len(p)]=p
    arc,ins,owner,pos,customer=price(x,size,d,np.asarray(w,dtype=np.int64),int(q))
    i,j,k,delta=find(arc)
    if i<0:return paths,0.,[]
    z=list(paths)
    edits=[]
    for a,b in [(i,j),(j,k),(k,i)]:
        r=int(owner[b])
        p=list(paths[r])
        if pos[b]:p.pop(int(pos[b]))
        if customer[a]:p.insert(1+int(ins[a,b]),int(customer[a]))
        edits.append((r,int(customer[b]),int(customer[a]),float(arc[a,b])))
        z[r]=p
    return [p for p in z if len(p)>2],-delta,edits