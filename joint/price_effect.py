"""Same-CPU paired comparison of complete and route-filtered enumeration."""
import json,sys,random
from pathlib import Path
from time import perf_counter
import numpy as np
from .program import samples,action,prepare_instance_arrays,scalar
from . import chains,bounded
from .search import write

def run(root):
    folder=root/'chains'
    out=[]
    rng=random.Random(18813)
    for role in ('train','eval'):
        for g,i,c,r in samples(root,role):
            arr=prepare_instance_arrays(c)
            p=r['solution']
            value=r['length']
            for a in '4TL':
                if a=='L' and value==r['length']:continue
                nxt,gain=action(p,arr,a)
                if gain>1.e-7:p,value=nxt,value-gain
            if not out:
                chains.improve(p,*arr)
                for k in ['upper','boundary']:bounded.improve(p,*arr,mode=k)
            row=dict(role=role,g=g,i=i,n=c['size'])
            seq=['upper','boundary','full']
            rng.shuffle(seq)
            for mode in seq:
                events=[]
                start=perf_counter()
                if mode=='full':z,gain,label=chains.improve(p,*arr)
                else:z,gain,label=bounded.improve(p,*arr,mode=mode,trace=events)
                seconds=perf_counter()-start
                assert abs(scalar(c,z)+gain-value)<1.e-7
                row[mode]=dict(gain=gain,seconds=seconds,label=label,events=events)
            assert np.ptp([row[k]['gain'] for k in seq])<1.e-7
            out.append(row)
    write(folder/'price.json',out)
    for role in ('train','eval'):
        rows=[x for x in out if x['role']==role]
        for mode in ['full','upper','boundary']:
            times=[x[mode]['seconds']*1000 for x in rows]
            print(role,mode,round(np.mean(times),3),np.round(np.percentile(times,[50,95,100]),2),
                [round(sum(max([0.]+[v for j,v,b,s in x[mode]['events'] if s*1e3<=ms]) for x in rows),2) for ms in (1,2,3,5)])
if __name__=='__main__':run(Path(sys.argv[1]))