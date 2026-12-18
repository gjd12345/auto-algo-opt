"""Descriptive diagnostic summaries; never used in policy selection."""
from .analyse import summarize,compare,rows,Y,save,np,read,norm,math
from scipy.stats import spearmanr
from collections import defaultdict
root=Y/'evidence'
def describe():
    result={}
    for experiment in ['rounds','timing','cross','selection']:
        lines=rows(root/(experiment+'.jsonl'))
        groups=defaultdict(list)
        for x in lines:groups[str(x['sec'])+'_'+x['name']].append(x)
        out={}
        for k,g in groups.items():
            z=summarize(g)
            ref=groups[k.split('_')[0]+'_classic']
            assert [x['i'] for x in ref]==[x['i'] for x in g]
            z['improvement']=100*(1-z['loss']/sum(x['loss'] for x in ref))
            if experiment=='rounds':
                z['stage']=[]
                for a,b in [(0,18),(18,48),(48,72)]:
                    gain=dt=n=0
                    for x in g:
                        tr=x['trace']
                        gain+=tr[a][2]-(tr[b][2] if b<72 else x['length'])
                        dt+=(tr[b][1] if b<72 else x['elapsed'])-tr[a][1]
                        n+=sum(a<j<=b for j,t,v in x['events'])
                    z['stage'].append([gain,n,dt,gain/dt])
            out[k]=z
        if experiment=='rounds':
            assert all(x['routes']==y['routes'] for x,y in zip(groups['None_math'],groups['None_fast']))
        result[experiment]=out
    pulses=rows(root/'pulse.jsonl')
    result['pulse']={}
    for i in (0,18,48):
        p=[r for r in pulses if r['start']==i]
        y=np.array([r['end'] for r in p])
        result['pulse'][i]=dict(now=sum(x['immediately'] for x in p),end=y.sum(),
            wtl=[int((y>1e-8).sum()),int((abs(y)<=1e-8).sum()),int((y< -1e-8).sum())],
            tv=np.mean([r['tv'] for r in p]),spearman={k:float(spearmanr([r[k] for r in p],y).statistic)
            for k in ['detour','shell','slack','tv','lag'] if len(set(r[k] for r in p))>1})
    save('mechanisms.json',result)
def extra():
    cfg=read(root/'protocol.json')
    data=rows(root/'formal.jsonl')
    seeds=cfg['seeds']
    index={(x['seed'],x['name'],x['i']):x for x in data}
    A=lambda s,k,key='loss':np.array([index[s,k,i][key] for i in range(312 if s==seeds[0] else 24)])
    r={}
    for k in cfg['arms'][1:]:
        x=A(seeds[0],'classic')
        y=A(seeds[0],k)
        same=A(seeds[0],'classic','ok')&A(seeds[0],k,'ok')
        q=np.random.default_rng(50173)
        idx=(q.integers(13,size=(10000,13,24))*24+np.arange(24)).reshape(10000,312)
        stats=compare(x,y,idx)
        stats['common_gain']=100*(1-y[same].sum()/x[same].sum())
        stats['raw_gain']=100*(1-A(seeds[0],k,'length').sum()/A(seeds[0],'classic','length').sum())
        z=np.array([100*(A(s,'classic')[:24]-A(s,k)[:24])/x[:24].mean() for s in seeds])
        stats['block_total']=[100*(1-A(s,k)[:24].sum()/A(s,'classic')[:24].sum()) for s in seeds]
        stats['positive_all']=int((z>1e-8).all(axis=0).sum())
        stats['negative_all']=int((z< -1e-8).all(axis=0).sum())
        within=z.var(axis=0,ddof=1).mean()
        between=max(0,z.mean(axis=0).var(ddof=1)-within/3)
        stats['variance']=[between,within]
        stats['sensitivity']={i:[math.ceil((norm.ppf(.975)+norm.ppf(.8))**2*(between+within/i)/d**2)
                             for d in [.1,.15,.2]] for i in [1,2,3]}
        r[k]=stats
    save('extra.json',r)
if __name__=='__main__':
    import sys
    (extra if 'formal' in sys.argv else describe)()
