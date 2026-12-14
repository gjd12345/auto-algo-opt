"""Bounded incremental search. observe(m,index) reveals one evaluation, never holdout."""
from collections import defaultdict
from math import isfinite
import time
import numpy as np

def search(observe, order, mode, signal=None, limit=9, models=(0,1,4,8), seconds=90., overhead=0.):
    t=time.perf_counter()
    if limit<1 or len(order)<limit-1 or len(set(order))!=len(order) or -1 in order:
        raise ValueError("insufficient or duplicate offers")
    if mode not in ('fixed','screen','restart','current','recent','shrink','math','guard'):
        raise ValueError(mode)
    if mode=='math' and signal is None:raise ValueError("need pilot")
    spent=overhead
    log=[]
    best={}
    gain=defaultdict(list)
    def trial(m,why):
        nonlocal spent
        j=-1 if m not in best else order[len(gain[m])]
        remaining=seconds-spent-(time.perf_counter()-t)
        if remaining<=0 or len(log)>=limit:return False
        loss,bill=observe(m,j,remaining)
        if not (isfinite(bill) and bill>=0):raise ValueError("bill")
        spent+=bill
        log.append(dict(m=m,j=int(j),reason=why,cost=bill,loss=loss))
        if bill>remaining or loss is None:return False
        if not isfinite(loss) or loss<=0:raise ValueError("loss")
        prev=best.get(m,(loss,-1))
        if m in best:gain[m].append(max(0.,prev[0]-loss))
        best[m]=min(prev,(loss,int(j)))
        return True
    active=True
    for m in models[:1] if mode in ('fixed','guard') else models:
        if not trial(m,'neutral'):
            active=False
            break
    if not best:raise TimeoutError('no completed evaluation')
    def leader():return min(best,key=lambda m:(best[m][0],m))
    start=leader()
    stuck=0
    visited=False
    while active and len(log)<limit:
        a=leader()
        m=a
        reason='exploit'
        if mode=='guard' and len(best)==1 and stuck>=2 and len(log)+2<limit:
            active=trial(models[1],'open')
            stuck=0
            continue
        if mode=='restart' and stuck>=2 and not visited:
            m=min((z for z in best if z!=a),key=lambda z:best[z][0])
            visited=True
            reason='restart'
        if mode in ('recent','shrink','math','guard'):
            pool=[v for vs in gain.values() for v in vs]
            # 0.25% weak prior. Unseen arms borrow from observed improvements.
            prior=(.0025*best[a][0]+sum(pool))/(1+len(pool))
            def forecast(z):
                g=gain[z]
                v=(sum(g)+2*prior)/(len(g)+2)/(1+len(g))
                if mode=='recent':v=g[-1] if g else prior
                if mode=='math':v*=min(2.,signal[z]/max(1.e-9,np.mean(list(signal.values()))))
                return best[z][0]-v
            m=min(best,key=lambda z:(forecast(z),best[z][0],z))
            if m!=a:reason='challenge'
        prev=best[a][0]
        active=trial(m,reason)
        stuck=stuck+1 if best[leader()][0]>=prev else 0
    m=leader()
    return dict(mode=mode,m=m,j=best[m][1],loss=best[m][0],first=start,
                spent=spent+time.perf_counter()-t,log=log,complete=active)

def regret(D,V):
    a=int(np.argmin(D))
    G=D-V
    return float(V[a]-V.min()), float(np.max(G-G[a]-(D-D[a])))

