"""A single improving fallback at an otherwise unaffordable node."""
from pathlib import Path
import json,sys
from math import fsum
from .search import write
from .program import available

def learn(source):
    rows=list(map(json.loads,(source/'training.jsonl').read_bytes().splitlines()))
    plan=json.loads((source/'pathwise.plan.json').read_bytes())
    policy=plan['candidate']['finish']
    alphabet=''.join(policy['limits'])
    table={}
    sizes=sorted(set(r['n'] for r in rows))
    prefixes={p[:-1] for p in rows[0]['steps']}
    for prefix in sorted(prefixes):
        # All alternative actions are evaluated in advance on the same training states.
        opts=[]
        for a in available(prefix,alphabet):
            p=prefix+a
            val=fsum(r['steps'][p]['gain'] for r in rows)
            if val<=1.e-7:continue
            costs=[max(r['steps'][p]['elapsed'] for r in rows if r['n']==n) for n in sizes]
            opts.append(dict(op=a,utility=val,limits=costs))
        table[prefix]=sorted(opts,key=lambda r:-r['utility'])
    policy['reserve']=dict(sizes=sizes,table=table)
    plan['candidate']['policy']='reserve'
    write(source/'reserve.plan.json',plan)

def lookup(reserve,code,size,remaining):
    ix=next((i for i,v in enumerate(reserve['sizes']) if v>=size),None)
    if ix is None:return ''
    return next((v['op'] for v in reserve['table'].get(code,[]) if v['limits'][ix]<=remaining),'')
if __name__=='__main__':learn(Path(sys.argv[1]))