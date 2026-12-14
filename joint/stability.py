"""Selection sensitivity on development records alone. No changes to deployments."""
import sys,json
from pathlib import Path
import numpy as np
from .search import write
def analyse(root):
    data={}
    for stage in ('short','offspring','pilot','selection'):
        block={}
        for line in (root/(stage+'.jsonl')).read_bytes().splitlines():
            x=json.loads(line)
            block.setdefault(x['candidate'],{})[x['index']]=x['result']['loss']
        data[stage]=block
    data['short'].update(data.pop('offspring'))
    def matrix(stage,labels):
        return np.array([[data[stage][k][i] for i in sorted(data[stage][k])] for k in labels])
    keys=sorted(data['selection'])
    a=matrix('selection',keys)
    rng=np.random.default_rng(92118)
    n=a.shape[1]
    indices=rng.integers(n,size=(10000,n))
    scores=a[:,indices].sum(2)
    def wins(x):
        return dict(zip(keys,np.bincount(x.argmin(0),minlength=len(keys)).tolist()))
    best=a.sum(1).argmin()
    base=keys.index('strong/recent')
    d=a[base]-a[best]
    output=dict(seed=92118,resamples=10000,wins=wins(scores),loo=wins(a.sum(1)[:,None]-a),
                delta=d.tolist(),paired_gain=float(d.sum()),largest=float(d.max()),
                vs_human_share=float(np.mean(scores[best]<scores[base])))
    for earlier,later in [('short','pilot'),('pilot','selection')]:
        labels=sorted(data[later])
        x,y=[matrix(stage,labels).sum(1) for stage in (earlier,later)]
        output[earlier]=dict(pool=len(labels),earlier=labels[x.argmin()],later=labels[y.argmin()],
                             regret=float(y[x.argmin()]-y.min()),
                             rank=int((x<x[y.argmin()]).sum()+1))
    return output
if __name__=='__main__':
    root=Path(sys.argv[1])
    out=analyse(root/'cvrp')
    write(root/'stability.json',out)
    print(out)
