"""Select the allowed degree of feedback by holding out whole balanced cohorts."""
from pathlib import Path
import json,sys
from math import fsum
from .program import fit,describe,emit_plan
from .nested import fixed
from .search import write

def as_tree(seq,skip=False,changed=False,seen=False):
    if not seq:return dict(op='')
    if skip and seq[0]=='L' and seen and not changed:
        return as_tree(seq[1:],skip,changed,True)
    return dict(op=seq[0],branches=[as_tree(seq[1:],skip,changed or v,True) for v in (False,True)])

def score(table,tree):
    gains=[]
    times=[]
    for row in table:
        p=tree
        s=''
        while p['op']:
            s+=p['op']
            z=row['steps'][s]
            gains.append(z['gain'])
            times.append(z['elapsed'])
            p=p['branches'][int(z['gain']>1.e-7)]
    return fsum(gains),fsum(times)

def family(table,limits,budget):
    alphabet=''.join(limits)
    code,_=fixed(table,alphabet,limits,budget)
    return dict(fixed=as_tree(code),gate=as_tree(code,True),
                free=fit(table,limits,budget,alphabet=alphabet))

def train(root,src=None):
    if src is None:src=root/'cycles'
    rows=list(map(json.loads,(src/'training.jsonl').read_bytes().splitlines()))
    limits=json.loads((src/'policy.json').read_bytes())['limits']
    log={}
    plans={}
    for ms in [4,8,12,15,20]:
        budget=ms/1000.
        fitted=family(rows,limits,budget)
        folds=[]
        for g,block in [(9350719,0),(9350720,0),(9350720,1)]:
            valid=lambda r:r['g']==g and r['i']//24==block
            train=[r for r in rows if not valid(r)]
            test=[r for r in rows if valid(r)]
            assert len(test)==24 and len(train)==48
            models=family(train,limits,budget)
            folds.append({k:score(test,tree) for k,tree in models.items()})
        scores={k:[fsum(f[k][j] for f in folds) for j in (0,1)] for k in fitted}
        selected=max(scores,key=lambda k:(round(scores[k][0],7),-scores[k][1]))
        plans[str(ms)]=fitted[selected]
        log[str(ms)]=dict(selected=selected,scores=scores,folds=folds,models=fitted)
        print(ms,selected,[(k,round(g,2),round(t,3)) for k,(g,t) in scores.items()],describe(fitted[selected]))
    policy=dict(largest=210,limits=limits,plans=plans)
    write(src/'selection.json',log)
    base=next(c for c in json.loads((root/'order/protocol.json').read_bytes())['candidates'] if c['policy']=='recent')
    emit_plan(src/'selected.plan.json',policy,rows,base)

if __name__=='__main__':train(Path(sys.argv[1]))