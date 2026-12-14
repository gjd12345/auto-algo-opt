from .data import load,check,np
from time import perf_counter as clock
import sys,json
def matrix(xy):
    x,y=np.asarray(xy,float).T
    d=np.empty((len(x),len(x)))
    for i in range(0,len(x),128):
        d[i:i+128]=np.floor(.5+np.hypot(x[i:i+128,None]-x,y[i:i+128,None]-y))
    return d
def direct(mod,data,b):
    xy,w,q=data
    t=clock()
    sol=mod.solve(matrix(xy),None if w is None else np.asarray(w,np.int64),q,141,t+.96*b)
    return dict(solution=sol,elapsed=clock()-t)
if __name__=='__main__':
    from importlib import import_module
    mod=import_module('finalbench.'+sys.argv[1])
    mod.warm()
    for n,b in [('devC550',3),('devC2000',5),('devT1200',3)]:
        data=load(n)
        r=direct(mod,data,b)
        r.update(value=check(data,r['solution']),case=n,b=b)
        print(n,r['value'],r['elapsed'],flush=True)
        with open('finalbench/'+sys.argv[1]+'.jsonl','a') as f:print(json.dumps(r),file=f)