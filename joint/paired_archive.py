"""Common-state archive transfer with shared evaluation of identical prefix states."""
from pathlib import Path
from time import perf_counter
import json,sys
from collections import Counter
import numpy as np
from .program import action,scalar,prepare_instance_arrays,sample
from .complexity import as_tree
from .search import write
from . import residual

def run(root):
    src=root.parent/'scoring-study/evidence/formal.jsonl'
    folder=root/'residual'
    folder.mkdir()
    models={'old':'4TLC','complete':'4TLR','fixed':'4TLR','only':'R','simple':'4T'}
    write(folder/'design.json',dict(models=models,gate=['old','complete'],seed=301252,gen=9350701,
              primary='complete vs old final road length',bootstrap=90371,source=str(src),n=312))
    cases=sample(9350701,312)
    rows=[]
    with (folder/'paired.jsonl').open('x') as f:
        for r in map(json.loads,src.read_bytes().splitlines()):
            if r['name']!='recent' or r['seed']!=301252:continue
            i=r['i']
            case=cases[i]
            d=prepare_instance_arrays(case)
            paths=r['routes']
            assert abs(scalar(case,paths)-r['length'])<1.e-7
            if not rows:
                for a in '4TLCR':action(paths,d,a)
            entry=dict(i=i,n=case['size'],base=r['length'],seconds=r['elapsed'],results={})
            cache={}
            for mode,seq in models.items():
                p=as_tree(seq,mode in ['old','complete'])
                cost=r['length']
                z=paths
                code=''
                t=0.
                kind=''
                by={}
                while p['op']:
                    a=p['op']
                    sig=(tuple(tuple(h) for h in z),a)
                    if sig not in cache:
                        start=perf_counter()
                        if a=='R':
                            nxt,gain,label=residual.improve(z,*d)
                        else:
                            nxt,gain=action(z,d,a)
                            label=''
                        elapsed=perf_counter()-start
                        assert abs(scalar(case,nxt)-cost+gain)<1.e-7
                        cache[sig]=nxt,gain,elapsed,label
                    nxt,gain,elapsed,label=cache[sig]
                    code+=a
                    t+=elapsed
                    kind=label or kind
                    by[a]=gain
                    if gain>1.e-7:z,cost=nxt,cost-gain
                    p=p['branches'][int(gain>1.e-7)]
                entry['results'][mode]=dict(code=code,gain=r['length']-cost,time=t,kind=kind,changes=by)
            rows.append(entry)
            f.write(json.dumps(entry)+'\n')
    assert sorted(r['i'] for r in rows)==list(range(312))
    rows.sort(key=lambda r:r['i'])
    rng=np.random.default_rng(90371)
    idx=(24*rng.integers(13,size=(10000,13,24))+np.arange(24)).reshape(10000,312)
    base=np.array([r['base'] for r in rows])
    data={m:np.array([r['results'][m]['gain'] for r in rows]) for m in models}
    out={}
    def add(k,x,d):
        out[k]=dict(gain=d.sum(),pct=100*d.sum()/x.sum(),ci=np.percentile(100*d[idx].sum(1)/x[idx].sum(1),[2.5,97.5]).tolist(),
               wtl=[int(sum(d>1.e-7)),int(sum(abs(d)<=1.e-7)),int(sum(d< -1.e-7))])
    for k in models:
        add(k,base,data[k])
        g=[r['results'][k] for r in rows]
        out[k].update(mean_ms=np.mean([x['time'] for x in g])*1000,
            beyond=sum(x['time']+r['seconds']>.25 for x,r in zip(g,rows)),moves=dict(Counter(x['kind'] for x in g)))
    for ref in ['old','fixed','simple','only']:
        add('vs_'+ref,base-data[ref],data['complete']-data[ref])
    write(folder/'summary.json',out)
    for k,s in out.items():print(k,round(s['pct'],5),np.round(s['ci'],5),s['wtl'],round(s.get('mean_ms',0),2),s.get('beyond'),s.get('moves'))
if __name__=='__main__':run(Path(sys.argv[1]))