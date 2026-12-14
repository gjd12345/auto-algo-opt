"""Independent reconstruction from saved routes and control checks; no search over test results."""
from .confirm import sample,plan,DIR
from .engine import *
from .develop import FIT,CHECK
from postmid.gate import blend
from .packing import engine as obp,tight_rule
import json,random
def audit():
    cfg=read(DIR/'protocol.json')
    for path,h in cfg['files'].items():
        from pathlib import Path
        assert sha(Path(path))==h
    cases=sample()
    key=lambda x:hashlib.sha256(json.dumps([x['customer_coordinates'],x['demands']]).encode()).hexdigest()
    assert cfg['sample_sha']==hashlib.sha256(''.join(map(key,cases)).encode()).hexdigest()
    assert set(FIT).isdisjoint(CHECK)
    tests={}
    for tag in ['rounds','timing','cross','selection','pulse','formal']:
        data=rows(DIR/(tag+'.jsonl'))
        source=cases if tag=='formal' else dev()
        groups={}
        for x in data:
            c=source[x['i']]
            assert abs(scalar(c,x['routes'])-x['length'])<1e-7
            assert abs(x['length']-x['events'][-1][-1])<1e-7
            assert all(a[0]<b[0] and a[1]<=b[1] and a[2]>b[2] for a,b in zip(x['events'],x['events'][1:]))
            if tag=='pulse':continue
            ok=not x['sec'] or x['elapsed']<=x['sec']
            assert ok==x['ok'] and abs(x['loss']-(x['length'] if ok else 1+2*c['size']*prepare_instance_arrays(c)[0].max()))<1e-7
            z=(x['seed'],x['i'],x['sec'])
            initial=x['events'][0][2]
            assert abs(groups.setdefault(z,initial)-initial)<1e-8
            if x['name']=='early':assert x['count'][1]==min(18,sum(x['count']))
            if x['name']=='probe':assert x['count'][2]==min(5,sum(x['count']))
            if tag=='selection':assert x['i'] in CHECK
            elif tag!='formal':assert x['i'] in FIT
        tests[tag]=[len(data),len(groups)]
    assert len(data)==2160
    rng=random.Random(cfg['order'])
    jobs=[(i,s) for i in range(312) for s in (cfg['seeds'] if i<24 else cfg['seeds'][:1])]
    rng.shuffle(jobs)
    for j,(i,s) in enumerate(jobs):
        order=cfg['arms'].copy()
        rng.shuffle(order)
        assert [(x['i'],x['seed'],x['name']) for x in data[6*j:6*j+6]]==[(i,s,k) for k in order]
    stat=read(DIR/'statistics.json')
    for seed in cfg['seeds']:
        for k in cfg['arms']:
            sub=[x for x in data if x['name']==k and x['seed']==seed]
            assert abs(math.fsum(x['loss'] for x in sub)-stat[str(seed)]['summary'][k]['loss'])<1e-6
    # Check historic non-controller path and counting semantics, not wall time.
    base=rows(DIR/'rounds.jsonl')
    for k,prog in [('classic',C),('early',blend(GEN))]:
        r=next(x for x in base if x['name']==k)
        p,_=run_cvrp_configured(*prepare_instance_arrays(dev()[r['i']]),config=CONFIGS[0],program=prog,
                 time_budget_ms=1e6,max_iterations=72,seed=7113)
        assert p==r['routes']
    q=10**14+1
    p,_=obp.run_obp_v2(iter([q//2]*2),q,tight_rule,action_space=obp.GUARDED_OPEN_AWARE,b0=1,eps=0)
    assert p==[0,0]
    tests['large_q']=p
    tests['reference_72_round_routes_equal']=['classic','early']
    print(tests)
    save('audit.json',tests)
if __name__=='__main__':audit()
