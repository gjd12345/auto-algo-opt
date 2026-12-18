"""Independent reconstruction and ratio decomposition with hard timeout losses."""
import sys,json
from pathlib import Path
import numpy as np
from postmid.audit import scalar
from .sample import sample
from .search import key,write

def measure(root):
    cfg=json.loads((root/'protocol.json').read_bytes())
    n=cfg['n']
    cases=sample(cfg['generator'],n)
    table={}
    for x in map(json.loads,(root/'paired.jsonl').read_bytes().splitlines()):
        i=x['i']
        r=x['r']
        assert (i,x['name']) not in table
        assert abs(scalar(cases[i],r['solution'])-r['length'])<1e-7
        assert r['ok']==(r['elapsed']<=cfg['seconds'])
        table[i,x['name']]=r
    rows=[[table[i,key(c)] for i in range(n)] for c in cfg['candidates']]
    assert all(np.ptp([r['initial'] for r in y])<1.e-7 for y in zip(*rows))
    idx=(24*np.random.default_rng(cfg['bootstrap_seed']).integers(n//24,size=(10000,n//24,24))+np.arange(24)).reshape(10000,n)
    result={}
    def compare(label,a,b,ok):
        d=a-b
        g=lambda j:float(100*d[j].sum()/a[j].sum())
        s=dict(net=float(d.sum()),pct=g(slice(None)),mean=float(100*np.mean(d/a)),
               ci=np.percentile(100*d[idx].sum(1)/a[idx].sum(1),[2.5,97.5]).tolist(),
               wtl=[int(sum(d>1.e-7)),int(sum(abs(d)<=1.e-7)),int(sum(d< -1.e-7))],
               common=int(ok.sum()),conditional=g(ok) if ok.any() else None)
        result[label]=s
        print(label,round(s['pct'],4),np.round(s['ci'],4),s['wtl'],s['common'],s['conditional'])
    loss=lambda j:np.array([r['loss'] for r in rows[j]])
    ok=lambda j:np.array([r['ok'] for r in rows[j]])
    for j in range(1,len(rows)):
        compare(cfg['candidates'][j]['policy'],loss(0),loss(j),ok(0)&ok(j))
    if len(rows)>2:compare('terminal_vs_longer',loss(2),loss(1),ok(1)&ok(2))
    before=np.array([r['final']['before'] for r in rows[1]])
    after=np.array([r['length'] for r in rows[1]])
    compare('same_prefix_unpenalized',before,after,ok(1))
    return result
if __name__=='__main__':write(Path(sys.argv[2]),measure(Path(sys.argv[1])))