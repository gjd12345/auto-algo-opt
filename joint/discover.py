"""Mechanism-guided variation. All decisions are made on development cases."""
from pathlib import Path
import json,random,math
from time import perf_counter
from .sample import sample
from . import routing
from .search import write,key
import numpy as np

def make(name,base='recent',**extra):
    a=next(c for c in routing.candidates('cvrp') if c['structure']=='strong' and c['policy']==base)
    return {**a,'policy':name,**extra}

def pool():
    return [make('classic','classic'),make('recent'),make('all','static'),
            make('no_bonus',opening=0.),make('half_bonus',opening=.2),
            make('strict_recent',structure='strict'),
            *[make('single_'+rule,direct=rule) for rule in ['index','near','far','radial_load','dispersion']],
            *[make(m,ruin=m) for m in ['compact','scaled','pulse']],
            make('graph12',degree=12),make('graph20',degree=20),
            make('plain_compact','classic',ruin='compact'),
            make('graph12_classic','classic',degree=12)]

def runset(path,instances,configs,seed,seconds,rounds,order,deadline=float("inf"),**kw):
    rng=random.Random(order)
    labels=[key(c) for c in configs]
    assert len(set(labels))==len(labels)
    out={k:[] for k in labels}
    ids=list(range(len(instances)))
    rng.shuffle(ids)
    with path.open('x') as f:
        for i in ids:
            perm=configs.copy()
            rng.shuffle(perm)
            starts=[]
            for c in perm:
                if perf_counter()>=deadline:raise TimeoutError("budget reached; no incomplete ranking")
                r=routing.solve('cvrp',c,instances[i],seed,seconds,rounds)
                starts.append(r['initial'])
                row=dict(i=i,name=key(c),seed=seed,r=r,**kw)
                out[key(c)].append(row)
                f.write(json.dumps(row,allow_nan=False)+'\n')
                f.flush()
            assert max(starts)-min(starts)<1e-7
    return {k:sorted(v,key=lambda r:r['i']) for k,v in out.items()}

def collect(data):
    out={}
    for k,rows in data.items():
        g=[x['r'] for x in rows]
        total=lambda s:sum(x[s] for x in g)
        out[k]=dict(loss=total('loss'),length=total('length'),ok=total('ok'),it=total('it'),
                    elapsed=total('elapsed'),explicit=total('explicit'),compact=total('compact'),
                    insert_calls=sum(x['calls'][1] for x in g))
    return out

def main(root):
    root.mkdir()
    instances=sample(9350711,24)
    cfg=pool()
    write(root/'setup.json',dict(sample=9350711,n=24,fit=[i for i in range(24) if (i//4+i)%2==0],
          policies=cfg,seed=81357,rounds=36,limit=.25))
    routing.warm('cvrp')
    out={}
    for stage in ['fixed','timed']:
        short=stage=='fixed'
        cases=[c for i,c in enumerate(instances) if (i//4+i)%2==0] if short else instances
        z=collect(runset(root/(stage+'.jsonl'),cases,cfg,81357,None if short else .25,
                         36 if short else 1000,99012))
        out[stage]=z
        print(stage,sorted((round(x['loss'],2),k,x['it'],x['ok']) for k,x in z.items()),flush=True)
    write(root/'summary.json',out)
if __name__=='__main__':
    import sys
    main(Path(sys.argv[1]))
