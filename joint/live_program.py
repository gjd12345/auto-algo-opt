"""Joint online deployment of offline-designed CVRP finishers on fresh development data."""
import sys,json
from pathlib import Path
import numpy as np
from collections import Counter
from .search import write,key
from .program import warm,sample,scalar
from .discover import runset,routing,make

def run(src,dest):
    dest.mkdir()
    cfg=[dict(make('recent'),compiled=True)]
    for name in ('selected','pathwise'):
        cfg.append(json.loads((src/(name+'.plan.json')).read_bytes())['candidate'])
    setup=dict(candidates=cfg,generator=9350722,n=24,seconds=.25,rounds=1000,seed=79217,
               order=9123,model_calls=0,primary='pathwise vs recent timed total loss')
    write(dest/'protocol.json',setup)
    routing.warm('cvrp')
    warm(routing.cases('cvrp')[0])
    cases=sample(setup['generator'],setup['n'])
    raw=runset(dest/'paired.jsonl',cases,cfg,setup['seed'],setup['seconds'],setup['rounds'],setup['order'])
    info={}
    for j,c in enumerate(cfg):
        z=[r['r'] for r in raw[key(c)]]
        assert all(abs(scalar(case,r['solution'])-r['length'])<1.e-7 for case,r in zip(cases,z))
        if not j:base=z
        ok=np.array([a['ok'] and b['ok'] for a,b in zip(base,z)])
        loss=lambda data:np.array([x['loss'] for x in data])
        t=loss(base)-loss(z)
        stats=dict(ontime=sum(r['ok'] for r in z),length=sum(r['length'] for r in z),
           loss=sum(r['loss'] for r in z),pct=100*t.sum()/loss(base).sum(),
           common=int(sum(ok)),common_pct=100*t[ok].sum()/loss(base)[ok].sum(),
           wins=int(sum(t>1.e-7)),ties=int(sum(abs(t)<=1.e-7)),iterations=sum(r['it'] for r in z))
        if j:
            fin=[r['final'] for r in z]
            stats.update(schedules=dict(Counter(r['steps'] for r in fin)),time=sum(r['seconds'] for r in fin),
                     gains=sum(r['gain'] for r in fin),improved=sum(r['gain']>1.e-7 for r in fin),
                     prefix_pct=100*sum(r['gain'] for r in fin)/sum(r['before'] for r in fin))
        info[c['policy']]=stats
        print(c['policy'],stats)
    write(dest/'summary.json',info)
if __name__=='__main__':run(*map(Path,sys.argv[1:]))