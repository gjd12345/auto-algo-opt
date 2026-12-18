"""Independent route/ledger reconstruction and paired structured effects."""
from .interaction import sample,signature,read,digest,write
from postmid.audit import scalar
from pathlib import Path
import json,sys,math
import numpy as np
from scipy.stats import wilcoxon

def summarise(x):
    agg=lambda name:sum(r[name] for r in x)
    arrays=lambda name:np.array([r[name] for r in x],int).sum(0).tolist()
    return dict(length=agg('length'),loss=agg('loss'),ok=agg('ok'),it=agg('it'),
                elapsed=agg('elapsed'),opened=arrays('opened'),inserts=arrays('inserts'),
                repair=agg('repair_seconds'),actions=agg('actions'),used=arrays('used'),
                control=agg('control'),explicit=agg('explicit'))

def main(root):
    cfg=read(root/'interaction.protocol.json')
    assert all(digest(Path(p))==h for p,h in cfg['files'].items())
    cases=sample(cfg['generator'],cfg['n'])
    assert list(map(signature,cases))==cfg['case_hashes']
    table={}
    for raw in (root/'interaction.jsonl').read_bytes().splitlines():
        x=json.loads(raw)
        i,r=x['i'],x['r']
        c=cases[i]
        assert abs(scalar(c,r['solution'])-r['length'])<1.e-7
        assert r['ok']==(r['elapsed']<=cfg['seconds'])
        assert (i,x['name']) not in table
        table[i,x['name']]=r
    data={name:[table[i,a[int(c['size']>120)]] for i,c in enumerate(cases)]
          for name,a in cfg['arms'].items()}
    assert len(table)==sum(len(set(v[int(c['size']>120)] for v in cfg['arms'].values())) for c in cases)
    for t in zip(*data.values()):assert np.ptp([r['initial'] for r in t])<1e-7
    totals={name:summarise(x) for name,x in data.items()}
    rng=np.random.default_rng(cfg['bootstrap'])
    n=cfg['n']
    idx=(24*rng.integers(n//24,size=(10000,n//24,24))+np.arange(24)).reshape(10000,n)
    loss=lambda k:np.array([r['loss'] for r in data[k]])
    pair={}
    def compare(k,d,x,keys):
        diff=np.round(d,8)
        gain=d/x*100
        ok=np.array([all(data[t][i]['ok'] for t in keys) for i in range(n)])
        ci=lambda v:np.percentile(v,[2.5,97.5]).tolist()
        ratio=lambda a:100*d[a].sum()/x[a].sum()
        small=np.array([c['size']<=120 for c in cases])
        pair[k]=dict(total=ratio(slice(None)),mean=gain.mean(),
              ci=ci(100*d[idx].sum(1)/x[idx].sum(1)),mean_ci=ci(gain[idx].mean(1)),
              wtl=[int((diff>0).sum()),int((diff==0).sum()),int((diff<0).sum())],
              p=float(wilcoxon(diff,method='approx').pvalue) if np.any(diff) else 1.,
              common=int(sum(ok)),conditional=ratio(ok) if ok.any() else None,
              small=ratio(small),large=ratio(~small),
              strata={str(v):ratio([c[f]==v for c in cases]) for f in ('size','spatial') for v in set(c[f] for c in cases)})
    for a,b in cfg['comparisons']:
        compare(a+' vs '+b,loss(b)-loss(a),loss(b),[a,b])
    contrast=loss('recent')-loss('graph12')-loss('classic')+loss('graph12classic')
    compare('interaction',contrast,loss('classic'),['recent','graph12','classic','graph12classic'])
    h=0.
    for i,t in enumerate(sorted(pair.values(),key=lambda r:r['p'])):
        t['holm']=h=min(1.,max(h,(len(pair)-i)*t['p']))
    result=dict(unique=len(table),ok=sum(t['ok'] for t in table.values()),totals=totals,pair=pair)
    write(root/'interaction.summary.json',result)
    print(len(table),result['ok'])
    for k,v in totals.items():print(k,round(v['length'],2),v['it'],v['opened'],v['inserts'])
    for k,v in pair.items():print(k,round(v['total'],4),v['ci'],v['wtl'],v['holm'],v['small'],v['large'])
if __name__=='__main__':main(Path(sys.argv[1]))
