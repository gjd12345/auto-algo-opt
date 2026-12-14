"""Factorial attribution of a new operation and feedback on the same timing table."""
import json,sys
from pathlib import Path
from collections import Counter
from time import perf_counter
from math import fsum
import numpy as np
from .program import fit,describe,samples,action,prepare_instance_arrays,scalar
from .search import write

def fixed(rows,alphabet,limits,budget):
    a=[p for p in rows[0]['steps'] if set(p)<=set(alphabet) and sum(limits[k] for k in p)<=budget]
    def value(p):return fsum(row['steps'][p[:j+1]]['gain'] for j in range(len(p)) for row in rows)
    def cost(p):return fsum(row['steps'][p[:j+1]]['elapsed'] for j in range(len(p)) for row in rows)
    code=max(a+[''],key=lambda p:(round(value(p),7),-cost(p)))
    return code,value(code)

def fit_variants(src):
    rows=list(map(json.loads,(src/'training.jsonl').read_bytes().splitlines()))
    lim=json.loads((src/'policy.json').read_bytes())['limits']
    models={}
    for ms in (8,15,20):
        for label,alphabet in [('base','T48L'),('cycle','T48LC')]:
            policy=fit(rows,lim,ms/1000,alphabet=alphabet)
            p,g=fixed(rows,alphabet,lim,ms/1000)
            models[f'{ms}_{label}_fixed']=dict(policy=p,train=g)
            models[f'{ms}_{label}_feedback']=dict(policy=policy,train=policy['gain'])
    return models

def evaluate(root):
    src=root/'cycles'
    models=fit_variants(src)
    write(src/'nested.plan.json',models)
    out=[]
    for g,i,c,r in samples(root,'eval'):
        d=prepare_instance_arrays(c)
        if not out:
            for a in '4TLC':action(r['solution'],d,a)
        row=dict(i=i,n=c['size'],base=r['length'],cases={})
        cache={}
        for k,v in models.items():
            p=v['policy']
            z=r['solution']
            cost=r['length']
            t=0.
            code=''
            while p:
                a=p[0] if isinstance(p,str) else p['op']
                if not a:break
                sig=(tuple(tuple(h) for h in z),a)
                if sig not in cache:
                    start=perf_counter()
                    h,gain=action(z,d,a)
                    elapsed=perf_counter()-start
                    assert abs(scalar(c,h)-cost+gain)<1.e-7
                    cache[sig]=(h,gain,elapsed)
                h,gain,elapsed=cache[sig]
                t+=elapsed
                code+=a
                if gain>1.e-7:
                    cost-=gain
                    z=h
                p=p[1:] if isinstance(p,str) else p['branches'][int(gain>1.e-7)]
            row['cases'][k]=dict(code=code,gain=r['length']-cost,seconds=t)
        out.append(row)
    assert len(out)==96
    write(src/'nested.json',out)
    total=sum(x['base'] for x in out)
    for k,m in models.items():
        v=[x['cases'][k] for x in out]
        g=sum(r['gain'] for r in v)
        policy=m['policy']
        print(k,policy if isinstance(policy,str) else 'tree',round(m['train'],2),round(g,2),
              round(100*g/total,5),sum(r['gain']>1.e-7 for r in v),round(sum(r['seconds'] for r in v)*1e3/len(v),2))
if __name__=='__main__':evaluate(Path(sys.argv[1]))