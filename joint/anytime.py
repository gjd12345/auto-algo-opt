"""Two complementary clocks on stored feasible-incumbent histories."""
from pathlib import Path
import json,sys
import numpy as np
from .search import write,key
from .sample import sample
from postmid.audit import scalar

def analyse(src):
    p=json.loads((src/'protocol.json').read_bytes())
    cases=sample(p['generator'],p['n'])
    data={}
    for row in map(json.loads,(src/'paired.jsonl').read_bytes().splitlines()):
        i=row['i']
        r=row['r']
        assert (i,row['name']) not in data and r['ok'] and abs(scalar(cases[i],r['solution'])-r['length'])<1e-7
        data[i,row['name']]=r
    runs=[[data[i,key(c)] for i in range(p['n'])] for c in p['candidates']]
    assert all(np.ptp([r['initial'] for r in a])<1e-7 for a in zip(*runs))
    n=p['n']
    idx=24*np.random.default_rng(p['bootstrap_seed']).integers(n//24,size=(10000,n//24,24))+np.arange(24)
    idx=idx.reshape(10000,n)
    def report(a):
        b=a[0]
        out=[]
        for x in a[1:]:
            ok=np.isfinite(b+x)
            d=b[ok]-x[ok]
            val=dict(n=int(ok.sum()),gain=100*d.sum()/b[ok].sum() if ok.any() else None,
                     wtl=[int(sum(d>1e-7)),int(sum(abs(d)<=1e-7)),int(sum(d< -1e-7))])
            if ok.all():
                val.update(ci=np.percentile(100*d[idx].sum(1)/b[idx].sum(1),[2.5,97.5]).tolist(),
                           mean=100*(d/b).mean())
            out.append(val)
        return out
    answer={}
    for col,limits in enumerate([[1,2,3,6,12,24,48],[.025,.05,.075,.10,.15,.20,.225,.25]]):
        for t in limits:
            def at(r):
                if col==0 and r['it']<t:return np.nan
                return min((e[2] for e in r['events'] if e[col]<=t),default=np.nan)
            v=np.array([[at(r) for r in arm] for arm in runs])
            answer[str(t)]=report(v)
    answer['final']=report(np.array([[r['length'] for r in arm] for arm in runs]))
    for t,vals in answer.items():print(t,[(z['n'],round(z['gain'],3) if z['gain'] is not None else None) for z in vals])
    print(answer['final'])
    return answer
if __name__=='__main__':write(Path(sys.argv[2]),analyse(Path(sys.argv[1])))