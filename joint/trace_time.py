"""One complete traversal per rule. Observe availability without re-running for deadlines."""
from pathlib import Path
import json,sys,random
from time import perf_counter
import numpy as np
from .program import samples,action,prepare_instance_arrays
from .progressive import improve
from .search import write

def run(root):
    d=root/'chains'
    winner=json.loads((d/'order_fit.json').read_bytes())['winner']
    opts=[winner,'short','natural']
    rng=random.Random(61771)
    rows=[]
    known={r['i']:r['two'] for r in map(json.loads,(d/'paired.jsonl').read_bytes().splitlines()) if r['role']=='eval'}
    for _,i,c,r in samples(root,'eval'):
        arrays=prepare_instance_arrays(c)
        p=r['solution']
        gain=0.
        for a in '4TL':
            if a=='L' and gain<1.e-7:continue
            z,s=action(p,arrays,a)
            if s>1.e-7:p,gain=z,gain+s
        if not rows:
            for mode in opts:improve(p,*arrays,mode=mode)
        rng.shuffle(opts)
        for mode in opts:
            log=[]
            t=perf_counter()
            _,val,_=improve(p,*arrays,mode=mode,trace=log,chunk=16)
            dt=perf_counter()-t
            assert abs(val-known[i])<1.e-7
            rows.append(dict(i=i,n=c['size'],mode=mode,trace=log,time=dt))
    write(d/'trace.json',rows)
    for k in opts:
        x=[r for r in rows if r['mode']==k]
        print(k,np.round(np.percentile([r['time']*1000 for r in x],[50,95,100]),2))
        for ms in (1,2,3,5,8,12):
            g=[max([0.]+[v[2] for v in r['trace'] if v[3]+.00015<=ms/1e3]) for r in x]
            print(ms,round(sum(g),3),sum(v>1.e-7 for v in g))
if __name__=='__main__':run(Path(sys.argv[1]))