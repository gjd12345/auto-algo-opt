"""Restrict access to observed case/candidate pairs. No solver or generator calls."""
import json,sys
from pathlib import Path
import numpy as np
from .paired import estimate
from .search import write
from .coadapt import key

def shortlist(pilot,mode):
    # columns are [anchor, short graph] for each of three rules
    order=sorted(range(1,6),key=lambda j:pilot[:,j].sum())
    if mode=='duel':return [0,order[0]]
    if mode=='pooled':
        return [0,*order[:2]]
    if mode=='cross':
        # Retain the two graphs for the partial rule with best average cost.
        j=min((2,4),key=lambda k:pilot[:,k:k+2].sum())
        return [0,j,j+1]
    if mode=='diverse':
        return [0,next(j for j in order if j%2==0),next(j for j in order if j%2)]
    raise ValueError(mode)

def design(query,blocks,mode):
    a,b,c,d=blocks
    if mode=='fixed':
        ids=[0,2,4]
        x=query(a+b+c+d,ids)
    elif mode=='sequential':
        y=query(a+b+c,[0,1])
        g=int(np.argmin(y.sum(0)))
        ids=[g,g+2,g+4]
        x=np.column_stack([y[:,g],query(a+b+c,ids[1:])])
    else:
        y=query(a,list(range(6)))
        ids=shortlist(y,mode)
        x=query(b+c+d if mode=="duel" else b+c,ids)
    effects=estimate(x,np.tile(np.arange(6),len(x)//6),0)
    return {k:ids[int(np.argmax(effects[k]))] for k in ('gain','penalized')}

def run(src,dest):
    src=Path(src)
    read=lambda f:json.loads((src/f).read_bytes())
    cfg=read('protocol.json')['candidates'][:6]
    names=[c['policy'] for c in cfg]
    assert names==['recent','sparse_recent','head25','sparse_head25','tail50','sparse_tail50']
    raw={(x['i'],x['name']):x['r'] for x in map(json.loads,(src/'paired.jsonl').read_bytes().splitlines())}
    # Predefined cyclic Latin schedule: for each size, each style appears once across four blocks.
    out=[]
    for fold in range(2):
        hold=[i for i in range(48) if i//24!=fold]
        for shift in range(4):
            blocks=[[fold*24+4*i+(i+j+shift)%4 for i in range(6)] for j in range(4)]
            for m in ['fixed','sequential','pooled','cross','diverse','duel']:
                seen=set()
                def query(rows,cols):
                    pairs=[(i,j) for i in rows for j in cols]
                    assert all(i//24==fold for i in rows) and not seen.intersection(pairs)
                    seen.update(pairs)
                    return np.array([[raw[i,key(cfg[j])]['loss'] for j in cols] for i in rows])
                picks=design(query,blocks,m)
                assert len(seen)==72
                cost=sum(raw[i,key(cfg[j])]['elapsed'] for i,j in sorted(seen))
                for rule,j in picks.items():
                    loss=lambda r:sum(raw[i,key(cfg[r])]['loss'] for i in hold)
                    out.append(dict(fold=fold,shift=shift,method=m,rule=rule,winner=names[j],
                        seconds=cost,loss=loss(j),base=loss(0),pairs=sorted(seen)))
    write(Path(dest),out)
    for rule in ['gain','penalized']:
        for m in ['fixed','sequential','pooled','cross','diverse','duel']:
            rows=[x for x in out if x['method']==m and x['rule']==rule]
            pct=lambda z:100*(1-sum(x['loss'] for x in z)/sum(x['base'] for x in z))
            print(m,rule,*[round(pct(z),4) for z in [rows[:4],rows[4:],rows]],
                  round(np.mean([x['seconds'] for x in rows]),2),[names.index(x['winner']) for x in rows])
if __name__=='__main__':run(sys.argv[1],sys.argv[2])