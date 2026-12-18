"""Integer replay of historical witnesses and fixed external allowance constructions."""
from pathlib import Path
import sys, json, hashlib
from itertools import combinations_with_replacement
from agent_skill_loop.interface_design import obp_v2 as engine
from postmid.obp_proof import tight_rule


def witness(q, k, full):
    b, d = q//2+1, 1-q%2
    a = q-b
    g, r = divmod(k*a+d, b)
    assert (g == k-1) == (k >= 1 and q >= (2*k-1 if q%2 else 4*k-4))
    if not g:
        return [q], 0, 0
    n = g*b-d
    e = min(n, k) if full else k-r//a
    assert 1 <= e <= k and n <= e*a
    return [a+d]+[1]*(b-d)+([a]+[1]*b)*(g-1)+[b-d]+[b]*(g+e-1), g, e


def replay(q, k, full):
    xs, g, e = witness(q, k, full)
    cap = k if full else e
    bins, m = engine.run_obp_v2(iter(xs), q, tight_rule, action_space=engine.GUARDED_OPEN_AWARE,
                                 b0=cap, eps=0, capture_merge_sequence=True)
    ref, physical = {}, {}
    t_extra = 0
    for t, x in enumerate(xs):
        j = max((i for i in ref if ref[i]+x <= q), key=ref.get, default=len(ref)+t_extra)
        ref[j] = ref.get(j, 0)+x
        old = [i for i, y in physical.items() if y+x <= ref.get(i, q)]
        new = j if j not in physical else next((i for i in ref if i not in physical and ref[i]>=x), None)
        if new is None and t_extra < cap:
            new = len(ref)+t_extra
        if not old or (2*x<q and new is not None):
            i = new
        else:
            i = old[0] if 2*x>=q else min(old,key=physical.get)
        assert i is not None
        t_extra += int(i not in ref and i not in physical)
        physical[i] = physical.get(i, 0)+x
        assert physical[i] <= ref.get(i,q)
        assert (j,i,len(ref),cap,list(physical).index(i)) == (
            m["shadow_slot_trace"][t],m["placement_slot_trace"][t],m["shadow_bf_prefix"][t],
            m["allowance_prefix"][t],bins[t])
        u = len(ref)-len(physical)+t_extra
        slack = sum(ref.get(h,q)-y for h,y in physical.items())
        assert sum(ref[h] for h in ref.keys()-physical.keys()) == t_extra*q-slack
        if u>=2:
            assert u*(q//2+1) <= t_extra*q-slack+1-q%2
    assert t_extra == e and len(ref)-len(physical)==g
    return dict(q=q,k=k,g=g,e=e,B=len(ref),A=len(physical),placements=bins)


def main(source, dest):
    raw = source.read_bytes()
    original = json.loads(raw)
    grid = [(q,k) for q in range(1,17) for k in range(13)]+[(3,40),(4,40),(7,32),(20,24),(100,30),(100,26)]
    assert [replay(q,k,False) for q,k in grid] == original
    full = [replay(q,k,True) for q,k in grid]
    lower = []
    for q in range(1,10):
        for u in range(2,7):
            vals = [sum(v) for v in combinations_with_replacement(range(1,q+1),u) if v[0]+v[1]>q]
            assert min(vals)==u*(q//2+1)-(1-q%2)
            lower.append([q,u,len(vals),min(vals)])
    from postmid.obp_proof import State
    layers=[]
    for q in range(1,6):
        for k, forced in [(0,False),(1,False),(2,False),(2,True)]:
            states={State()}
            for n in range(1,7):
                states={s for p in states for x in range(1,q+1) for _,_,s in p.moves(x,q,k,forced)}
                gains=[]
                for s in states:
                    s.check(q,k)
                    B,A,E,U=s.counts()
                    assert B-A<=witness(q,E,True)[1]
                    if forced or not k:
                        assert s.shadow==s.physical
                    gains.append(B-A)
                layers.append([q,k,forced,n,len(states),min(gains),max(gains)])
    stats=dict(source_sha256=hashlib.sha256(raw).hexdigest(),matched=len(original),
               historical_steps=sum(len(z['placements']) for z in original),
               full_steps=sum(len(z['placements']) for z in full),
               historical_below=sum(z['e']<z['k'] for z in original),
               changed=sum(x!=y for x,y in zip(original,full)),
               distinct_states_by_layer_sum=sum(z[4] for z in layers))
    print(stats)
    with dest.open("x") as f:
        json.dump(dict(stats=stats,lower_q_u_count_min=lower,layers_q_k_forced_n_count_min_max=layers,full=full),f)


if __name__=="__main__":
    main(*map(Path,sys.argv[1:]))
