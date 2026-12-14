"""Compare stop and one-step replacement on the very same operation trace."""
from pathlib import Path
import json,sys
from time import perf_counter
from collections import Counter
from .program import samples,prepare_instance_arrays,scalar,action
from .reserve import lookup
from .search import write

def replay(root):
    folder=root/'span'
    policy=json.loads((folder/'reserve.plan.json').read_bytes())['candidate']['finish']
    plans=policy['plans']
    rows=[]
    for g,i,case,r in samples(root,'eval'):
        arr=prepare_instance_arrays(case)
        if not rows:
            for a in '8TLRBD':action(r['solution'],arr,a)
        cache={}
        for ms in (3,6,10,13,16,21):
            t=0.
            steps=''
            paths=r['solution']
            cost=r['length']
            budget=ms/1000.-.0004
            choices=[int(a) for a in plans if int(a)/1000.<=budget]
            node=plans[str(max(choices))] if choices else None
            def run(a):
                sig=(tuple(tuple(x) for x in paths),a)
                if sig not in cache:
                    start=perf_counter()
                    new,gain=action(paths,arr,a)
                    dt=perf_counter()-start
                    assert abs(scalar(case,new)+gain-cost)<1.e-7
                    cache[sig]=new,gain,dt
                return cache[sig]
            while node and node['op'] and t+node['required']<=budget:
                a=node['op']
                new,gain,dt=run(a)
                if gain>1.e-7:paths,cost=new,cost-gain
                t+=dt
                steps+=a
                node=node['branches'][int(gain>1.e-7)]
            extra=delay=0.
            fallback=''
            if node is None or node['op']:
                fallback=lookup(policy['reserve'],steps,case['size'],budget-t)
                if fallback:
                    _,extra,delay=run(fallback)
            rows.append(dict(i=i,ms=ms,steps=steps,base=r['length'],gain=r['length']-cost,seconds=t,
                             fallback=fallback,extra=extra,delay=delay))
    write(folder/'fallback.json',rows)
    for ms in sorted(set(x['ms'] for x in rows)):
        z=[x for x in rows if x['ms']==ms]
        print(ms,Counter(x['fallback'] for x in z),round(sum(x['gain'] for x in z),2),
              round(sum(x['extra'] for x in z),2),sum(x['extra']>1.e-7 for x in z),
              sum(x['seconds']>ms/1000. for x in z),sum(x['seconds']+x['delay']>ms/1000. for x in z))
if __name__=='__main__':replay(Path(sys.argv[1]))