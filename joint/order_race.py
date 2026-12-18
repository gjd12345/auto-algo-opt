"""Timed development screen for policies induced by exact ordering boundaries."""
from pathlib import Path
from time import perf_counter
import json,sys
from .discover import routing,runset,make
from .search import write,key
from .sample import sample
from .depth import assess

def run(src,dest):
    dest.mkdir()
    cfg=json.loads((src/'pool.json').read_bytes())
    proto=dict(generator=9350719,n=24,seconds=.25,rounds=1000,candidates=cfg,
               seed=36119,order=86102,calls=0,primary='order vs recent, then best variant by aggregate timed loss')
    write(dest/'protocol.json',proto)
    routing.warm('cvrp')
    routing.solve('cvrp',cfg[1],routing.cases('cvrp')[0],141,None,3)
    start=perf_counter()
    cases=sample(proto['generator'],proto['n'])
    data=runset(dest/'paired.jsonl',cases,cfg,proto['seed'],.25,1000,proto['order'])
    scores=assess(data,cfg,cases)
    for c in cfg:
        v=scores[c['policy']]
        z=[r['r'] for r in data[key(c)]]
        v['repair']=sum(x['repair_seconds'] for x in z)
        v['elapsed']=sum(x['elapsed'] for x in z)
        print(c['policy'],round(v['loss'],2),v['ok'],v['iterations'],round(v['repair'],3),round(v['all']['pct'],4))
    keep=sorted(cfg[2:],key=lambda c:scores[c['policy']]['loss'])[:2]
    write(dest/'result.json',dict(seconds=perf_counter()-start,scores=scores,variants=keep))
if __name__=='__main__':run(*map(Path,sys.argv[1:]))