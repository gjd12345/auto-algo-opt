"""Frozen panels and external certificate scoring for paired synthesis."""
from pathlib import Path
import json, math, hashlib, time
import numpy as np
from finalbench.data import check
ROOT=Path(__file__).resolve().parents[1]
BASE=ROOT.parent/'paired-evidence-960'
SEEDS=(202612141,202612142,202612143)
CAP={'cvrp':100,'tsp':60}
ARMS=('guided','direct')
def write(path,obj):
    tmp=path.with_suffix('.part')
    tmp.write_text(json.dumps(obj,ensure_ascii=False,allow_nan=False,default=lambda x:x.tolist()),encoding='utf8')
    tmp.replace(path)
def read(path):return json.loads(path.read_bytes())
def panel(task,stage):
    assert stage in ('dev','select','test')
    rng=np.random.default_rng({'dev':741714,'select':825223,'test':647309}[stage]+(task=='tsp'))
    out=[]
    sizes={'dev':[240,420,630,850],'select':[380,520,800,1050,1200,1400],
           'test':[500,1000,2000,500,1000,2000,500,1000,2000,500,1000,2000]}[stage]
    for j,n in enumerate(sizes):
        cv=task=='cvrp'
        pts=rng.integers(0,10001,(n,2))
        if j%2:
            centers=rng.integers(400,9600,(12,2))
            pts=np.clip(np.rint(centers[rng.integers(12,size=n)]+rng.normal(0,320,(n,2))),0,10000).astype(int)
        xy=pts.tolist()
        w=None;q=0
        if cv:
            xy.insert(0,[5000,5000] if j%4<2 else [500,500])
            w=[0]+rng.integers(1,11,n).tolist()
            q=[45,180,60,120][j%4]
        b=([.38,.65,1.1,1.65][j] if stage=='dev' else
           2.5 if n<=800 else 4 if n<=1400 else 7)
        out.append((xy,w,q,b))
    return out
def as_suite(task,cases):
    return dict(split='dev',role='diagnostic_interactive',instances=[
        dict(customer_coordinates=x[1:],depot=x[0],demands=w[1:],capacity=q) if w else dict(coordinates=x)
        for x,w,q,b in cases])
def measure(task,entry,cases,folder,seed=141):
    start=time.perf_counter()
    try:
        if 'source' in entry:
            from .box import evaluate
            rs=evaluate(task,entry['source'],cases,seed)
        else:
            from .guided import evaluate
            from agent_skill_loop.bilevel_v3.solver_spaces import SolverConfig
            cfg=SolverConfig.from_dict(entry['solver_config']) if 'solver_config' in entry else None
            rs=evaluate(task,cfg,entry.get('program'),cases,seed)
        assert len(rs)==len(cases)
    except Exception as e:
        rs=[dict(error=type(e).__name__+': '+str(e)[:240]) for _ in cases]
    for r,(x,w,q,b) in zip(rs,cases):
        r['valid']=False
        try:
            val=check((x,w,q),r['solution'])
            r.update(cost=val,valid=True)
            if not 0<=r['elapsed']<=b:r['error']='late'
        except Exception:r.setdefault('error','invalid certificate')
    rec=dict(entry=entry,records=rs,wall=time.perf_counter()-start)
    write(folder,rec)
    return rs
def values(rows):
    return [r['cost'] if r.get('valid') and not r.get('error') else None for r in rows]
def score(rows,base):
    vals=values(rows)
    return float(np.mean([x/y if x else 10. for x,y in zip(vals,base)]))
def entries(path,arm):
    return read(path/('archive.json' if arm=='guided' else 'direct.json'))['entries']