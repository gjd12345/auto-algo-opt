from .obp_study import *
from .stats import compare,holm
import sys
def latency(root):
    plan=json.loads((root/'frozen.json').read_bytes())
    rows=json.loads((root/'new.json').read_bytes())
    report={}
    v.run_obp_v2(iter([1,2]),100,affine(0.))
    for label,name,theta in plan['methods']:
        stamps=[]
        a=[]
        b=[]
        for i,s in enumerate(np.random.SeedSequence(plan['seed']).spawn(64)):
            rng=np.random.default_rng(s)
            lo,hi=[(1,101),(25,76),(5,46),(20,50)][i%4]
            x=rng.integers(lo,hi,240)
            if i%4==3:
                x[120:]=100-x[:120]
                rng.shuffle(x)
            def feed():
                for w in x.tolist():
                    now=time.perf_counter_ns()
                    yield w
                    stamps.append((time.perf_counter_ns()-now)/1000)
            space,fn,k,rate=method(name,100,theta)
            if name=='bf':y,_=v.run_obp_v2(feed(),100)
            else:y,_=v.run_obp_v2(feed(),100,fn,action_space=space,b0=k,eps=rate)
            r=next(z for z in rows if z['id']==i and z['label']==label)
            assert max(y)+1==r['bins']
            a.append(r['bf'])
            b.append(r['bins'])
        assert len(stamps)==15360
        report[label]=dict(**compare(a,b),latency=np.percentile(stamps,[50,95,99]).tolist())
    holm(list(report.values()))
    return report
def main(root):
    result={'online':latency(root/'obp')}
    rows=[json.loads(x) for x in (root/'tsp/new.jsonl').read_bytes().splitlines()]
    def lengths(k):return [r['loss'] for r in rows if r['name']==k]
    result['tsp']={k:compare(lengths('base'),lengths(k)) for k in sorted(set(r['name'] for r in rows))}
    holm(list(result['tsp'].values()))
    with (root/'secondary.json').open('x') as f:json.dump(result,f)
    for k,x in result['online'].items():print(k,np.round(x['latency'],2),np.round(x['total_ci'],3))
    print(result['tsp']['critical'])
if __name__=='__main__':main(Path(sys.argv[1]))
