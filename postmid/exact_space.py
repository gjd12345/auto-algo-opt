"""Sharp finite-capacity savings for an upper allowance (integer bin packing)."""
from .obp_proof import State,tight_rule,v
from .parity import attainable
import sys,json
from pathlib import Path
def optimum(q,k):
    if type(q)!=int or type(k)!=int or q<1 or k<0:raise ValueError
    b=q//2+1
    return (k*(q-b)+int(q%2==0))//b
def stream(q,k):
    g=optimum(q,k)
    if g==0:return [q],0
    b=q//2+1
    a=q-b
    delta=int(q%2==0)
    e=(g*b-delta+a-1)//a
    assert 1<=e<=k
    return [a+delta]+[1]*(b-delta)+([a]+[1]*b)*(g-1)+[b-delta]+[b]*(e+g-1),e
def verify(q,k):
    items,e=stream(q,k)
    g=optimum(q,k)
    p,m=v.run_obp_v2(iter(items),q,tight_rule,action_space=v.GUARDED_OPEN_AWARE,
        b0=e,eps=0,capture_merge_sequence=True)
    assert v.verify_obp_v2(items,q,p,action_space=v.GUARDED_OPEN_AWARE)['valid']
    s=State()
    for t,w in enumerate(items):
        def key(move):
            i=move[1]
            if i not in s.active:return 2*q if 2*w<q else -1
            return q-s.physical[i] if 2*w<q else 0
        j,i,s=max(s.moves(w,q,e),key=key)
        s.check(q,e)
        assert (j,i,s.active.index(i),s.counts()[0])==(m['shadow_slot_trace'][t],
            m['placement_slot_trace'][t],p[t],m['shadow_bf_prefix'][t])
    B,A,E,U=s.counts()
    assert B-A==g and E==e and U==e+g
    if k>=2:assert (g==k-1)==attainable(k,q)
    return dict(q=q,k=k,g=g,e=e,B=B,A=A,placements=p)
if __name__=='__main__':
    results=[verify(q,k) for q in range(1,17) for k in range(0,13)]
    results += [verify(q,k) for q,k in [(3,40),(4,40),(7,32),(20,24),(100,30),(100,26)]]
    with Path(sys.argv[1]).open('x') as f:json.dump(results,f)
    print(len(results),[(x['q'],x['k'],x['g'],x['e']) for x in results[-6:]])
