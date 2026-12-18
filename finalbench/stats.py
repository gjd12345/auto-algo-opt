"""Recheck certificates and produce paired tables without rerunning search."""
from .data import check,load,reference,names,root,np
from .freeze import sha
from pathlib import Path
import csv,json
P=Path(__file__).parent
lock=json.loads((P/'lock.json').read_bytes())
arms=lock['arms']
def save(name,rows):
    with (P/name).open('w',newline='') as f:
        wr=csv.DictWriter(f,fieldnames=list(rows[0]))
        wr.writeheader()
        wr.writerows(rows)
def pair(a,b,rows):
    data=np.array([[d[a]['cost'],d[b]['cost']] for d in rows if d[a]['eligible'] and d[b]['eligible']],float)
    x,y=data.T
    i=np.random.default_rng(141).integers(len(x),size=(10000,len(x)))
    g=100*(1-x/y)
    lo,hi=np.percentile(g[i].mean(1),[2.5,97.5])
    l,h=np.percentile(100*(1-x[i].sum(1)/y[i].sum(1)),[2.5,97.5])
    return dict(A=a,B=b,N=len(g),sumA=int(x.sum()),sumB=int(y.sum()),mean=g.mean(),lo=lo,hi=hi,
                total=100*(1-x.sum()/y.sum()),totalLo=l,totalHi=h,W=sum(x<y),T=sum(x==y),L=sum(x>y))
def main():
    assert __debug__
    for n,(_,digest) in lock['inputs'].items():assert sha(root/n)==digest,n
    raw={a:[json.loads(s) for s in (P/f'formal-{a}.jsonl').read_bytes().splitlines()] for a in arms}
    for a,rs in raw.items():assert [r['case'] for r in rs]==list(lock['jobs'])
    rows=[]; groups={};tex=[];pairs=[];summary=[]
    for i,(n,b) in enumerate(lock['jobs'].items()):
        family='CVRP' if n in names else 'TSP'
        data=load(n)
        m=len(data[0])-int(n in names)
        ref,k=reference(n)
        d={}
        for a in arms:
            r=raw[a][i]
            assert (r['arm'],r['b'])==(a,b)
            val=r.get('value')
            if r['valid']:assert check(data,r['solution'])==val
            eligible=r['valid'] and r['elapsed']<=b
            d[a]=dict(family=family,name=n,n=m,seconds=b,method=a,ref=ref,refFleet=k,cost=val,
                      fleet=r.get('vehicles'),valid=r['valid'],ontime=r['ontime'],eligible=eligible,
                      time=r['elapsed'],MiB=r['MiB'],rounds=r.get('it'),guidedRuin=r.get('used',[None])[0],
                      terminal=(r.get('final') or {}).get('steps'),gap=100*(val/ref-1) if val else None,
                      vsClassic=None,vsDirect=None)
            rows.append(d[a])
        for v in d.values():
            for key,other in [('vsClassic',arms[0]),('vsDirect',arms[2])]:
                if v['eligible'] and d[other]['eligible']:v[key]=100*(1-v['cost']/d[other]['cost'])
        groups.setdefault(family,[]).append(d)
        tex.append(' & '.join(map(str,[n,m,b,ref,*[str(v['cost'] or '--')+('' if v['eligible'] else '*') for v in d.values()]]))+r' \\')
    for family,block in groups.items():
        for a in arms:
            rr=[d[a] for d in block]
            good=[v for v in rr if v['eligible']]
            summary.append(dict(family=family,method=a,attempts=len(rr),valid=sum(v['valid'] for v in rr),
                ontime=sum(v['ontime'] for v in rr),eligible=len(good),meanGap=np.mean([v['gap'] for v in good]),
                avgTime=np.mean([v['time'] for v in rr]),maxMiB=max(v['MiB'] for v in rr)))
        for a,b in [(1,0),(2,0),(1,2)]:pairs.append(dict(family=family,**pair(arms[a],arms[b],block)))
    save('cases.csv',rows);save('pairs.csv',pairs);save('summary.csv',summary)
    (P/'results.tex').write_text('\n'.join([r'\begin{tabular}{lrrrrrr}',r'\hline',
        r'Instance & $n$ & $t$ (s) & Ref. & Classic & Guided & Direct \\',r'\hline',*tex,r'\hline',r'\end{tabular}'])+'\n')
if __name__=='__main__':main()