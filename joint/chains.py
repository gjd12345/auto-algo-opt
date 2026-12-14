"""Shortest two- or three-route cycle with free reinsertion of a bounded string."""
from numba import njit
import numpy as np
from .cycle import find
from .residual import two,tails

@njit(cache=True,inline='always')
def join(d,a,b,u,v,span):
    if span==0:return d[a,b],False
    one=d[a,u]+d[v,b]
    other=d[a,v]+d[u,b]
    return min(one,other),other<one

@njit(cache=True,nogil=True)
def setup(x,n,w,k):
    m=len(n)
    offset=np.zeros(m+1,np.int64)
    for r in range(m):
        count=1
        for span in range(1,min(k,n[r])+1):count+=n[r]-span+1
        offset[r+1]=offset[r]+count
    size=offset[m]
    desc=np.zeros((size,4),np.int64)
    load=np.zeros(m,np.int64)
    for r in range(m):
        p=offset[r]
        desc[p,0]=r
        p+=1
        for h in range(1,n[r]+1):
            load[r]+=w[x[r,h]]
            z=0
            for span in range(1,min(k,n[r]+1-h)+1):
                z+=w[x[r,h+span-1]]
                desc[p,0]=r
                desc[p,1]=h
                desc[p,2]=span
                desc[p,3]=z
                p+=1
    return desc,offset,load

@njit(cache=True,nogil=True)
def graph(x,n,d,w,q,k):
    desc,offset,load=setup(x,n,w,k)
    size=len(desc)
    cost=np.full((size,size),np.inf)
    insert=np.zeros((size,size),np.int32)
    fill(x,n,d,w,q,k,desc,offset,load,cost,insert,np.arange(size))
    return cost,insert,desc

@njit(cache=True,nogil=True)
def fill(x,n,d,w,q,k,desc,offset,load,cost,insert,indices,eligible=None,active=None):
    m=len(n)
    top=np.empty(k+2)
    loc=np.empty(k+2,np.int64)
    for i in indices:
        source,h0,s,weight=desc[i]
        u=x[source,h0]
        v=x[source,h0+s-1] if s else 0
        for r in range(m):
            if r==source or (eligible is not None and not eligible[i,r]):continue
            top[:]=np.inf
            loc[:]=0
            if s:
                for g in range(n[r]+1):
                    a,b=x[r,g],x[r,g+1]
                    value,flip=join(d,a,b,u,v,s)
                    value-=d[a,b]
                    for j in range(k+2):
                        if value<top[j]:
                            for f in range(k+1,j,-1):
                                top[f]=top[f-1]
                                loc[f]=loc[f-1]
                            top[j]=value
                            loc[j]=-(g+1) if flip else g+1
                            break
            for j in range(offset[r],offset[r+1]):
                if active is not None and not active[j]:continue
                h,t,out=desc[j,1],desc[j,2],desc[j,3]
                if load[r]+weight-out>q:continue
                if t==0:
                    cost[i,j]=top[0] if s else 0.
                    insert[i,j]=loc[0] if s else 1
                    continue
                a,b=x[r,h-1],x[r,h+t]
                cut=d[a,x[r,h]]+d[x[r,h+t-1],b]
                replace,flip=join(d,a,b,u,v,s)
                best=replace-cut
                where=-h if flip else h
                if s:
                    for f in range(t+2):
                        pos=loc[f]
                        if pos==0:break
                        g=abs(pos)-1
                        if h-1<=g<=h+t-1:continue
                        val=d[a,b]-cut+top[f]
                        if val<best:
                            best=val
                            where=(abs(pos)-(t if g>=h+t else 0))*(-1 if pos<0 else 1)
                        break
                cost[i,j]=best
                insert[i,j]=where

def improve(paths,d,w,q,k=2,three=True):
    if len(paths)<2:return paths,0.,'none'
    if not np.all(w==np.rint(w)) or q!=int(q):raise ValueError('integer demands required')
    n=np.array([len(r)-2 for r in paths],np.int64)
    x=np.zeros((len(n),max(n)+2),np.int64)
    for i,p in enumerate(paths):x[i,:len(p)]=p
    weights=np.asarray(w,np.int64)
    mat,ins,desc=graph(x,n,d,weights,int(q),k)
    i,j,l,c3=find(mat) if three else (-1,-1,-1,-1.e-9)
    a,b,c2=two(mat)
    ra,rb,h,t,rev,ct=tails(x,n,d,weights,int(q),-1)
    return materialize(paths,desc,ins,(i,j,l,c3),(a,b,c2),(ra,rb,h,t,rev,ct))

def materialize(paths,desc,ins,tri,pair,tail):
    i,j,l,c3=tri
    a,b,c2=pair
    ra,rb,h,t,rev,ct=tail
    z=list(paths)
    if ra>=0 and ct<min(c2,c3):
        p,r=paths[ra][1:-1],paths[rb][1:-1]
        left,right=(p[:h]+r[:t][::-1],p[h:][::-1]+r[t:]) if rev else (p[:h]+r[t:],r[:t]+p[h:])
        z[ra],z[rb]=[0]+left+[0],[0]+right+[0]
        return [p for p in z if len(p)>2],-ct,'tail'
    if a>=0 and c2<c3:
        edits=[(a,b),(b,a)]
        gain=-c2
    elif i>=0:
        edits=[(i,j),(j,l),(l,i)]
        gain=-c3
    else:return paths,0.,'none'
    for src,dst in edits:
        r,h,t,_=desc[dst]
        origin,start,length,_=desc[src]
        patch=paths[origin][start:start+length]
        where=int(ins[src,dst])
        if where<0:patch=patch[::-1]
        p=paths[r][:h]+paths[r][h+t:]
        z[r]=p[:abs(where)]+patch+p[abs(where):]
    kind=''.join(str(desc[src,2]) for src,_ in edits)
    return [p for p in z if len(p)>2],gain,kind