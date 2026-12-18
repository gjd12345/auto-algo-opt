"""Replay live warm starts, then reveal common deterministic rules. No new model use."""
from .develop import *
import sys
def rows(p):return [json.loads(x) for x in p.read_bytes().splitlines()]
def main(root):
    src=root.parent/'results'
    bank=src/'cvrp1'
    b=json.loads((bank/'bank.json').read_bytes())
    cache={(x['m'],program(x['theta']),x['i']):x for x in rows(bank/'bank.jsonl')}
    warm={}
    for a,n in [('D',6),('E',8)]:
        reps=[rows(src/'matched'/(a+str(s))/'scores.jsonl')[:n] for s in (728181,728182,728183)]
        key=lambda r:[(x['m'],x['source'],x['program'],x['loss']) for x in r]
        assert key(reps[0])==key(reps[1])==key(reps[2])
        warm[a]=reps[0]
    for x in warm['E']:
        for r in x['rows']:cache[x['m'],x['program'],r['i']]=r
    cases=dev()
    event=sum(x['base']['elapsed'] for x in rows(bank/'trace.jsonl') if x['i'] in b['cal'])+b['proposal_cpu']
    new=(root/'missing.jsonl').open('x')
    def get(m,h,i):
        if (m,h,i) not in cache:
            x=solve(cases[i],m,h,18)
            cache[m,h,i]=x
            dump(new,m=m,h=h,i=i,**x)
        return cache[m,h,i]
    def one(a,kind,rep):
        order=np.random.default_rng(SEED+rep).permutation(8)
        archive=[(r['loss'],r['m'],r['program']) for r in warm[a] if r['source']!='pilot']
        t=sum(x['elapsed'] for r in warm[a] for x in r['rows'])+(event if kind=='critical' else 0)
        log=[]
        for j in order[:12-len(warm[a])]:
            now=time.perf_counter()
            def forecast(m):
                y=[v for v,k,h in archive if k==m]
                return min(y)-(y[0]-min(y)+.0025*min(archive)[0])/len(y)/(len(y)+1)
            m=5 if a=='D' else min((0,1,5,13),key=forecast)
            h=program(b['cat'][kind][j])
            t+=time.perf_counter()-now
            group=[get(m,h,i) for i in b['fit']]
            t+=sum(r['elapsed'] for r in group)
            archive.append((sum(r['loss'] for r in group),m,h))
            log.append((m,int(j),min(archive)[0]))
        z,m,h=min(archive,key=lambda r:r[0])
        test=[get(m,h,i) for i in b['audit']]
        return dict(arm=a,kind=kind,rep=rep,path=log,m=m,h=h,fit=z,audit=sum(r['loss'] for r in test),
                    cost=t,check_cost=sum(r['elapsed'] for r in test))
    out=[one(a,k,r) for r in range(24) for k in b['cat'] for a in ('D','E')]
    new.close()
    with (root/'factorial.json').open('x') as f:json.dump(out,f)
    for a in 'DE':
        for k in b['cat']:
            x=[r for r in out if r['arm']==a and r['kind']==k]
            print(a,k,*(np.mean([r[q] for r in x]) for q in ('fit','audit','cost','check_cost')),set(s[0] for r in x for s in r['path']))
if __name__=='__main__':main(Path(sys.argv[1]))
