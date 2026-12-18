"""Replay feedback policies on earlier independent batches, preserving their time slack."""
from pathlib import Path
from time import perf_counter
import sys,json
from collections import Counter
from .program import action,samples,prepare_instance_arrays,scalar,sample
from .search import write

def batches(root):
    for file,gen,n in [('probe/timed',9350711,24),('geometry/timed',9350712,24),
                       ('race/pilot',9350713,24),('race/select',9350714,48)]:
        cases=sample(gen,n)
        for row in map(json.loads,(root/'data'/(file+'.jsonl')).read_bytes().splitlines()):
            if row['name']=='strong/recent':
                yield gen,row['i'],cases[row['i']],row['r']

def run(root):
    src=root/'cycles'
    log=json.loads((src/'selection.json').read_bytes())
    plans=json.loads((src/'selected.plan.json').read_bytes())['candidate']['finish']
    rows=[]
    for g,i,c,r in batches(root):
        arrays=prepare_instance_arrays(c)
        if not rows:
            for a in '8TLC':action(r['solution'],arrays,a)
        base=r['length']
        row=dict(g=g,i=i,n=c['size'],base=base,room=.25-r['elapsed'],results={})
        cache={}
        def compute(tree):
            code=''
            p=r['solution']
            cost=base
            seconds=0.
            while tree['op']:
                a=tree['op']
                code+=a
                key=(tuple(tuple(x) for x in p),a)
                if key not in cache:
                    start=perf_counter()
                    z,gain=action(p,arrays,a)
                    dt=perf_counter()-start
                    assert abs(scalar(c,z)+gain-cost)<1.e-7
                    cache[key]=z,gain,dt
                z,gain,dt=cache[key]
                if gain>1.e-7:p,cost=z,cost-gain
                seconds+=dt
                tree=tree['branches'][int(gain>1.e-7)]
            return dict(code=code,gain=base-cost,time=seconds)
        for ms in ['8','12','15','20']:
            for k,tree in log[ms]['models'].items():row['results'][ms+k]=compute(tree)
        available=[int(k) for k in plans['plans'] if int(k)/1000+.0004<=row['room']]
        ms=str(max(available)) if available else '0'
        row['budget']=ms
        for k in ('fixed','gate','free'):
            row['results'][k]=compute(log[ms]['models'][k] if available else {'op':''})
        row['results']['selected']=row['results'][log[ms]['selected']] if available else row['results']['fixed']
        rows.append(row)
    assert len(rows)==120
    write(src/'transfer.json',rows)
    print(Counter(r['budget'] for r in rows))
    for k in rows[0]['results']:
        gains=[x['results'][k]['gain'] for x in rows]
        t=[x['results'][k]['time'] for x in rows]
        print(k,round(100*sum(gains)/sum(r['base'] for r in rows),5),sum(g>1.e-7 for g in gains),
              round(sum(t)/len(t)*1.e3,3),sum(dt>r['room'] for dt,r in zip(t,rows)))
if __name__=='__main__':run(Path(sys.argv[1]))