"""Residual improving moves beyond intra-route reconnection and short string exchange."""
from numba import njit
import numpy as np
from .cycle import price,find

@njit(cache=True,nogil=True)
def two(arc):
    best=-1.e-9
    ia=ib=-1
    for i in range(len(arc)):
        for j in range(i+1,len(arc)):
            v=arc[i,j]+arc[j,i]
            if v<best:
                ia,ib,best=i,j,v
    return ia,ib,best

@njit(cache=True,nogil=True)
def tails(x,n,d,w,cap,covered):
    load=np.zeros(x.shape,np.int64)
    for a in range(len(n)):
        for i in range(n[a]):load[a,i+1]=load[a,i]+w[x[a,i+1]]
    best=-1.e-9
    ba=bb=bi=bj=rev=-1
    for a in range(len(n)):
        for b in range(a+1,len(n)):
            for i in range(n[a]+1):
                u,v=x[a,i],x[a,i+1]
                la=load[a,i]
                ra=load[a,n[a]]-la
                for j in range(n[b]+1):
                    r,s=x[b,j],x[b,j+1]
                    old=d[u,v]+d[r,s]
                    lb=load[b,j]
                    rb=load[b,n[b]]-lb
                    if min(max(i,j),max(n[a]-i,n[b]-j))>covered and max(la+rb,ra+lb)<=cap:
                        val=d[u,s]+d[r,v]-old
                        if val<best:ba,bb,bi,bj,rev,best=a,b,i,j,0,val
                    if min(max(i,n[b]-j),max(n[a]-i,j))>covered and max(la+lb,ra+rb)<=cap:
                        val=d[u,r]+d[v,s]-old
                        if val<best:ba,bb,bi,bj,rev,best=a,b,i,j,1,val
    return ba,bb,bi,bj,rev,best

def improve(paths,d,w,q,covered=-1):
    if len(paths)<2:return paths,0.,'none'
    if not np.all(w==np.rint(w)) or q!=int(q):raise ValueError('integer demands required')
    n=np.array([len(p)-2 for p in paths],dtype=np.int64)
    x=np.zeros((len(paths),max(n)+2),dtype=np.int64)
    for i,p in enumerate(paths):x[i,:len(p)]=p
    weights=np.asarray(w,dtype=np.int64)
    arc,ins,owner,pos,customer=price(x,n,d,weights,int(q))
    i,j,k,d3=find(arc)
    u,v,d2=two(arc)
    a,b,h,l,rev,dt=tails(x,n,d,weights,int(q),covered)
    z=list(paths)
    if a>=0 and dt<min(d2,d3):
        p,r=paths[a][1:-1],paths[b][1:-1]
        if rev:
            s,t=p[:h]+r[:l][::-1],p[h:][::-1]+r[l:]
        else:
            s,t=p[:h]+r[l:],r[:l]+p[h:]
        z[a],z[b]=[0]+s+[0],[0]+t+[0]
        return [p for p in z if len(p)>2],-dt,'tail'
    if u>=0 and d2<d3:
        edits=[(u,v),(v,u)]
        gain=-d2
        label='swap'
    elif i>=0:
        edits=[(i,j),(j,k),(k,i)]
        gain=-d3
        label='cycle'
    else:return paths,0.,'none'
    for a,b in edits:
        r=int(owner[b])
        p=list(paths[r])
        if pos[b]:p.pop(int(pos[b]))
        if customer[a]:p.insert(1+int(ins[a,b]),int(customer[a]))
        z[r]=p
    return [p for p in z if len(p)>2],gain,label