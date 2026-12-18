"""Compose inter-route string exchange with a hard-capacity local search."""
import sys,json
from pathlib import Path
from time import perf_counter
from random import Random
import numpy as np
from .segments import improve
from .sample import sample
from .search import write
from postmid.develop import prepare_instance_arrays,cv
from postmid.audit import scalar

def close(paths,d,w,q,steps,prepared=None):
    current=paths
    for step in steps:
        if step=='T':
            from .triple import improve as reconnect
            current=reconnect(current,d)[0]
        elif step=='L':
            if prepared is None:prepared=cv.kernels.build_neighbors(d)
            z,_=cv.kernels.local_search([r[1:-1] for r in current],d,w/q,*prepared,
                                           exact=False,limit=1.,penalty=0.)
            current=[[0]+r+[0] for r in z]
        else:
            current=improve(current,d,w,q,int(step))[0]
    return current

def study(folder):
    records=[]
    rng=Random(71277)
    warm=False
    for source in ('order','branch'):
        src=folder/source
        p=json.loads((src/'protocol.json').read_bytes())
        cases=sample(p['generator'],p['n'])
        for x in map(json.loads,(src/'paired.jsonl').read_bytes().splitlines()):
            if x['name']!='strong/recent':continue
            r=x['r']
            case=cases[x['i']]
            d,w,q=prepare_instance_arrays(case)
            paths=r['solution']
            if not warm:
                close(paths,d,w,q,'8L')
                warm=True
            choices=['L','4L','8L','L8','L8L']
            rng.shuffle(choices)
            for steps in choices:
                start=perf_counter()
                z=close(paths,d,w,q,steps)
                t=perf_counter()-start
                saved=r['length']-scalar(case,z)
                assert saved>=-1.e-7
                records.append(dict(source=source,i=x['i'],n=case['size'],base=r['length'],steps=steps,
                    gain=saved,time=t,room=p['seconds']-r['elapsed']))
    return records

def summary(z):
    for mode in ['L','4L','8L','L8','L8L']:
        group=[r for r in z if r['steps']==mode]
        g=sum(r['gain'] for r in group)
        print(mode,len(group),sum(r['gain']>1.e-7 for r in group),round(g,3),round(100*g/sum(r['base'] for r in group),4),
              np.round(1.e3*np.percentile([r['time'] for r in group],[50,95,100]),3),
              sum(r['room']<r['time'] for r in group))
if __name__=='__main__':
    z=study(Path(sys.argv[1]))
    write(Path(sys.argv[2]),z)
    summary(z)