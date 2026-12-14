"""Post hoc action use and rank-law diagnostics, from traces only."""
from .heritage import Y,rows,save,np
E=Y/'evidence'
size={x['i']:x['size'] for x in rows(E/'rounds.jsonl')}
pairs=[]
for x in rows(E/'pulse.jsonl'):
    n=size[x['i']]
    exact=max((j/n)**(1/3)-j/n for j in range(n+1))
    pairs.append((n,x['start'],x['tv'],exact))
assert max(abs(p-q) for n,i,p,q in pairs)<1.e-12
formal=rows(E/'formal.jsonl')
r=[x for x in formal if x['name']=='recent' and x['seed']==301252]
assert len(r)==312 and all(x['count'][2]>6 for x in r)
records={}
for x in r:
    # Reconstruct completed decisions from stagnation; time override is not
    # observed exactly so only assign events before the 85% threshold.
    best=x['events'][0][2]
    last=0
    for j,t,v in x['events'][1:]:
        gap=j-1-last
        label='first' if j<=6 else 'late_unknown' if t>.85*x['sec'] else 'reactivation' if gap>=16 and gap%20<4 else 'classic'
        s=records.setdefault(label,[0,0])
        s[0]+=1;s[1]+=best-v
        last=j;best=v
info=dict(tv=pairs,all_strict=sum(x['ok'] for x in formal),reentered=len(r),use=sum(x['count'][2] for x in r),
          updates=records,seconds={k:sum(x['elapsed'] for x in rows(E/(k+'.jsonl'))) for k in ['rounds','timing','cross','selection','formal']})
print(info['updates'],info['seconds'])
save('diagnose.json',info)