"""Timed deployment comparison of learned second repairs and two matched controls."""
from pathlib import Path
import json,sys
from time import perf_counter
from .discover import routing,runset,make
from .sample import sample
from .search import write,key
from .depth import assess

def run(src,dest):
    fit=json.loads(src.read_bytes())
    schedule=fit['methods'][fit['selection']]['schedule']
    base=dict(make('recent'),compiled=True)
    def branch(name,mode):
        return dict(base,policy=name,second_seed=671232,second={t:mode or k for t,k in schedule.items()})
    cfg=[base,branch('learned',None),branch('single','single'),branch('savings','half')]
    dest.mkdir()
    protocol=dict(generator=9350720,n=48,order=33511,seed=75118,seconds=.25,rounds=1000,candidates=cfg,
        model_calls=0,primary='relative total timed loss learned vs recent',bootstrap_seed=23342)
    write(dest/'protocol.json',protocol)
    routing.warm('cvrp')
    routing.solve('cvrp',cfg[1],routing.cases('cvrp')[0],141,None,3)
    start=perf_counter()
    cases=sample(protocol['generator'],protocol['n'])
    z=runset(dest/'paired.jsonl',cases,cfg,protocol['seed'],.25,1000,protocol['order'])
    scores=assess(z,cfg,cases)
    for c in cfg:
        v=scores[c['policy']]
        data=[r['r'] for r in z[key(c)]]
        v['time']=sum(r['elapsed'] for r in data)
        v['overhead']=sum(r['second']['elapsed'] for r in data if r['second'])
        v['wins']=sum(r['second']['wins'] for r in data if r['second'])
        v['visits']=sum(r['second']['visits'] for r in data if r['second'])
        print(c['policy'],v['loss'],v['ok'],v['iterations'],v['overhead'],v['wins'],v['visits'],v['all']['pct'])
    write(dest/'results.json',dict(scores=scores,elapsed=perf_counter()-start))
if __name__=='__main__':run(*map(Path,sys.argv[1:]))