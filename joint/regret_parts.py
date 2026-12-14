"""Separate shortlist loss from within-list selection using held-out paired totals."""
import json,sys
from pathlib import Path
import numpy as np
from .crossfit import design
from .search import write

def decompose(root):
    src=root/'data/coupled'
    names=[c['policy'] for c in json.loads((src/'protocol.json').read_bytes())['candidates'][:6]]
    t=np.full((48,6),np.nan)
    for x in map(json.loads,(src/'paired.jsonl').read_bytes().splitlines()):
        k=x['name'].split('/')[-1]
        if k in names:t[x['i'],names.index(k)]=x['r']['loss']
    assert np.isfinite(t).all()
    rows=json.loads((root/'extension/duel.json').read_bytes())
    sums={}
    for r in rows:
        if r['rule']!='penalized':continue
        f,m=r['fold'],r['method']
        a=t[(1-f)*24:(2-f)*24].sum(0)
        j=names.index(r['winner'])
        assert abs(a[j]-r['loss'])<1e-7
        counts=np.bincount([k for i,k in r['pairs']],minlength=6)
        if m=='sequential':ids=[j%2,j%2+2,j%2+4]
        else:ids=np.flatnonzero(counts>6)
        assert j in ids
        best=min(a[ids])
        sums.setdefault(m,np.zeros(4))
        sums[m]+=[a[0],a[0]-a.min(),best-a.min(),a[j]-best]
    out={}
    for m,(base,room,screen,rank) in sums.items():
        out[m]=dict(zip(['available','screen','rank','net'],100*np.array([room,screen,rank,room-screen-rank])/base))
        print(m,*[round(v,5) for v in out[m].values()])
    return out
if __name__=='__main__':
    p=Path(sys.argv[1])
    write(p/'extension/parts.json',decompose(p))