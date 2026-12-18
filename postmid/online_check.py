from .obp_study import *
from .obp_proof import tight_rule
import sys

def smallest(k):
    q=2*k-1
    seq=([k-1]+[1]*k)*(k-1)+[k]*(2*k-1)
    a,m=v.run_obp_v2(iter(seq),q,tight_rule,action_space=v.GUARDED_OPEN_AWARE,
                      b0=k,eps=0,capture_merge_sequence=True)
    assert v.verify_obp_v2(seq,q,a,action_space=v.GUARDED_OPEN_AWARE)['valid']
    state=State()
    for j,i,w in zip(m['shadow_slot_trace'],m['placement_slot_trace'],seq,strict=True):
        def score(move):
            h=move[1]
            if h not in state.active:return 2*q if 2*w<q else -1
            return q-state.physical[h] if 2*w<q else 0
        x,y,state=max(state.moves(w,q,k),key=score)
        state.check(q,k)
        assert (j,i)==(x,y)
    assert state.counts()==(3*k-2,2*k-1,k,2*k-1)
    return state.counts()

def main(out):
    scores=json.loads((out/'dev.json').read_bytes())['scores']
    methods=[(m,m,0.) for m in BASE]
    for src in ['grid','random','critical']:
        methods.append((src,'mix',min((r for r in scores if r['source']==src),key=lambda r:r['bins'])['theta']))
    plan=dict(seed=136728,capacity=100,n=240,count=64,regimes=['iid','medium','small','paired'],
              methods=methods,primary='total bins vs bf',sources={x.name:digest(x) for x in Path('postmid').glob('o*.py')})
    with (out/'frozen.json').open('x') as f:json.dump(plan,f)
    rows=[]
    with gzip.open(out/'new.gz','xt') as f:
        for i,s in enumerate(np.random.SeedSequence(plan['seed']).spawn(64)):
            rng=np.random.default_rng(s)
            n=plan['n']
            a,b=[(1,101),(25,76),(5,46),(20,50)][i%4]
            items=rng.integers(a,b,n)
            if i%4==3:
                items[n//2:]=100-items[:n//2]
                rng.shuffle(items)
            d=prepare([dict(instance_id=i,obp_regime=plan['regimes'][i%4],items=items.tolist(),capacity=100)])[0]
            for j in range(len(methods)):
                label,m,t=methods[(i+j)%len(methods)]
                start=time.perf_counter()
                r,trace,_=solve(d,m,t)
                rows.append(dict(**r,label=label,us=(time.perf_counter()-start)*1.e6/n))
                f.write(json.dumps(dict(label=label,**trace))+'\n')
    with (out/'new.json').open('x') as f:json.dump(rows,f)
    for label,_,_ in methods:
        z=[r for r in rows if r['label']==label]
        print(label,sum(r['bins'] for r in z),max(r['max_excess'] for r in z),sum(r['end_behind'] for r in z),
              round(np.mean([r['us'] for r in z]),1),[sum(r['bf']-r['bins'] for r in z if r['regime']==g) for g in plan['regimes']])
if __name__=='__main__':
    root=Path(sys.argv[1])
    with (root/'minimal.json').open('x') as f:json.dump([smallest(k) for k in [*range(2,25),32,64]],f)
    main(root)
