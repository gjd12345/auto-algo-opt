"""Evaluate learned conditional terminals on archived common input solutions."""
from pathlib import Path
import json,sys,random
from time import perf_counter
from collections import Counter
import numpy as np
from .program import action,samples,measure_length
from postmid.develop import prepare_instance_arrays
from postmid.audit import scalar
from .search import write

from .program import execute

def review(folder,dest):
    policy=json.loads((folder/'program/policy.json').read_bytes())
    choices=['4TL','8L','8TL','tree15','tree20','4T','T']
    rng=random.Random(17732)
    out=[]
    with (dest/'comparison.jsonl').open('x') as f:
        for g,i,c,r in samples(folder,'eval'):
            arrays=prepare_instance_arrays(c)
            p=r['solution']
            if not out:execute(p,arrays,'8TL')
            rng.shuffle(choices)
            row=dict(i=i,n=c['size'],before=r['length'],room=.25-r['elapsed'],result={})
            for k in choices:
                cfg=dict(policy,plans={k[4:]:policy['plans'][k[4:]]}) if k.startswith('tree') else k
                start=perf_counter()
                z,code,values=execute(p,arrays,cfg)
                length=measure_length(z,arrays[0])
                elapsed=perf_counter()-start
                assert abs(scalar(c,z)-length)<1.e-7 and abs(r['length']-length-sum(values))<1.e-7
                row['result'][k]=dict(steps=code,gain=sum(values),time=elapsed,by_op=values)
            out.append(row)
            f.write(json.dumps(row)+'\n')
    assert len(out)==96
    rng=np.random.default_rng(71333)
    idx=(24*rng.integers(4,size=(10000,4,24))+np.arange(24)).reshape(10000,96)
    base=np.array([r['before'] for r in out])
    summary={}
    for k in choices:
        v=[r['result'][k] for r in out]
        t=np.array([z['time'] for z in v])
        g=np.array([z['gain'] for z in v])
        summary[k]=dict(pct=100*g.sum()/base.sum(),gain=g.sum(),improved=int(sum(g>1e-7)),ms=np.percentile(t*1000,[50,95,100]).tolist(),
            avg_ms=1000*t.mean(),counts=dict(Counter(z['steps'] for z in v)),beyond=sum(z['time']>r['room'] for z,r in zip(v,out)),
            ci=np.percentile(100*g[idx].sum(1)/base[idx].sum(1),[2.5,97.5]).tolist())
        print(k,round(summary[k]['pct'],4),summary[k]['improved'],round(summary[k]['avg_ms'],2),
              summary[k]['counts'],summary[k]['beyond'],np.round(summary[k]['ms'],2))
    write(dest/'comparison.json',summary)

if __name__=='__main__':review(*map(Path,sys.argv[1:]))