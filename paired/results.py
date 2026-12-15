"""Independently verify final output and calculate nonpooled paired effects."""
from .rounds import table
from .grade import *
from scipy.stats import wilcoxon
import itertools

def compare(stage,task,seed,A,B,ids):
    a=np.array([x or np.nan for x in A],float)
    b=np.array([x or np.nan for x in B],float)
    ix=np.isfinite(a+b)
    row=dict(stage=stage,problem=task,seed=seed,contrast=ids,attempts=len(a),Aok=int(np.isfinite(a).sum()),Bok=int(np.isfinite(b).sum()),
             common=int(ix.sum()),sumA=None,sumB=None,mean=None,lo=None,hi=None,total=None,totalLo=None,totalHi=None,W=None,T=None,L=None,p=None,holm=None)
    if not ix.any():return row
    a,b=a[ix],b[ix]
    g=100*(1-a/b)
    res=np.random.default_rng(141).integers(len(g),size=(10000,len(g)))
    lo,hi=np.percentile(g[res].mean(axis=1),[2.5,97.5])
    tl,th=np.percentile(100*(1-a[res].sum(1)/b[res].sum(1)),[2.5,97.5])
    # Exploratory signed ranks on raw differences, conditional on nonzero differences.
    dif=a-b
    nz=dif[dif!=0]
    from scipy.stats import rankdata
    ranks=rankdata(abs(nz))
    if len(nz):
        observed=abs(sum(ranks*np.sign(nz)))
        vals=np.asarray(list(itertools.product([-1,1],repeat=len(nz))))@ranks
        prob=float(np.mean(np.abs(vals)>=observed-1e-10))
    else:prob=1.
    row.update(sumA=int(a.sum()),sumB=int(b.sum()),mean=g.mean(),lo=lo,hi=hi,total=100*(1-a.sum()/b.sum()),totalLo=tl,totalHi=th,
               W=int(sum(a<b)),T=int(sum(a==b)),L=int(sum(a>b)),p=prob)
    return row

def main():
    allrows=[];pairs=[];choices=[]
    for stage in ['test','public']:
        for task in CAP:
            cases=suite(task,stage)
            def extract(p,label,seed):
                rows=read(p)['records'] if p.exists() else [{'valid':False,'error':'no product'} for _ in cases]
                assert len(cases)==len(rows)
                for i,(r,(xy,w,q,b)) in enumerate(zip(rows,cases)):
                    try:value=check((xy,w,q),r['solution'])
                    except Exception:value=None
                    if r['valid']:assert value==r['cost']
                    eligible=value is not None and 0<=r.get('elapsed',float('inf'))<=b and not r.get('error')
                    assert eligible==(values([r])[0] is not None)
                    ref=r.get('reference')
                    allrows.append(dict(stage=stage,problem=task,method=label,seed=seed,case=r.get('name',i),n=len(xy)-int(w is not None),b=b,
                                        valid=value is not None,ontime=(0<=r.get('elapsed',float('inf'))<=b),eligible=eligible,cost=value,
                                        ref=ref,gap=100*(value/ref-1) if ref and value else None,fleet=r.get('fleet'),refFleet=r.get('ref_fleet'),
                                        seconds=r.get('elapsed'),error=r.get('error',''),source=p.relative_to(BASE).as_posix()))
                return values(rows)
            classic=extract(BASE/f'{task}-{stage}-classic.json','classic',141)
            for seed in SEEDS:
                group={'classic':classic}
                for arm in ARMS:
                    d=BASE/f'{task}-{arm}-{seed}'
                    winner=read(d/'winner.json')['winner']
                    if stage=='test':
                        e=winner['entry'] if winner else {}
                        source=e.get('source',e.get('program',''))
                        meta=e.get('generation_meta',{})
                        choices.append(dict(problem=task,arm=arm,seed=seed,origin=meta.get('source','full_program' if e else 'none'),
                                            attempt=meta.get('attempt',e.get('attempt')),config=e.get('solver_config',{}).get('config_id',''),
                                            development=e.get('dev_metrics',{}).get('score'),selection=winner['score'] if winner else None,
                                            sha256=hashlib.sha256(source.encode()).hexdigest() if source else None))
                        if source:(d/'selected-source.txt').write_bytes(source.encode())
                    if winner:assert (d/(stage+'.json')).is_file() and read(d/(stage+'.json'))['entry']==winner['entry']
                    group[arm]=extract(d/(stage+'.json'),arm,seed)
                for a,b in [('guided','direct'),('guided','classic'),('direct','classic')]:
                    pairs.append(compare(stage,task,seed,group[a],group[b],a+'-'+b))
    finite=sorted([r for r in pairs if r['p'] is not None],key=lambda r:r['p'])
    prev=0
    for j,r in enumerate(finite):
        prev=max(prev,min(1.,r['p']*(len(pairs)-j)))
        r['holm']=prev
    table('cases.csv',allrows);table('comparisons.csv',pairs);table('selected.csv',choices)
    for r in pairs:
        if r['contrast']=='guided-direct':print(r['stage'],r['problem'],r['seed'],r['common'],r['mean'],r['total'],r['W'],r['T'],r['L'])
if __name__=='__main__':main()