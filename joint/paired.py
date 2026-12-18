"""Paired, size-blocked selection and budgeted counterfactual replay."""
from pathlib import Path
import json
import numpy as np
from .search import write

def estimate(lengths,sizes,ref):
    """Rows = independent matched cases, not repeats. Lower loss is better."""
    x=np.asarray(lengths,float)
    y=x[:,ref,None]-x
    n=len(x)
    scale=np.unique(sizes)
    if any(np.sum(sizes==s)<2 for s in scale):
        raise ValueError('at least two cases per size')
    variance=sum(len(a)*np.var(a,axis=0,ddof=1) for s in scale for a in [y[sizes==s]])/n**2
    gain=y.mean(axis=0)
    tau=max(0.,float(np.mean(np.delete(gain*gain-variance,ref))))
    empirical=gain*tau/np.maximum(1e-30,tau+variance)
    se=np.sqrt(variance)
    return dict(gain=gain,se=se,shrunk=empirical,penalized=gain-se)

def decide(scores,ref):
    def pick(v):
        return int(np.argmax(v)) if v.max()>0 else ref
    return {k:pick(scores[k]) for k in ['gain','shrunk','penalized']}

def replay(data):
    # Historical 13 balanced 24-case blocks. Each design sees 144 case-solves.
    raw=[json.loads(x) for x in data.read_bytes().splitlines()]
    names=['recent','classic','math','early','probe','history']
    mat=np.array([[r['loss'] for r in sorted(raw,key=lambda z:z['i'])
                   if r['seed']==301252 and r['name']==name] for name in names]).T
    assert mat.shape==(312,6)
    sizes=np.repeat(np.arange(60,211,30),4)
    detail=[]
    for b in range(13):
        a=mat[24*b:24*(b+1)]
        left=np.delete(mat,np.arange(24*b,24*b+24),axis=0)
        decisions=decide(estimate(a,sizes,0),0)
        for method,w in decisions.items():
            detail.append(dict(block=b,rule=method,winner=names[w],
               improvement=100*(1-left[:,w].sum()/left[:,0].sum())))
        for method in ['gain','shrunk','penalized']:
            pair=[]
            value=0.
            for mask in [sizes<=120,sizes>120]:
                s=estimate(a[mask],sizes[mask],0)
                j=decide(s,0)[method]
                pair.append(names[j])
                value+=left[np.tile(mask,12),j].sum()
            detail.append(dict(block=b,rule='split_'+method,winner=pair,
                          improvement=100*(1-value/left[:,0].sum())))
    stats={}
    for rule in sorted(set(x['rule'] for x in detail)):
        v=[x for x in detail if x['rule']==rule]
        stats[rule]=dict(avg=np.mean([x['improvement'] for x in v]),
                         keep=sum(x['winner'] in ('recent',['recent','recent']) for x in v))
    return dict(detail=detail,stats=stats)

if __name__=='__main__':
    import sys
    result=replay(Path(sys.argv[1]))
    write(Path(sys.argv[2]),result)
    print(result['stats'])
