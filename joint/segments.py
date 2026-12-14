"""Capacity-exact terminal exchange. Reorient each incoming string independently."""
from math import fsum
import numpy as np
from numba import njit

@njit(cache=True,inline='always')
def connect(d,u,v,s,t,empty):
    if empty:return d[u,v],False
    a=d[u,s]+d[t,v]
    b=d[u,t]+d[s,v]
    return min(a,b),bool(b<a)

@njit(cache=True,nogil=True)
def edges(x,size,d,w,q,k):
    m=len(size)
    load=np.zeros(x.shape,dtype=np.int64)
    for r in range(m):
        for i in range(1,size[r]+1):
            load[r,i]=load[r,i-1]+w[x[r,i]]
    weight=np.zeros((m,m))
    moves=np.zeros((m,m,6),dtype=np.int64)
    for a in range(m):
        na=size[a]
        for b in range(a+1,m):
            nb=size[b]
            best=0.
            lo,hi=load[a,na]-q,q-load[b,nb]
            # weight of A sent minus B sent must lie in [lo,hi]
            for i in range(na+1):
                for h in range(min(k,na-i)+1):
                    left=x[a,i]
                    right=x[a,i+h+1]
                    head=x[a,i+1]
                    tail=x[a,i+h]
                    rm=d[left,head]+d[tail,right] if h else d[left,right]
                    sent=load[a,i+h]-load[a,i]
                    for j in range(nb+1):
                        for l in range(min(k,nb-j)+1):
                            if h+l==0:continue
                            delta=sent-(load[b,j+l]-load[b,j])
                            if delta<lo:break
                            if delta>hi:continue
                            u,v=x[b,j],x[b,j+l+1]
                            s,t=x[b,j+1],x[b,j+l]
                            old=rm+(d[u,s]+d[t,v] if l else d[u,v])
                            r1,flip1=connect(d,left,right,s,t,l==0)
                            r2,flip2=connect(d,u,v,head,tail,h==0)
                            gain=old-r1-r2
                            if gain>best+1.e-9:
                                best=gain
                                moves[a,b,0]=i
                                moves[a,b,1]=h
                                moves[a,b,2]=j
                                moves[a,b,3]=l
                                moves[a,b,4]=flip1
                                moves[a,b,5]=flip2
            weight[a,b]=best
    return weight,moves

def candidates(paths,d,w,q,k):
    if not np.all(w==np.rint(w)) or q!=int(q):raise ValueError('integer demands required')
    sizes=np.array([len(p)-2 for p in paths],dtype=np.int64)
    x=np.zeros((len(paths),max(sizes)+2),dtype=np.int64)
    for i,p in enumerate(paths):x[i,:len(p)]=p
    gains,ops=edges(x,sizes,d,np.asarray(w,dtype=np.int64),int(q),int(k))
    return [(float(gains[a,b]),int(a),int(b),ops[a,b].tolist()) for a,b in zip(*np.nonzero(gains))]

def apply(paths,choices):
    z=list(paths)
    for val,a,b,(i,h,j,l,f,g) in choices:
        p,r=paths[a],paths[b]
        i+=1
        j+=1
        incoming=r[j:j+l]
        outgoing=p[i:i+h]
        z[a]=p[:i]+(incoming[::-1] if f else incoming)+p[i+h:]
        z[b]=r[:j]+(outgoing[::-1] if g else outgoing)+r[j+l:]
    return [r for r in z if len(r)>2]

def improve(paths,d,w,q,k):
    possible=candidates(paths,d,w,q,k)
    selected=[]
    occupied=set()
    for item in sorted(possible,key=lambda t:-t[0]):
        val,a,b,op=item
        if a not in occupied and b not in occupied:
            selected.append(item)
            occupied.update((a,b))
    return apply(paths,selected),fsum(x[0] for x in selected),selected,len(possible)