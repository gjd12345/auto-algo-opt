"""Descriptive post hoc comparison and budget curves from archived observations."""
from .stats import compare
from pathlib import Path
import json,numpy as np,sys
def curves(w):
    z=[json.loads(l) for l in (w/'third.jsonl').read_bytes().splitlines()]
    a=lambda k:[x['loss'] for x in z if x['name']==k]
    b=compare(a('classic'),a('phase'))
    out={}
    data=json.loads((w.parent/'results/cvrp1/replay.json').read_bytes())['trials']
    for k in ('critical','grid','random'):
        for mode in ('restart','shrink','math','guard'):
            trials=[r for r in data if r['method']==k and r['mode']==mode]
            out[k+'-'+mode]=[np.mean([min(u['loss'] for u in r['log'][:t]) for r in trials]) for t in range(1,10)]
    return dict(descriptive=b,budget_curve=out)
if __name__=='__main__':
    root=Path(sys.argv[1])
    result=curves(root)
    if (root/'extra_stats.json').exists():assert json.loads((root/'extra_stats.json').read_bytes())==result
    else:
        with (root/'extra_stats.json').open('x') as f:json.dump(result,f)
