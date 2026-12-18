import time
import numpy as np
from numba import njit


def _neighbors(d, offset):
    n = len(d)
    k = min(48, n - offset - 1)
    nn = np.zeros((n, k), np.int32)
    for i in range(offset, n, 128):
        a = d[i:i+128, offset:].copy()
        rows = np.arange(len(a))
        a[rows, rows+i-offset] = np.inf
        p = np.argpartition(a,k,axis=1)[:,:k]
        nn[i:i+len(a)] = offset + np.take_along_axis(p,np.argsort(a[rows[:,None],p],axis=1),axis=1)
    return nn


@njit
def _start(d, nn, tsp):
    n,k = nn.shape
    off = 0 if tsp else 1
    scores = np.full(n*k,np.inf)
    for i in range(off,n):
        for h in range(k):
            j = nn[i,h]
            scores[i*k+h] = d[i,j] if tsp else d[i,j]-d[i,0]-d[j,0]
    return np.argsort(scores)


@njit
def _tour(d,nn):
    n,k = nn.shape
    adj = np.full((n,2),-1,np.int32)
    deg = np.zeros(n,np.int32)
    end = np.arange(n,dtype=np.int32)
    for idx in _start(d,nn,True):
        i = idx//k
        j = nn[i,idx%k]
        if deg[i]<2 and deg[j]<2 and end[i]!=j:
            u,v = end[i],end[j]
            end[u],end[v] = v,u
            adj[i,deg[i]],adj[j,deg[j]] = j,i
            deg[i]+=1
            deg[j]+=1
    p = np.empty(n,np.int32)
    cur = np.argmin(deg)
    last = -1
    for h in range(n):
        p[h] = cur
        node = -1
        for b in range(deg[cur]):
            if adj[cur,b]!=last:
                node = adj[cur,b]
        deg[cur]=3
        if node<0 and h+1<n:
            best = np.inf
            for b in range(n):
                if deg[b]<2 and d[cur,b]<best:
                    node,best = b,d[cur,b]
        last,cur = cur,node
    return p


@njit
def _tdesc(d,nn,p,order,active,k):
    n = len(p)
    pos = np.empty(n,np.int32)
    for i in range(n):
        pos[p[i]]=i
    np.random.shuffle(order)
    moves = 0
    for a in order:
        if not active[a]:
            continue
        active[a]=False
        i = pos[a]
        b = p[(i+1)%n]
        prev = p[i-1]
        best = 0.
        typ = 0
        cut = 0
        length = 0
        for h in range(k):
            c = nn[a,h]
            j = pos[c]
            e = p[(j+1)%n]
            if c!=b and e!=a:
                gain = d[a,b]+d[c,e]-d[a,c]-d[b,e]
                if gain>best:
                    best,cut,typ = gain,j,1
                gain = d[prev,a]+d[p[j-1],c]-d[a,c]-d[prev,p[j-1]]
                if gain>best:
                    best,cut,typ = gain,j,2
            for l in range(1,4):
                if i+l>=n or i-1<=j<i+l or (i==0 and j==n-1):
                    continue
                z = p[i+l-1]
                y = p[i+l]
                gain = d[prev,a]+d[z,y]+d[c,e]-d[prev,y]-d[c,a]-d[z,e]
                if gain>best:
                    best,cut,typ,length = gain,j,3,l
                if l>1:
                    gain = d[prev,a]+d[z,y]+d[c,e]-d[prev,y]-d[c,z]-d[a,e]
                    if gain>best:
                        best,cut,typ,length = gain,j,4,l
            if best>0 and h>=7:
                break
        if not typ:
            continue
        moves += 1
        j = cut
        for t in range(-1,2):
            active[p[(i+t)%n]]=True
            active[p[(j+t)%n]]=True
        if typ<=2:
            lo,hi = min(i,j),max(i,j)
            if typ==1:
                lo+=1
                hi+=1
            p[lo:hi]=p[lo:hi][::-1].copy()
        else:
            l = length
            active[p[i+l]]=True
            temp = p[i:i+l].copy()
            if typ==4:
                temp=temp[::-1].copy()
            if j<i:
                lo,hi = j+1,i+l
                p[lo+l:hi] = p[lo:i].copy()
                p[lo:lo+l]=temp
            else:
                lo,hi = i,j+1
                p[i:hi-l]=p[i+l:hi].copy()
                p[hi-l:hi]=temp
        for t in range(lo,hi):
            pos[p[t]]=t
    return moves


@njit
def _tcost(d,p):
    total = 0.0
    for i in range(len(p)):
        total += d[p[i-1],p[i]]
    return total


@njit
def _kick(p,active,reps):
    n = len(p)
    for r in range(reps):
        a = np.random.randint(n)
        p[:] = np.roll(p,a)
        span = np.random.randint(8,n+1) if r else n
        i = np.random.randint(2,span//3+1)
        j = np.random.randint(i+2,2*span//3+1)
        k = np.random.randint(j+2,span+1)
        p[:k]=np.concatenate((p[j:k],p[i:j],p[:i]))
        for t in (0,k-j,k-i,k):
            for h in range(-3,3):
                active[p[(t+h)%n]]=True


@njit
def _seed(seed):
    np.random.seed(seed)


def _tsp(d,nn,deadline):
    n=len(d)
    p=_tour(d,nn)
    best=p.copy()
    score=_tcost(d,p)
    active=np.ones(n,np.bool_)
    order=np.arange(n,dtype=np.int32)
    stale=0
    while time.perf_counter()<deadline:
        if _tdesc(d,nn,p,order,active,nn.shape[1]):
            continue
        val=_tcost(d,p)
        if val<=score:
            stale=0 if val<score else stale+1
            score,best=val,p.copy()
        else:
            stale+=1
            p[:]=best
        _kick(p,active,1+min(3,stale//50))
        if stale%16==0:
            active[:]=True
    return (p if _tcost(d,p)<score else best).tolist()


@njit
def _index(r,L,R,P,S,w,t):
    total = 0
    for h in range(1,L[t]+1):
        a = r[t,h]
        R[a],P[a] = t,h
        total+=w[a]
        S[a]=total
    r[t,L[t]+1]=0


@njit
def _init(d,nn,w,q):
    n,k = nn.shape
    cap = min(n-1,q//max(1,np.min(w[1:]))) if np.min(w[1:])>0 else n-1
    r = np.zeros((n,cap+2),np.int32)
    L = np.ones(n,np.int32)
    L[0]=0
    R = np.arange(n,dtype=np.int32)
    P = np.ones(n,np.int32)
    S = w.copy()
    for i in range(1,n):
        r[i,1]=i
    for idx in _start(d,nn,False):
        i = idx//k
        if not i:
            continue
        j = nn[i,idx%k]
        u,v = R[i],R[j]
        a,b = L[u],L[v]
        if u==v or (P[i]!=1 and P[i]!=a) or (P[j]!=1 and P[j]!=b):
            continue
        if S[r[u,a]]+S[r[v,b]]>q or d[i,j]>d[i,0]+d[0,j]:
            continue
        if P[i]==1:
            r[u,1:a+1]=r[u,1:a+1][::-1].copy()
        if P[j]==1:
            r[u,a+1:a+b+1]=r[v,1:b+1]
        else:
            r[u,a+1:a+b+1]=r[v,1:b+1][::-1]
        L[u],L[v]=a+b,0
        r[v,1]=0
        _index(r,L,R,P,S,w,u)
    return r,L,R,P,S


@njit
def _cost(d,r,L):
    val=0.
    for t in range(1,len(L)):
        for h in range(L[t]+1):
            val+=d[r[t,h],r[t,h+1]]
    return val


@njit
def _desc(d,nn,w,q,r,L,R,P,S,order,k):
    np.random.shuffle(order)
    moved=0
    for x in order:
        u,i=R[x],P[x]
        a,b=r[u,i-1],r[u,i+1]
        m=L[u]
        A=S[r[u,m]]
        best=0.
        typ=0
        v=j=0
        for h in range(k):
            y=nn[x,h]
            t,z=R[y],P[y]
            c,e=r[t,z-1],r[t,z+1]
            if t==u:
                if abs(i-z)<=1:
                    continue
                gain=d[a,x]+d[c,y]-d[a,c]-d[x,y]
                if gain>best:
                    best,typ,v,j=gain,1,t,z
                gain=d[x,b]+d[y,e]-d[x,y]-d[b,e]
                if gain>best:
                    best,typ,v,j=gain,2,t,z
            B=S[r[t,L[t]]]
            if t==u or B+w[x]<=q:
                gain=d[a,x]+d[x,b]-d[a,b]+d[c,y]-d[c,x]-d[x,y]
                if gain>best:
                    best,typ,v,j=gain,3,t,z
                gain=d[a,x]+d[x,b]-d[a,b]+d[y,e]-d[y,x]-d[x,e]
                if gain>best:
                    best,typ,v,j=gain,3,t,z+1
            if t==u or (A-w[x]+w[y]<=q and B-w[y]+w[x]<=q):
                gain=d[a,x]+d[x,b]+d[c,y]+d[y,e]-d[a,y]-d[y,b]-d[c,x]-d[x,e]
                if gain>best:
                    best,typ,v,j=gain,4,t,z
            if u!=t:
                if S[x]+B-S[y]<=q and S[y]+A-S[x]<=q:
                    gain=d[x,b]+d[y,e]-d[x,e]-d[y,b]
                    if gain>best:
                        best,typ,v,j=gain,5,t,z
                if S[x]+S[y]<=q and A+B-S[x]-S[y]<=q:
                    gain=d[x,b]+d[y,e]-d[x,y]-d[b,e]
                    if gain>best:
                        best,typ,v,j=gain,6,t,z
                if b and B+w[x]+w[b]<=q:
                    f=r[u,i+2]
                    gain=d[a,x]+d[b,f]-d[a,f]+d[c,y]-d[c,x]-d[b,y]
                    if gain>best:
                        best,typ,v,j=gain,7,t,z
                    gain=d[a,x]+d[b,f]-d[a,f]+d[y,e]-d[y,x]-d[b,e]
                    if gain>best:
                        best,typ,v,j=gain,7,t,z+1
            if h>=11 and best>0:
                break
        if not typ:
            continue
        moved+=1
        n=L[v]
        if typ<=2:
            start=min(i,j)+typ-1
            stop=max(i,j)+typ-1
            r[u,start:stop]=r[u,start:stop][::-1].copy()
        elif typ==3 or typ==7:
            count=1 if typ==3 else 2
            r[u,i:m-count+1]=r[u,i+count:m+1].copy()
            L[u]-=count
            if v==u and j>i:
                j-=count
            r[v,j+count:L[v]+count+1]=r[v,j:L[v]+1].copy()
            r[v,j]=x
            if count==2:
                r[v,j+1]=b
            L[v]+=count
        elif typ==4:
            r[u,i],r[v,j]=r[v,j],x
        elif typ==5:
            temp=r[u,i+1:m+1].copy()
            r[u,i+1:i+n-j+1]=r[v,j+1:n+1]
            r[v,j+1:j+m-i+1]=temp
            L[u],L[v]=i+n-j,j+m-i
        else:
            temp=r[u,i+1:m+1][::-1].copy()
            r[u,i+1:i+j+1]=r[v,1:j+1][::-1]
            r[v,m-i+1:m-i+n-j+1]=r[v,j+1:n+1].copy()
            r[v,1:m-i+1]=temp
            L[u],L[v]=i+j,m-i+n-j
        _index(r,L,R,P,S,w,u)
        if v!=u:
            _index(r,L,R,P,S,w,v)
    return moved


@njit
def _ruin(d,nn,w,q,r,L,R,P,S,count):
    n,k=nn.shape
    x=np.random.randint(1,n)
    rem=np.empty(count,np.int32)
    size=0
    for h in range(count*3):
        if size==count:
            break
        if h>0:
            x=nn[x,np.random.randint(min(k,16))]
        u=R[x]
        if not u:
            x=np.random.randint(1,n)
            continue
        m=L[u]
        l=min(count-size,np.random.randint(1,min(m,10)+1))
        i=min(m-l+1,max(1,P[x]-np.random.randint(l)))
        for s in range(i,i+l):
            rem[size]=r[u,s]
            R[rem[size]]=0
            size+=1
        r[u,i:m-l+1]=r[u,i+l:m+1].copy()
        L[u]-=l
        _index(r,L,R,P,S,w,u)
    np.random.shuffle(rem[:size])
    if np.random.random()<0.5:
        rem[:size]=rem[:size][np.argsort(w[rem[:size]])[::-1]]
    for h in range(size):
        x=rem[h]
        best=np.inf
        v=0
        j=1
        empty=0
        for t in range(1,n):
            if not L[t]:
                empty=t
                continue
            if S[r[t,L[t]]]+w[x]>q:
                continue
            for z in range(1,L[t]+2):
                a,b=r[t,z-1],r[t,z]
                delta=d[a,x]+d[x,b]-d[a,b]
                if delta<best:
                    best,v,j=delta,t,z
        if not v:
            v=empty
        r[v,j+1:L[v]+2]=r[v,j:L[v]+1].copy()
        r[v,j]=x
        L[v]+=1
        _index(r,L,R,P,S,w,v)


@njit
def _copy(src,length,dst,dl):
    for t in range(1,len(length)):
        dl[t]=length[t]
        dst[t,:dl[t]+2]=src[t,:dl[t]+2]


@njit
def _restore(src,length,r,L,R,P,S,w):
    _copy(src,length,r,L)
    for t in range(1,len(L)):
        _index(r,L,R,P,S,w,t)


def solve(d,w,q,seed,deadline):
    seed=int(seed)%4294967296
    _seed(seed)
    n=len(d)
    if n<=2:
        if w is None:
            return list(range(n))
        return [[0,1,0]] if n==2 else []
    nn=_neighbors(d,int(w is not None))
    if w is None:
        if n<8:
            return _tour(d,nn).tolist()
        return _tsp(d,nn,deadline)
    q=int(q)
    rng=np.random.default_rng(seed)
    state=_init(d,nn,w,q)
    r,L,R,P,S=state
    order=np.arange(1,n,dtype=np.int32)
    best,bl=np.empty_like(r),L.copy()
    _copy(r,L,best,bl)
    score=_cost(d,r,L)
    stale=0
    while time.perf_counter()<deadline:
        for h in range(20):
            if time.perf_counter()>=deadline or not _desc(d,nn,w,q,*state,order,min(nn.shape[1],32)):
                break
        value=_cost(d,r,L)
        if value<=score:
            stale=0 if value<score else stale+1
            _copy(r,L,best,bl)
            score=value
        else:
            stale+=1
            _restore(best,bl,*state,w)
        if time.perf_counter()>=deadline:
            break
        count=min(n-1,int(rng.integers(9,40+min(60,stale))))
        _ruin(d,nn,w,q,*state,count)
    return [best[t,:bl[t]+2].tolist() for t in range(1,n) if bl[t]]


def warm():
    n=32
    a=np.arange(n,dtype=np.float64)
    d=np.abs(a[:,None]-a[None,:])
    w=np.ones(n,np.int64)
    w[0]=0
    _seed(1)
    nn=_neighbors(d,0)
    p=_tour(d,nn)
    active=np.ones(n,np.bool_)
    _tdesc(d,nn,p,np.arange(n,dtype=np.int32),active,nn.shape[1])
    _kick(p,active,1)
    _tcost(d,p)
    nn=_neighbors(d,1)
    state=_init(d,nn,w,5)
    r,L=state[:2]
    _cost(d,r,L)
    _desc(d,nn,w,5,*state,np.arange(1,n,dtype=np.int32),16)
    _ruin(d,nn,w,5,*state,10)
    src,sl=r.copy(),L.copy()
    _copy(r,L,src,sl)
    _restore(src,sl,*state,w)


