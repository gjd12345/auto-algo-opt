from paired.protocol import ROOT, BASE, read, write, SEEDS
from finalbench.data import check
import numpy as np,hashlib,json
OUT=ROOT.parent/'decision-evidence'
def digest(o):return hashlib.sha256(json.dumps(o,sort_keys=True,ensure_ascii=False).encode()).hexdigest()
def cases(task,stage):
    if stage=='confirm':
        seed=read(OUT/'lock.json')['seed']
        sizes=[150,200,500,1000]*6
        times=[.6,.75,2.,4.]*6
    elif stage=='select':
        seed=992263
        sizes=[150,200,420,750,150,200,500,820]
        times=[.42,.55,1.,1.8,.42,.55,1.1,2.]
    else:
        assert stage=='train'
        seed=951270
        sizes=[140,195,310,540]
        times=[.32,.43,.7,1.25]
    rng=np.random.default_rng(seed+(task=='tsp'))
    panel=[]
    for j,(n,b) in enumerate(zip(sizes,times)):
        mode=(j+j//4)%4
        if mode in (1,2):
            k=max(6,round(np.sqrt(n)*.6))
            xy=rng.integers(600,9400,(k,2))[rng.integers(k,size=n)]
            xy=np.clip(np.rint(xy+rng.normal(0,380,(n,2))),0,10000).astype(int)
        else:xy=rng.integers(0,10001,(n,2))
        x=xy.tolist();w=None;q=0
        if task=='cvrp':
            x.insert(0,[5000,5000] if mode in (0,1) else [500,500])
            w=[0]+rng.integers(1,11,n).tolist()
            q=[48,160,52,145][mode]
        panel.append((x,w,q,b))
    return panel
def frozen(task):
    items={'classic':{}}
    manifest=read(BASE/'finalists.json')
    for a in ['guided','direct']:
        for i,s in enumerate(SEEDS,1):
            f=BASE/f'{task}-{a}-{s}'/'winner.json'
            assert hashlib.sha256(f.read_bytes()).hexdigest()==manifest[f.parent.name]
            r=read(f)['winner']
            items[a+str(i)]=r['entry'] if r else None
    return items
def valid(panel,rows,timed=True):
    assert len(panel)==len(rows)
    for (xy,w,q,b),row in zip(panel,rows):
        try:
            cost=check((xy,w,q),row['solution'])
            row.update(cost=cost,feasible=True,ontime=row['elapsed']<=b)
            row['ok']=bool(row['ontime'] or not timed)
        except Exception as e:
            row.update(feasible=False,ok=False,ontime=False)
            row.setdefault('error',repr(e))
    return [r['cost'] if r['ok'] else None for r in rows]