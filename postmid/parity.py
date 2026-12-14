"""Integer capacity criterion for attaining the full k-1 advantage."""
from .obp_proof import State,tight_rule,v
import sys,json
from pathlib import Path

def attainable(k,q):
    if k<2 or q<1:raise ValueError
    return q >= (2*k-1 if q%2 else 4*k-4)

def witness(k,q):
    if not attainable(k,q):raise ValueError
    big=q//2+1
    small=q-big
    head=small+(q%2==0)
    return [head]+[1]*(q-head)+([small]+[1]*big)*(k-2)+[q-head]+[big]*(2*k-2)

def verify(k,q):
    items=witness(k,q)
    a,m=v.run_obp_v2(iter(items),q,tight_rule,action_space=v.GUARDED_OPEN_AWARE,
                    b0=k,eps=0,capture_merge_sequence=True)
    assert v.verify_obp_v2(items,q,a,action_space=v.GUARDED_OPEN_AWARE)['valid']
    s=State()
    for t,w in enumerate(items):
        def key(move):
            idx=move[1]
            if idx not in s.active:return 2*q if 2*w<q else -1
            return q-s.physical[idx] if 2*w<q else 0
        j,i,s=max(s.moves(w,q,k),key=key)
        s.check(q,k)
        assert (j,i,s.active.index(i),s.counts()[0])==(m['shadow_slot_trace'][t],
              m['placement_slot_trace'][t],a[t],m['shadow_bf_prefix'][t])
    assert s.counts()==(3*k-2,2*k-1,k,2*k-1)
    return dict(q=q,k=k,counts=s.counts(),assignments=a)

def main(out):
    data=[]
    for k in [*range(2,13),16,24,32]:
        for q in sorted(set([2*k-1,2*k+1,4*k-4,4*k-2,4*k-1,5*k,6*k+1])):
            data.append(verify(k,q))
    # Exhaust all subsets of possible loads with repetitions via DP on the smallest load.
    from itertools import combinations_with_replacement
    checks=0
    for k in range(2,5):
        for q in range(1,4*k):
            minimum=min((sum(vs) for vs in combinations_with_replacement(range(1,q+1),2*k-1)
                         if vs[0]+vs[1]>q))
            assert minimum==(2*k-1)*(q//2+1)-int(q%2==0)
            assert (minimum<=k*q)==attainable(k,q)
            checks+=1
    with out.open('x') as f:json.dump(dict(checks=checks,cases=data),f)
    print(checks,len(data))
if __name__=='__main__':main(Path(sys.argv[1]))
