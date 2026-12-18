"""One main run per fresh case. Apply competing finishers independently to that exact state."""
from time import perf_counter
from pathlib import Path
import random,json,sys
import numpy as np
from .program import warm,sample,scalar,prepare_instance_arrays
from .search import write
from .discover import routing,make
from .finish import apply

def run(root,dest,repeat=False):
    dest.mkdir()
    get=lambda f:json.loads((root/f).read_bytes())['candidate']['finish']
    elastic=get('elastic/winner.plan.json')
    bounded=get('auto/pathwise.plan.json')
    # Same outer prefix, fixed terminal priority. No access to future outcomes.
    def pin(node):
        y=dict(node,order='short')
        if 'branches' in y:y['branches']=[pin(x) for x in y['branches']]
        return y
    pinned=dict(elastic,elastic={k:pin(t) for k,t in elastic['elastic'].items()})
    baseline=dict(largest=210,frontier=[dict(required=.012,steps='8TL')])
    candidates=dict(learned=elastic,short=pinned,previous=bounded,fixed=baseline)
    base=dict(make('recent'),compiled=True)
    proto=dict(generator=9350723,n=24,seed=91118,order=123411,seconds=.25,rounds=1000,main=base,
               candidates=candidates,primary='learned - previous on common main output',calls=0)
    if repeat:
        from copy import deepcopy
        learned=get('iterative/pathwise.plan.json')
        once=deepcopy(learned)
        def prune(n):
            if n['op']=='G':n['branches']=[dict(op=''),dict(op='')]
            elif n['op']:
                for child in n['branches']:prune(child)
        for node in once['plans'].values():prune(node)
        candidates=dict(repeat=learned,once=once,previous=bounded)
        proto.update(generator=9350724,n=48,order=56019,seed=98146,candidates=candidates,
                     primary='repeat vs once: same main path, terminal state and time allowance; all late returns penalized')
    write(dest/'protocol.json',proto)
    cases=sample(proto['generator'],proto['n'])
    routing.warm('cvrp')
    warm(routing.cases('cvrp')[0])
    rng=random.Random(proto['order'])
    ids=list(range(len(cases)))
    rng.shuffle(ids)
    rows=[]
    with (dest/'pairs.jsonl').open('x') as f:
        for i in ids:
            c=cases[i]
            arrays=prepare_instance_arrays(c)
            r=routing.solve('cvrp',base,c,proto['seed'],proto['seconds'],proto['rounds'])
            assert abs(scalar(c,r['solution'])-r['length'])<1.e-7
            entries={}
            order=list(candidates)
            rng.shuffle(order)
            remaining=proto['seconds']-r['elapsed']
            for k in order:
                start=perf_counter()
                z,cost,stats=apply(candidates[k],r['solution'],r['length'],*arrays,start+remaining)
                t=perf_counter()-start
                assert abs(scalar(c,z)-cost)<1.e-7
                ok=t<=remaining
                loss=cost if ok else 1+2*c['size']*float(arrays[0].max())
                entries[k]=dict(time=t,length=cost,ok=ok,loss=loss,details=stats,paths=z)
            x=dict(i=i,base=r,results=entries)
            f.write(json.dumps(x)+'\n')
            rows.append(x)
    initial=sum(x['base']['length'] for x in rows)
    print('base',initial,sum(x['base']['ok'] for x in rows))
    output={}
    for k in candidates:
        vals=[x['results'][k] for x in rows]
        d=np.array([x['results']['previous']['length']-x['results'][k]['length'] for x in rows])
        v=dict(length=sum(x['length'] for x in vals),loss=sum(x['loss'] for x in vals),
               ok=sum(x['ok'] for x in vals),time=sum(x['time'] for x in vals),improve=sum(x['details']['gain']>1.e-7 for x in vals),
               wtl=[int(sum(d>1.e-7)),int(sum(abs(d)<=1.e-7)),int(sum(d< -1.e-7))])
        v['pct']=100*(1-v['length']/initial)
        output[k]=v
        print(k,v)
    write(dest/'summary.json',output)
if __name__=='__main__':run(Path(sys.argv[1]),Path(sys.argv[2]),'--repeat' in sys.argv[3:])