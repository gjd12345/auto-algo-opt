from pathlib import Path
import numpy as np,json,math,hashlib,sys,sqlite3
from scipy.stats import norm
ROOT=Path(__file__).resolve().parents[2]
D=ROOT/'postmid-research'
X=D/'extension'
Y=ROOT/'scoring-study'
def read(p):return json.loads(p.read_bytes())
def rows(p):return [json.loads(l) for l in p.read_bytes().splitlines()]
def sha(p):return hashlib.sha256(p.read_bytes()).hexdigest()
def save(name,value):
    with (Y/'evidence'/name).open('x',encoding='utf8') as f:json.dump(value,f,ensure_ascii=False,indent=1)
def main():
    out={}
    for parent in [D,X]:
        for l in (parent/'SHA256SUMS.txt').read_text('utf8').splitlines():assert sha(parent/l[66:])==l[:64]
    for p in sorted((X/'reports').glob('*.md')):
        text=p.read_text('utf8')
        out[p.name]=[len(text),sha(p),[l for l in text.splitlines() if l.startswith('## ')]]
    from postmid.gate import fresh
    from postmid.rank_holdout import third
    from postmid.audit import scalar
    z=[]
    for p,method,gen in [(D/'results/gate/new.jsonl','phase1',fresh),(X/'third.jsonl','phase',third)]:
        cases=gen()
        data=rows(p)
        def extract(k):
            r=sorted([x for x in data if x['name']==k],key=lambda x:x['i'])
            assert [x['i'] for x in r]==list(range(24))
            for c,x in zip(cases,r):
                assert x['strict'] and math.isclose(scalar(c,x['records'][0]['routes']),x['loss'],rel_tol=1e-11)
            return np.array([x['loss'] for x in r]),sum(x['records'][0]['it'] for x in r)
        a,ia=extract('classic');b,ib=extract(method)
        idx=np.random.default_rng(1187).integers(24,size=(10000,24))
        out[method]=dict(costs=[a.sum(),b.sum()],it=[ia,ib],gain=100*(1-b.sum()/a.sum()),
            ci=np.percentile(100*(1-b[idx].sum(1)/a[idx].sum(1)),[2.5,97.5]).tolist())
        z.extend(100*(a-b)/a.mean())
    sd=np.std(z,ddof=1)
    out['power']=dict(sd=sd,required={str(d):math.ceil(((norm.ppf(.975)+norm.ppf(.8))*sd/d)**2) for d in [.1,.15,.2]})
    f=read(X/'factorial.json')
    assert len(f)==144
    out['factorial']={a:[len(set(x['h'] for x in f if x['arm']==a)),np.mean([x['cost'] for x in f if x['arm']==a]),list(set(x['audit'] for x in f if x['arm']==a))] for a in 'DE'}
    counts=[]
    for p in sorted((D/'results/matched').glob('*/winner.json')):
        db=sqlite3.connect((p.parent/'calls.db').as_uri()+'?mode=ro',uri=True)
        n=db.execute('select count(*) from requests').fetchone()[0]
        db.close()
        v=read(p);assert n==v['n']
        counts.append((p.parent.name,n,v['m']))
    out['prior_runs']=counts
    print(out['phase1'],out['phase'],out['power'],out['factorial'],counts)
    save('history.json',out)
if __name__=='__main__':main()
