import json,sys,sqlite3
from pathlib import Path
import numpy as np
from scipy.stats import wilcoxon
def compare(x,y):
    a,b=np.array(x,float),np.array(y,float)
    if not len(a):return None
    ids=np.random.default_rng(1187).integers(len(a),size=(10000,len(a)))
    gain=100*(1-b/a)
    diff=np.round(a-b,8)
    ci=lambda z:np.percentile(z,[2.5,97.5]).tolist()
    return dict(n=len(a),total=100*(1-b.sum()/a.sum()),mean=gain.mean(),mean_ci=ci(gain[ids].mean(1)),
        total_ci=ci(100*(1-b[ids].sum(1)/a[ids].sum(1))),
        p=float(wilcoxon(diff,method='approx').pvalue) if np.any(diff) else 1.,
        wins=int((diff>0).sum()),ties=int((diff==0).sum()))
def holm(rows):
    last=0
    for i,r in enumerate(sorted(rows,key=lambda d:d['p'])):
        last=r['holm']=min(1.,max(last,(len(rows)-i)*r['p']))
def main(root):
    raw=[json.loads(x) for x in (root/'raw.jsonl').read_bytes().splitlines()]
    assert len(raw)==1200==len(set((x['sec'],x['name'],x['i']) for x in raw))
    res={}
    for s in [.25,.1]:
        z={k:sorted([x for x in raw if x['name']==k and x['sec']==s],key=lambda x:x['i']) for k in set(x['name'] for x in raw)}
        assert all([x['i'] for x in r]==list(range(24)) for r in z.values())
        def arr(k,val='loss'):return np.array([x[val] for x in z[k]])
        methods={}
        for k in sorted(z):
            methods[k]=dict(**{q:float(arr(k,q).sum()) for q in ['loss','strict','length','elapsed','checkpoint','sanitized']},
                vs_classic=compare(arr('classic'),arr(k)),it=sum(sum(t['it'] for t in x['records']) for x in z[k]))
        paired={}
        for i in '012':
            for b in 'BCD':
                ref=b+i
                e='E'+i
                mask=arr(ref,'strict')&arr(e,'strict')
                paired[ref]=dict(all=compare(arr(ref),arr(e)),common=compare(arr(ref)[mask],arr(e)[mask]))
        holm([r['all'] for r in paired.values()])
        res[str(s)]=dict(methods=methods,paired=paired)
        print(s,[(k,round(v['loss'],2),int(v['strict'])) for k,v in methods.items()])
        print([(k,round(r['all']['total'],3),round(r['all']['holm'],4)) for k,r in paired.items()])
    runs=[]
    for path in sorted((root.parent/'matched').glob('*/winner.json')):
        x=json.loads(path.read_bytes())
        del x['program']
        calls=[json.loads(t) for t, in sqlite3.connect(path.parent/'calls.db').execute('select status from requests')]
        assert len(calls)==x['n'] and all(c['usage']['status']==200 for c in calls)
        rows=[json.loads(t) for t in (path.parent/'scores.jsonl').read_bytes().splitlines()]
        runs.append(dict(**x,tokens=[sum(c['usage'].get(key,0) for c in calls) for key in ['input_tokens','output_tokens']],
            solves=sum(len(r['rows']) for r in rows),path=[r['m'] for r in rows],source=[r['source'] for r in rows]))
    res['runs']=runs
    with (root/'summary.json').open('x') as f:json.dump(res,f,indent=1)
if __name__=='__main__':main(Path(sys.argv[1]))
