"""Reconstruct independent paired contrasts and selection audits; no new solves."""
from pathlib import Path
import json,math,sys
from collections import defaultdict
import numpy as np
from scipy.stats import wilcoxon
from .experiment import sample,sha
from .search import write,key,TASKS
from postmid.audit import scalar

def read(p):return json.loads(p.read_bytes())
def rows(p):return [json.loads(x) for x in p.read_bytes().splitlines()]

def audit_plan(root,task):
    p=root/task
    plan=read(p/'plan.json')
    meta=read(p/'design.json')
    stages=plan['log']
    total=stages.get('diagnostic',{}).get('calls',0)
    groups={}
    seen=set()
    for stage in ['short','offspring','pilot','selection']:
        if stage not in stages:continue
        a=stages[stage]
        pairs=set()
        vals=defaultdict(list)
        ok=n=0
        if stage!='offspring':
            assert seen.isdisjoint(a['indices'])
            seen.update(a['indices'])
        for x in rows(p/(stage+'.jsonl')):
            k,i=x['candidate'],x['index']
            assert (k,i) not in pairs and i in a['indices']
            pairs.add((k,i))
            r=x['result']
            if task=='cvrp':
                from .routing import cases
                if n==0:dev=cases(task)
                assert abs(scalar(dev[i],r['solution'])-r['length'])<1.e-7
            ok+=r['ok']
            n+=1
            vals[k].append(r['loss'])
        assert n==len(vals)*len(a['indices'])==a['evaluations']
        recalc={k:math.fsum(v) for k,v in vals.items()}
        if stage=='short' and 'offspring' in stages and recalc!=a['totals']:
            assert set(recalc).isdisjoint(stages['offspring']['totals'])
            assert {**recalc,**stages['offspring']['totals']}==a['totals']
        else:
            assert recalc==a['totals']
        groups[stage]=[ok,n]
        total+=n
    assert total==plan['evaluations']<=meta['budget']
    selected=stages['selection']['totals']
    assert min(selected.values())==selected[key(plan['candidate'])]
    return dict(stages=groups,totals=selected,chosen=key(plan['candidate']),
                calls=total,seconds=plan['design_seconds'])

def main(root):
    cfg=read(root/'protocol.json')
    for p,h in cfg['hashes'].items():
        path=Path(p)
        if path==Path('joint/search.py') and (root/'frozen/search.py').exists():
            path=root/'frozen/search.py'
        if path.name=='plan.json':path=root/'cvrp/plan.json'
        assert sha(path)==h,p
    data=rows(root/'evaluation.jsonl')
    cases=sample()
    n=len(cases)
    names=cfg['arms']
    groups={k:[] for k in set(names.values())}
    assert len(data)==len(groups)*n
    for x in sorted(data,key=lambda x:x['index']):
        i,r=x['index'],x['result']
        assert len(groups[x['candidate']])==i
        assert abs(scalar(cases[i],r['solution'])-r['length'])<1e-7
        assert r['ok']==(r['elapsed']<=cfg['seconds'])
        assert 0<=r['both']<=min(r['used'])<=max(r['used'])<=r['started']
        groups[x['candidate']].append(r)
    for items in zip(*groups.values()):
        assert np.ptp([x['initial'] for x in items])<1.e-7
    rng=np.random.default_rng(cfg['bootstrap'])
    idx=(24*rng.integers(2,size=(10000,2,24))+np.arange(24)).reshape(10000,n)
    raw={k:np.array([x['loss'] for x in v]) for k,v in groups.items()}
    totals={}
    for k,v in sorted(groups.items()):
        total=lambda name:sum(r[name] for r in v)
        totals[k]=dict(length=total('length'),loss=raw[k].sum(),ok=total('ok'),it=total('it'),
                       active=np.sum([x['used'] for x in v],axis=0).tolist(),
                       both=total('both'),control_ms=total('control')*1000/n,elapsed=total('elapsed'))
    comparisons={}
    for a,b in cfg['comparisons']:
        y,x=raw[names[a]],raw[names[b]]
        d=np.round(x-y,8)
        effect=lambda x,y:100*(1-y.sum(-1)/x.sum(-1))
        ci=lambda v:np.percentile(v,[2.5,97.5]).tolist()
        ok=np.array([u['ok'] and v['ok'] for u,v in zip(groups[names[a]],groups[names[b]])])
        comparisons[a+' vs '+b]=dict(total=effect(x,y),ci=ci(effect(x[idx],y[idx])),
          mean=np.mean(100*(1-y/x)),mean_ci=ci(np.mean(100*(1-y[idx]/x[idx]),axis=1)),
          wtl=[int((d>0).sum()),int((d==0).sum()),int((d<0).sum())],
          p=float(wilcoxon(d,method='approx').pvalue) if np.any(d) else 1.,
          identical=names[a]==names[b],common=int(sum(ok)),
          common_total=effect(x[ok],y[ok]) if any(ok) else None,
          by_size=[effect(x[m],y[m]) for s in range(60,211,30) for m in [[c['size']==s for c in cases]]])
    prev=0
    for i,t in enumerate(sorted(comparisons.values(),key=lambda x:x['p'])):
        prev=t['holm']=min(1,max(prev,(len(comparisons)-i)*t['p']))
    audit={k:audit_plan(root,k) for k in TASKS}
    write(root/'summary.json',dict(design=audit,totals=totals,comparisons=comparisons))
    print(audit,totals)
    for k,z in comparisons.items():print(k,z['total'],z['ci'],z['wtl'],z['holm'])
if __name__=='__main__':main(Path(sys.argv[1]))
