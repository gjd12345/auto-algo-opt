from .heritage import *
from scipy.stats import wilcoxon
def summarize(rows):
    val=lambda key:np.array([x[key] for x in rows],float)
    c=val('cost').sum(0)
    n=val('calls').sum(0)
    t=val('elapsed').sum()
    im=np.array([x['events'][0][2]-x['length'] for x in rows])
    return dict(n=len(rows),length=val('length').sum(),loss=val('loss').sum(),strict=int(val('ok').sum()),
       feasible=len(rows),time=t,iterations=int(val('it').sum()),speed=val('it').sum()/t,
       ruin_us=1e6*c[0]/n[0],insert_us=1e6*c[1]/n[1],score_ms=1000*c.sum()/len(rows),
       overhead_ms=1000*val('control').mean(),round_ms=1000*t/val('it').sum(),
       gain_per_s=im.sum()/t,improvements=sum(len(x['events'])-1 for x in rows),gain=im.sum(),
       found_ms=float(np.median([x['events'][-1][1]*1000 for x in rows])),
       math_fraction=1-val('count')[:,0].sum()/val('count').sum())
def compare(base,alt,idx):
    x=np.asarray(base);y=np.asarray(alt)
    gain=100*(1-y/x)
    d=np.round(x-y,8)
    ci=lambda v:np.percentile(v,[2.5,97.5]).tolist()
    return dict(total=100*(1-y.sum()/x.sum()),mean=gain.mean(),mean_ci=ci(gain[idx].mean(1)),
      total_ci=ci(100*(1-y[idx].sum(1)/x[idx].sum(1))),
      p=float(wilcoxon(d,method='approx').pvalue) if np.any(d) else 1.,
      wtl=[int((d>0).sum()),int((d==0).sum()),int((d<0).sum())])
def analyse():
    e=Y/'evidence'
    cfg=read(e/'protocol.json')
    for p,v in cfg['files'].items():assert sha(Path(p))==v
    raw=rows(e/'formal.jsonl')
    results={}
    for s in cfg['seeds']:
        n=312 if s==cfg['seeds'][0] else 24
        data={k:sorted([x for x in raw if x['seed']==s and x['name']==k],key=lambda x:x['i']) for k in cfg['arms']}
        assert all([x['i'] for x in v]==list(range(n)) for v in data.values())
        rng=np.random.default_rng(50173)
        idx=(rng.integers(n//24,size=(10000,n//24,24))*24+np.arange(24)).reshape(10000,n) if n>24 else rng.integers(n,size=(10000,n))
        totals={k:summarize(v) for k,v in data.items()}
        loss=lambda k:np.array([x['loss'] for x in data[k]])
        levels={field:sorted(set(x[field] for x in data['classic'])) for field in ['size','style']}
        pairs={}
        for a,b in cfg['comparisons']:
            x,y=loss(b),loss(a)
            t=compare(x,y,idx)
            valid=[u['ok'] and v['ok'] for u,v in zip(data[a],data[b])]
            t['common']=[sum(valid),x[valid].sum(),y[valid].sum()]
            t['strata']={}
            for field,groups in levels.items():
                for group in groups:
                    mask=[r[field]==group for r in data[b]]
                    t['strata'][str(group)]=100*(1-y[mask].sum()/x[mask].sum())
            pairs[a+'-'+b]=t
        h=0
        for j,t in enumerate(sorted(pairs.values(),key=lambda x:x['p'])):
            h=t['holm']=min(1,max(h,t['p']*(len(pairs)-j)))
        results[s]=dict(summary=totals,pairs=pairs)
    save('statistics.json',results)
    for s,z in results.items():print(s,[(k,round(v['total'],4),v['wtl'],v['total_ci'],v['holm']) for k,v in z['pairs'].items()])
if __name__=='__main__':analyse()
