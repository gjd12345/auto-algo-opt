"""Synthesize a short conditional sequence of terminal search operators."""
import json,sys
from time import perf_counter
from pathlib import Path
from math import fsum
from . import segments,triple,cycle,residual,chains,bounded
from .closure import close
from .sample import sample
from .search import write
from postmid.audit import scalar
from postmid.develop import prepare_instance_arrays

def measure_length(paths,d):
    return fsum(float(d[i,j]) for r in paths for i,j in zip(r,r[1:]))

def action(paths,arrays,a):
    d,w,q=arrays
    if a=='G':
        z,saved,_=bounded.improve(paths,d,w,q)
        return z,saved
    if a in ('B','D'):
        z,saved,_=chains.improve(paths,d,w,q,2,a=='B')
        return z,saved
    if a=='R':
        z,saved,_=residual.improve(paths,d,w,q)
        return z,saved
    if a=='C':
        z,saved,_=cycle.improve(paths,d,w,q)
        return z,saved
    if a=='T':return triple.improve(paths,d)
    if a=='L':
        z=close(paths,d,w,q,'L')
        return z,measure_length(paths,d)-measure_length(z,d)
    z,saved,_,_=segments.improve(paths,d,w,q,int(a))
    return z,saved

def execute(paths,arrays,policy,deadline=float('inf'),margin=.0004):
    start=perf_counter()
    fixed=isinstance(policy,str)
    if fixed:node=policy
    else:
        left=deadline-start-margin
        feasible=[int(ms) for ms in policy['plans'] if int(ms)<=left*1000]
        node=policy['plans'][str(max(feasible))] if feasible else None
    code=''
    gains=[]
    while node:
        if fixed:a=node[0]
        else:a=node['op']
        if not a:break
        last=False
        if not fixed and (not node or perf_counter()+node.get('required',policy['limits'][a])+margin>deadline):
            if 'reserve' not in policy:break
            from .reserve import lookup
            a=lookup(policy['reserve'],code,len(arrays[1])-1,deadline-perf_counter()-margin)
            if not a:break
            last=True
        if a=='G' and code.endswith('G') and gains[-1]==0.:
            nxt,gain=paths,0.
        elif a=='G':
            nxt,gain,_=bounded.improve(paths,*arrays,deadline=deadline-margin)
        else:
            nxt,gain=action(paths,arrays,a)
        improved=gain>1.e-7
        if improved:paths=nxt
        gains.append(float(gain) if improved else 0.)
        code+=a
        if last:break
        node=node[1:] if fixed else node['branches'][int(improved)]
    return paths,code,gains

def available(prefix,alphabet='T48L'):
    actions=[a for a in alphabet if a not in prefix
            and not (a in '48' and any(t in prefix for t in '48'))
            and not (a in 'CRBDG' and any(t in prefix for t in 'CRBDG'))]
    if 'G' in alphabet and prefix.endswith('G') and prefix.count('G')<4:
        actions.append('G')
    return actions

def samples(folder,split):
    if split=='train':
        sources=[(folder/x/'paired.jsonl',g,n,'strong/recent') for x,g,n in [('order',9350719,24),('branch',9350720,48)]]
    else:sources=[(folder/'data/interaction.jsonl',9350715,96,'recent')]
    for f,g,n,key in sources:
        cases=sample(g,n)
        for x in map(json.loads,f.read_bytes().splitlines()):
            if x['name']==key:
                yield g,x['i'],cases[x['i']],x['r']

def record(case,arrays,r,alphabet='T48L'):
    cache={}
    results={}
    def explore(paths,value,prefix):
        for a in available(prefix,alphabet):
            key=(tuple(tuple(row) for row in paths),a)
            if key not in cache:
                start=perf_counter()
                new,gain=action(paths,arrays,a)
                elapsed=perf_counter()-start
                newcost=scalar(case,new)
                assert abs(value-newcost-gain)<1.e-7
                cache[key]=(new,newcost,elapsed)
            new,newcost,elapsed=cache[key]
            if a=='G' and prefix.endswith('G') and results[prefix]['gain']==0.:
                elapsed=0.
            if newcost>=value-1.e-7:new,newcost=paths,value
            results[prefix+a]=dict(gain=value-newcost,elapsed=elapsed)
            explore(new,newcost,prefix+a)
    explore(r['solution'],r['length'],'')
    return results,len(cache)

def train(folder,dest,alphabet='T48L'):
    dest.mkdir()
    rows=[]
    with (dest/'training.jsonl').open('x') as f:
        for g,i,case,r in samples(folder,'train'):
            arrays=prepare_instance_arrays(case)
            if not rows:
                for a in alphabet:action(r['solution'],arrays,a)
            z,count=record(case,arrays,r,alphabet)
            out=dict(g=g,i=i,n=case['size'],base=r['length'],steps=z,evaluations=count)
            f.write(json.dumps(out)+'\n')
            rows.append(out)
    assert len(rows)==72
    limits={a:max(v['elapsed'] for row in rows for k,v in row['steps'].items() if k[-1]==a)
            for a in alphabet}
    plans={}
    for ms in (4,8,12,15,20):
        tree=fit(rows,limits,ms/1000,alphabet=alphabet)
        plans[str(ms)]=tree
        print(ms,round(tree['gain'],3),round(tree['seconds'],4),describe(tree))
    print('limits',limits,'evals',sum(r['evaluations'] for r in rows))
    write(dest/'policy.json',dict(limits=limits,plans=plans,largest=210))

def fit(rows,limits,remaining,prefix='',alphabet='T48L'):
    best=dict(op='',gain=0.,seconds=0.,count=len(rows))
    if not rows:return best
    for a in available(prefix,alphabet):
        if limits[a]>remaining:continue
        p=prefix+a
        z=[r['steps'][p] for r in rows]
        children=[fit([r for r,x in zip(rows,z) if bool(x['gain'])==flag],
                limits,remaining-limits[a],p,alphabet) for flag in (False,True)]
        gain=fsum([x['gain'] for x in z]+[x['gain'] for x in children])
        cost=fsum([x['elapsed'] for x in z]+[x['seconds'] for x in children])
        if gain>best['gain']+1.e-7 or (abs(gain-best['gain'])<=1.e-7 and cost<best['seconds']):
            best=dict(op=a,gain=gain,seconds=cost,count=len(rows),branches=children)
    return best

def describe(tree):
    return tree['op']+'('+','.join(describe(t) for t in tree['branches'])+')' if tree['op'] else '-'

def emit_plan(dest,policy,records,base):
    if base['structure']!='strong' or base['policy']!='recent':
        raise ValueError('training records require the original adaptive CVRP policy')
    n=len(records)
    plan=dict(task='cvrp',version=1,seconds=.25,rounds=1000,model_calls=0,archives=n,
              candidate=dict(base,compiled=True,policy='conditional',finish=policy),
              terminal_evaluations=sum(r['evaluations'] for r in records))
    write(dest,plan)

def from_archive(root,dest,alphabet='T48L'):
    # Explicitly require the same archived base policy on both sources.
    configs=[]
    for src in ['order','branch']:
        protocol=json.loads((root/src/'protocol.json').read_bytes())
        configs.append(next(x for x in protocol['candidates'] if x['policy']=='recent'))
    if configs[0]!=configs[1]:raise ValueError('incompatible source policies')
    train(root,dest,alphabet)
    emit_plan(dest/'winner.plan.json',json.loads((dest/'policy.json').read_bytes()),
              list(map(json.loads,(dest/'training.jsonl').read_bytes().splitlines())),configs[0])

def warm(case):
    arrays=prepare_instance_arrays(case)
    n=len(arrays[1])-1
    tiny=[[0,j,0] for j in range(1,n+1)]
    for a in '8TLCRBG':action(tiny,arrays,a)
    from . import progressive
    progressive.improve(tiny,*arrays,mode='boundary',chunk=16)

if __name__=='__main__':from_archive(*map(Path,sys.argv[1:]))