"""Conditional synthesis with per-instance cumulative execution costs."""
import json,sys
from pathlib import Path
from math import fsum
from .program import available,emit_plan,describe
from .complexity import as_tree
from .search import write

def extend(rows,p):
    return [(r,t+r['steps'][p]['elapsed']) for r,t in rows]

def choose(rows,alphabet,b,prefix=''):
    best=dict(op='',gain=0.,seconds=0.)
    if not rows:return best
    for a in available(prefix,alphabet):
        p=prefix+a
        nxt=extend(rows,p)
        if any(t>b for _,t in nxt):continue
        children=[choose([(r,t) for r,t in nxt if (r['steps'][p]['gain']>1.e-7)==changed],
                         alphabet,b,p) for changed in (False,True)]
        gain=fsum([r['steps'][p]['gain'] for r,t in rows]+[x['gain'] for x in children])
        cost=fsum([r['steps'][p]['elapsed'] for r,t in rows]+[x['seconds'] for x in children])
        if gain>best['gain']+1.e-7 or (abs(gain-best['gain'])<=1.e-7 and cost<best['seconds']):
            best=dict(op=a,gain=gain,seconds=cost,branches=children)
    return best

def play(r,tree,b):
    s=''
    t=g=0.
    while tree['op']:
        s+=tree['op']
        x=r['steps'][s]
        t+=x['elapsed']
        g+=x['gain']
        tree=tree['branches'][int(x['gain']>1.e-7)]
    return (g,t,int(t>b))

def score(rows,tree,b):
    vals=[play(r,tree,b) for r in rows]
    return dict(gain=fsum(v[0] for v in vals),seconds=fsum(v[1] for v in vals),
                late=sum(v[2] for v in vals),retained=fsum(v[0] for v in vals if not v[2]))

def fit(rows,alphabet,b):
    out={'free':choose([(r,0.) for r in rows],alphabet,b)}
    for k in ('fixed','gate'):
        top=(-1,0)
        for s in ['',*rows[0]['steps']]:
            tree=as_tree(s,k=='gate')
            stats=score(rows,tree,b)
            rank=round(stats['gain'],7),-stats['seconds']
            if not stats['late'] and rank>top:
                top=rank
                out[k]=tree
    return out

def fit_budget(rows,alphabet,b):
    models=fit(rows,alphabet,b)
    errors={k:[] for k in models}
    for g,block in [(9350719,0),(9350720,0),(9350720,1)]:
        valid=lambda r:r['g']==g and r['i']//24==block
        train=[r for r in rows if not valid(r)]
        test=[r for r in rows if valid(r)]
        for k,p in fit(train,alphabet,b).items():
            errors[k].append(score(test,p,b))
    held={k:{a:sum(r[a] for r in group) for a in group[0]} for k,group in errors.items()}
    # Rank by observed improvement on time, then fewer overruns and less time, then simpler representation.
    selection=max(['fixed','gate','free'],key=lambda k:(round(held[k]['retained'],7),-held[k]['late'],-held[k]['seconds']))
    return dict(models=models,selection=selection,holdout=held,
                train={k:score(rows,p,b) for k,p in models.items()})

def generate(src):
    rows=list(map(json.loads,(src/'training.jsonl').read_bytes().splitlines()))
    old=json.loads((src/'selected.plan.json').read_bytes())
    alphabet=''.join(old['candidate']['finish']['limits'])
    controls=json.loads((src/'selection.json').read_bytes())
    log={}
    plans={}
    for ms in (4,8,12,15,20):
        obj=fit_budget(rows,alphabet,ms/1000.)
        k=obj['selection']
        tree=obj['models'][k]
        plans[str(ms)]=tree
        oldmodel=controls[str(ms)]
        baseline=score(rows,oldmodel['models'][oldmodel['selected']],ms/1000.)
        obj['baseline']=baseline
        log[str(ms)]=obj
        print(ms,k,round(baseline['gain'],2),round(obj['train'][k]['gain'],2),describe(tree),
              [(j,round(y['retained'],2),y['late']) for j,y in obj['holdout'].items()])
    write(src/'pathwise.json',log)
    # Use the empirical conditional cost of the next stage on its training prefix.
    def annotate(tree,active,p):
        a=tree['op']
        if not a:return
        p=p+a
        tree['required']=max((r['steps'][p]['elapsed'] for r in active),
                             default=old['candidate']['finish']['limits'][a])
        for j,t in enumerate(tree['branches']):
            annotate(t,[r for r in active if int(r['steps'][p]['gain']>1.e-7)==j],p)
    for tree in plans.values():annotate(tree,rows,'')
    old['candidate']['finish']['plans']=plans
    old['candidate']['policy']='pathwise'
    write(src/'pathwise.plan.json',old)
if __name__=='__main__':generate(Path(sys.argv[1]))