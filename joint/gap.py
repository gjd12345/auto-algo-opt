"""Witness and retirement of the unsafe assumption that short operators cover all long exchanges."""
import sys,json
from pathlib import Path
from time import perf_counter
from collections import Counter
import numpy as np
from . import residual
from .program import action,measure_length,prepare_instance_arrays,scalar
from .transfer_end import batches
from .search import write

def witness(k):
    h=k+1
    w=np.ones(4*h+1);w[0]=0
    x=np.array([0]+([1]*h+[-1]*h)*2,dtype=float)
    d=np.abs(x[:,None]-x[None,:])
    params=(d,w,2*h)
    paths=[[0,*range(1+2*h*r,1+2*h*(r+1)),0] for r in (0,1)]
    old=measure_length(paths,d)
    vals={a:measure_length(action(paths,params,a)[0],d) for a in [str(k),'T','C','L']}
    new,gain,label=residual.improve(paths,*params,covered=k)
    assert old==8. and vals[str(k)]==vals['T']==vals['C']==old and vals['L']==4.
    assert gain==4. and measure_length(new,d)==4. and label=='tail'
    return dict(k=k,old=old,after=vals,move=label,new=measure_length(new,d))
def run(root):
    folder=root/'cycles'
    witness_result=witness(4)
    print(witness_result)
    results=[]
    for g,i,c,r in batches(root):
        arr=prepare_instance_arrays(c)
        base=r['solution']
        z,v=action(base,arr,'4')
        z,t=action(z,arr,'T')
        if v+t>1.e-7:continue
        if not results:residual.improve(z,*arr,covered=4)
        start=perf_counter()
        updated,gain,kind=residual.improve(z,*arr,covered=4)
        dt=perf_counter()-start
        assert abs(scalar(c,updated)+gain-r['length'])<1.e-7
        results.append(dict(g=g,i=i,kind=kind,gain=gain,time=dt))
    print(len(results),Counter(x['kind'] for x in results),sum(x['gain'] for x in results))
    write(folder/'residual.json',dict(witness=witness_result,states=results))
if __name__=='__main__':run(Path(sys.argv[1]))