"""Strictly improving reconnections at three cuts of a depot-anchored path."""
from numba import njit
import numpy as np

@njit(cache=True,nogil=True)
def sweep(row,d,passes):
    n=len(row)-2
    gains=0.
    for _ in range(passes):
        best=1.e-9
        bi=bj=bk=kind=-1
        for i in range(n-1):
            a,b=row[i],row[i+1]
            for j in range(i+1,n):
                c,e=row[j],row[j+1]
                old2=d[a,b]+d[c,e]
                for k in range(j+1,n+1):
                    f,g=row[k],row[k+1]
                    old=old2+d[f,g]
                    for bits in range(1,8):
                        p,q=(c,b) if bits&1 else (b,c)
                        u,v=(f,e) if bits&2 else (e,f)
                        alt=(d[a,u]+d[v,p]+d[q,g] if bits&4 else d[a,p]+d[q,u]+d[v,g])
                        if old-alt>best:
                            best=old-alt
                            bi,bj,bk,kind=i,j,k,bits
        if kind<0:break
        x=row[bi+1:bj+1].copy()
        y=row[bj+1:bk+1].copy()
        if kind&1:x=x[::-1]
        if kind&2:y=y[::-1]
        if kind&4:x,y=y,x
        row[bi+1:bi+1+len(x)]=x
        row[bi+1+len(x):bk+1]=y
        gains+=best
    return gains

def improve(paths,d,passes=4):
    gain=0.
    result=[]
    for p in paths:
        r=np.array(p,dtype=np.int64)
        gain+=sweep(r,d,passes)
        result.append(r.tolist())
    return result,gain