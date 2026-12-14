"""Fresh equal-deadline development evaluation of the learned terminal policy."""
from pathlib import Path
from time import perf_counter
from .discover import routing,make,runset
from .sample import sample
from .search import write,key
from .finish import fit
from .depth import assess
from collections import Counter
import sys

def run(src,dest):
    dest.mkdir()
    base=dict(make('recent'),compiled=True)
    terminal=dict(base,policy='terminal',finish=dict(largest=210,frontier=fit(src)))
    longer=dict(base,policy='longer',main_share=.97)
    cfg=[base,terminal,longer]
    protocol=dict(generator=9350721,n=48,order=78123,seed=61766,seconds=.25,rounds=1000,candidates=cfg,
       model_calls=0,primary='terminal vs recent total loss at deadline, longer control .97',
       bootstrap_seed=90211,training=['order','branch'])
    write(dest/'protocol.json',protocol)
    write(dest/'learned.plan.json',dict(task='cvrp',version=1,candidate=terminal,seconds=.25,
          rounds=1000,model_calls=0,archives=72,terminal_evaluations=648))
    routing.warm('cvrp')
    routing.solve('cvrp',terminal,routing.cases('cvrp')[0],141,.25,4)
    start=perf_counter()
    cases=sample(protocol['generator'],protocol['n'])
    data=runset(dest/'paired.jsonl',cases,cfg,protocol['seed'],.25,1000,protocol['order'])
    scores=assess(data,cfg,cases)
    for c in cfg:
        v=scores[c['policy']]
        z=[r['r'] for r in data[key(c)]]
        v['seconds']=sum(x['elapsed'] for x in z)
        print(c['policy'],v['ok'],v['length'],v['loss'],v['iterations'],v['seconds'],v['all']['pct'])
        if c['policy']=='terminal':
            f=[x['final'] for x in z]
            v['schedule']=dict(Counter(x['steps'] for x in f))
            v['increment']=sum(x['gain'] for x in f)
            print(v['schedule'],v['increment'],sum(x['gain']>0 for x in f),sum(x['seconds'] for x in f))
    write(dest/'result.json',dict(scores=scores,elapsed=perf_counter()-start))
if __name__=='__main__':run(*map(Path,sys.argv[1:]))