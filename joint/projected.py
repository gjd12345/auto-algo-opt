"""Exact route-bound screening, followed by pricing on the remaining vertex set."""
import json,sys
from pathlib import Path
from time import perf_counter
import numpy as np
from .route_bound import pack,bounds
from .chains import fill,materialize
from .residual import tails
from .progressive import extend
from .program import samples,prepare_instance_arrays,scalar,action
from .search import write

def solve(paths,d,w,q):
    start=perf_counter()
    bundle=pack(paths,d,w,q)
    x,n,weights,desc,offset,load=bundle
    tail=tails(x,n,d,weights,int(q),-1)
    b,e=bounds(bundle,d,q)
    threshold=-tail[-1]-1.e-10
    keep=np.flatnonzero(b>=threshold)
    before=perf_counter()
    m=len(b)
    cost=np.full((m,m),np.inf)
    ins=np.zeros((m,m),np.int32)
    fill(x,n,d,weights,int(q),2,desc,offset,load,cost,ins,keep)
    init=((-1,-1,-1.e-9),(-1,-1,-1,-1.e-9))
    best,tri=extend(cost,keep,0,len(keep),np.full(m,np.inf),init,True)
    result,gain,label=materialize(paths,desc,ins,tri,best,tail)
    total=perf_counter()-start
    counters=dict(n=m,active=len(keep),groups=int(np.count_nonzero(e>=threshold)),allgroups=m*(len(n)-1),
                  bound_seconds=before-start,total=total,ub=max(0.,float(b.max())),gain=gain,label=label)
    return result,counters

def run(root):
    folder=root/'chains'
    known={(r['g'],r['i']):r for r in map(json.loads,(folder/'paired.jsonl').read_bytes().splitlines())}
    out=[]
    for role in ['train','eval']:
        for g,i,c,r in samples(root,role):
            arr=prepare_instance_arrays(c)
            p=r['solution']
            value=r['length']
            for a in '4TL':
                if a=='L' and value==r['length']:continue
                new,gain=action(p,arr,a)
                if gain>1.e-7:p,value=new,value-gain
            if not out:solve(p,*arr)
            z,k=solve(p,*arr)
            assert abs(scalar(c,z)+k['gain']-value)<1.e-7 and abs(known[g,i]['two']-k['gain'])<1.e-7
            out.append(dict(g=g,i=i,role=role,**k))
    write(folder/'projected.json',out)
    for role in ['train','eval']:
        y=[r for r in out if r['role']==role]
        tot=lambda k:sum(x[k] for x in y)
        print(role,len(y),tot('active'),tot('n'),round(100*tot('active')/tot('n'),2),
          round(100*tot('groups')/tot('allgroups'),2),sum(r['active']==0 for r in y),
          np.round(1000*np.percentile([r['total'] for r in y],[50,95,100]),2),
          round(tot('bound_seconds')/tot('total'),3))
if __name__=='__main__':run(Path(sys.argv[1]))