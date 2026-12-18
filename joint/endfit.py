"""Fit a finalization action on archived feasible trajectories; no new solves."""
from pathlib import Path
import sys,json,random
from time import perf_counter
import numpy as np
from .sample import sample
from .segments import improve
from .search import write
from postmid.audit import scalar
from postmid.develop import prepare_instance_arrays

def evaluate(path):
    folder=Path(path)
    records=[]
    rng=random.Random(41223)
    warm=False
    for name in ['order','branch']:
        src=folder/name
        protocol=json.loads((src/'protocol.json').read_bytes())
        cases=sample(protocol['generator'],protocol['n'])
        for row in map(json.loads,(src/'paired.jsonl').read_bytes().splitlines()):
            if row['name']!='strong/recent':continue
            r=row['r']
            case=cases[row['i']]
            d,w,q=prepare_instance_arrays(case)
            p=r['solution']
            if not warm:
                improve(p,d,w,q,2)
                warm=True
            params=[1,2,4,8]
            rng.shuffle(params)
            for k in params:
                t=perf_counter()
                sol,saved,selected,cnt=improve(p,d,w,q,k)
                elapsed=perf_counter()-t
                assert abs(scalar(case,sol)+saved-r['length'])<1.e-7
                records.append(dict(source=name,i=row['i'],n=case['size'],base=r['length'],k=k,gain=saved,
                    time=elapsed,room=protocol['seconds']-r['elapsed'],choices=selected,positive=cnt))
    return records

def summary(rows):
    for s in ['order','branch','all']:
        for k in (1,2,4,8):
            z=[r for r in rows if r['k']==k and (s=='all' or r['source']==s)]
            t=np.array([x['time'] for x in z])*1000
            g=sum(r['gain'] for r in z)
            print(s,k,len(z),sum(r['gain']>0 for r in z),round(g,2),round(100*g/sum(r['base'] for r in z),4),
                np.round(np.percentile(t,[50,95,100]),3),sum(r['room']<r['time'] for r in z))
if __name__=='__main__':
    records=evaluate(sys.argv[1])
    write(Path(sys.argv[2]),records)
    summary(records)