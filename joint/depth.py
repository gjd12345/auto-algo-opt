"""Design the time and position of a mathematical insertion bonus."""
import sys,json
from pathlib import Path
from .discover import make,runset,routing
from .search import key,write
from .sample import sample
from .paired import estimate
from .threshold import limit
import numpy as np

def policies():
    reward=limit(1.7)+.0001
    return [dict(c,compiled=True) for c in [make('classic','classic'),make('recent'),
        make('envelope',opening=reward),
        *[make(f'{s}{f}',split=s,fraction=f/100,opening=reward)
          for s in ('head','tail','even') for f in (25,50)],
        make('graph',degree=12)]]

def assess(data,cfg,cases):
    sizes=np.array([len(c['demands']) for c in cases])
    table=np.array([[r['r']['loss'] for r in data[key(c)]] for c in cfg]).T
    ref,=[i for i,c in enumerate(cfg) if c['policy']=='recent']
    summary={}
    for i,c in enumerate(cfg):
        z=[r['r'] for r in data[key(c)]]
        agg=lambda k:sum(x[k] for x in z)
        counts=lambda k:sum(x[k][1] for x in z)
        row=dict(length=agg('length'),loss=agg('loss'),ok=agg('ok'),iterations=agg('it'),
                 opened=counts('opened'),opportunities=counts('inserts'))
        for k,mask in [('small',sizes<=120),('large',sizes>120),('all',sizes>0)]:
            v=estimate(table[mask],sizes[mask],ref)
            row[k]=dict(gain=v['gain'][i],se=v['se'][i],conservative=v['penalized'][i],
                pct=100*(1-table[mask,i].sum()/table[mask,ref].sum()))
        summary[c['policy']]=row
    return summary

def run(dest):
    dest.mkdir()
    cfg=policies()
    write(dest/'setup.json',dict(candidates=cfg,suite=9350716,n=24,seed=17733,seconds=.25,rounds=1000,
             primary='whether head/tail order matters in pilot',order=69124))
    routing.warm('cvrp')
    cases=sample(9350716,24)
    raw=runset(dest/'pilot.jsonl',cases,cfg,17733,.25,1000,69124)
    out=assess(raw,cfg,cases)
    write(dest/'pilot.json',out)
    for k,t in out.items():
        print(k,t['ok'],round(t['length'],2),t['iterations'],t['opened'],t['opportunities'],
              *[round(t[h]['pct'],4) for h in ('small','large','all')])
if __name__=='__main__':run(Path(sys.argv[1]))
