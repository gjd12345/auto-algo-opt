"""Anchored factorial design with paired, reusable evidence and a fixed 72-cell budget."""
from pathlib import Path
import json,sys
import numpy as np
from .paired import estimate
from .search import write,key

def select(query,blocks):
    # Each block has one instance of each size, in increasing size order.
    a,b,c,_=blocks
    pilots=query(a,list(range(6)))
    # Favor crossing the incumbent in absolute quality. Keep one variant only.
    challenger=2+int(np.argmin(pilots[:,2:].sum(0)))
    g=challenger%2
    fresh=query(b+c,[0,1,challenger])
    full=np.vstack((pilots[:,[0,1,challenger]],fresh))
    def lower(x,ref,j):
        v=estimate(x,np.tile(np.arange(6),len(x)//6),ref)
        return [float(v[k][j]) for k in ('gain','se','penalized')]
    graph=lower(full,0,1)
    anchor=int(graph[2]>0)
    # A pilot-selected correction must also improve on its own graph out of pilot.
    local=lower(fresh,g,2)
    direct=lower(fresh,anchor,2)
    overall=lower(full,0,2)
    accepted=min(local[2],direct[2],overall[2])>0
    return dict(pick=challenger if accepted else anchor,variant=challenger,graph=graph,
                fresh_local=local,fresh_direct=direct,overall=overall,accepted=accepted)

def schedule(fold,shift):
    return [[fold*24+4*i+(i+j+shift)%4 for i in range(6)] for j in range(4)]

def candidates(src):
    cfg=json.loads((src/'protocol.json').read_bytes())['candidates'][:6]
    assert [c['policy'] for c in cfg]==['recent','sparse_recent','head25','sparse_head25','tail50','sparse_tail50']
    return cfg

def replay(src,dest):
    cfg=candidates(src)
    table={(x['i'],x['name']):x['r'] for x in map(json.loads,(src/'paired.jsonl').read_bytes().splitlines())}
    rows=[]
    for f in (0,1):
        for shift in range(4):
            seen=[]
            def query(ids,js):
                assert all(i//24==f for i in ids)
                seen.extend((i,j) for i in ids for j in js)
                return np.array([[table[i,key(cfg[j])]['loss'] for j in js] for i in ids])
            out=select(query,schedule(f,shift))
            assert len(set(seen))==len(seen)==72
            test=np.array([[table[i,key(c)]['loss'] for c in cfg] for i in range(48) if i//24!=f]).sum(0)
            shortlist=[0,1,out['variant']]
            rows.append(dict(**out,fold=f,shift=shift,seen=seen,loss=test[out['pick']],base=test[0],
                screen=min(test[shortlist])-min(test),rank=test[out['pick']]-min(test[shortlist]),
                seconds=sum(table[i,key(cfg[j])]['elapsed'] for i,j in seen)))
    write(dest,rows)
    for batch in [rows[:4],rows[4:],rows]:
        frac=lambda k:100*sum(r[k] for r in batch)/sum(r['base'] for r in batch)
        print([r['pick'] for r in batch],[r['variant'] for r in batch],
              100-frac('loss'),frac('screen'),frac('rank'))

def live(src,dest,generator,seed,limit):
    from .discover import runset,routing
    from .sample import sample
    from time import perf_counter
    cfg=candidates(src)
    dest.mkdir()
    blocks=schedule(0,0)
    write(dest/'setup.json',dict(generator=generator,seed=seed,blocks=blocks,candidates=cfg,
          calls=0,evaluations=72,seconds=.25,rounds=1000,limit=limit))
    routing.warm('cvrp')
    start=perf_counter()
    cases=sample(generator,24)
    phases=[]
    def query(ids,js):
        phase=len(phases)
        phases.append(dict(ids=ids,js=js))
        z=runset(dest/f'stage{phase}.jsonl',[cases[i] for i in ids],[cfg[j] for j in js],
                 seed,.25,1000,seed+phase+1,deadline=start+limit)
        return np.array([[z[key(cfg[j])][i]['r']['loss'] for j in js] for i in range(len(ids))])
    out=select(query,blocks)
    spent=perf_counter()-start
    if spent>limit:raise TimeoutError('design time exceeded')
    write(dest/'choice.json',dict(**out,phases=phases,seconds=spent))
    write(dest/'winner.plan.json',dict(version=1,task='cvrp',candidate=cfg[out['pick']],seconds=.25,
          rounds=1000,evaluations=72,model_calls=0))

if __name__=='__main__':
    import argparse
    a=argparse.ArgumentParser()
    a.add_argument('src',type=Path)
    a.add_argument('dest',type=Path)
    a.add_argument('--generator',type=int)
    a.add_argument('--seed',type=int,default=91271)
    a.add_argument('--limit',type=float,default=25.)
    args=a.parse_args()
    if args.generator is None:replay(args.src,args.dest)
    else:live(args.src,args.dest,args.generator,args.seed,args.limit)