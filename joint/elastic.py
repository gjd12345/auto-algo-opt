"""Joint selection of a terminal search structure and a priority for its interruptible last action."""
from pathlib import Path
from time import perf_counter
from math import fsum
import json,random,sys
from .program import samples,prepare_instance_arrays,action,scalar,measure_length
from .progressive import improve
from .search import write

priorities=['boundary','short','external','natural','detour']
options={'':'T48','4':'T','8':'T','4T':'L','8T':'L'}
guard=.0006

def profile_case(c,r,rand):
    arr=prepare_instance_arrays(c)
    table={}
    cache={}
    def visit(p,z,cost):
        sig=tuple(tuple(x) for x in z)
        if sig not in cache:
            data={}
            seq=priorities.copy()
            rand.shuffle(seq)
            expected=None
            for order in seq:
                events=[]
                new,gain,_=improve(z,*arr,mode=order,chunk=16,trace=events)
                if expected is None:expected=gain
                assert abs(gain-expected)<1.e-7 and abs(scalar(c,new)+gain-cost)<1.e-7
                data[order]=[(e[3],e[2]) for e in events]
            cache[sig]=data
        row=dict(trace=cache[sig],steps={})
        table[p]=row
        for a in options.get(p,''):
            start=perf_counter()
            nxt,gain=action(z,arr,a)
            dt=perf_counter()-start
            assert abs(scalar(c,nxt)+gain-cost)<1.e-7
            if gain<=1.e-7:nxt,gain=z,0.
            row['steps'][a]=dict(gain=gain,time=dt)
            visit(p+a,nxt,cost-gain)
    visit('',r['solution'],r['length'])
    return table,len(cache)

def terminal(rows,prefix,budget):
    # Each row holds a fixed input, its currently observable prefix and elapsed cost.
    best=None
    for order in priorities:
        gains=[]
        used=[]
        for r,t in rows:
            events=r['table'][prefix]['trace'][order]
            v=dt=prev=0.
            if t+.0009<=budget:
                for j,(s,g) in enumerate(events):
                    if j and t+dt+max(.00015,1.3*prev)>=budget:break
                    if t+s>budget:break
                    prev=s-dt if j else 0.
                    v,dt=g,s
            gains.append(v)
            used.append(dt)
        trial=dict(op='P',order=order,gain=fsum(gains),time=fsum(used),support=len(rows))
        if best is None or trial['gain']>best['gain']+1.e-7:
            best=trial
    return best

def fit(rows,prefix,budget,min_support=5):
    leaf=terminal(rows,prefix,budget)
    best=leaf
    if len(rows)<min_support:return best
    for a in options.get(prefix,''):
        z=[r['table'][prefix]['steps'][a] for r,t in rows]
        if any(t+x['time']>budget for (_,t),x in zip(rows,z)):continue
        branches=[fit([(r,t+x['time']) for (r,t),x in zip(rows,z) if int(x['gain']>0)==j],
                      prefix+a,budget,min_support) for j in (0,1)]
        value=fsum([x['gain'] for x in z]+[x['gain'] for x in branches])
        clock=fsum([x['time'] for x in z]+[x['time'] for x in branches])
        if value>best['gain']+1.e-7 or (abs(value-best['gain'])<=1.e-7 and clock<best['time']):
            best=dict(op=a,branches=branches,gain=value,time=clock,order=leaf['order'],
                      required=max(x['time'] for x in z),support=len(rows))
    return best

def show(tree):
    if tree['op']=='P':return tree['order']
    return tree['op']+'('+','.join(show(t) for t in tree['branches'])+')'

def execute(paths,arrays,policy,deadline):
    budget=deadline-perf_counter()-guard
    choices=[int(k) for k in policy['elastic'] if int(k)/1000<=budget]
    if not choices:return paths,'',[]
    node=policy['elastic'][str(max(choices))]
    code=''
    gains=[]
    while node['op']!='P':
        if perf_counter()+node['required']+guard>deadline:break
        a=node['op']
        z,g=action(paths,arrays,a)
        if g>1.e-7:paths=z
        code+=a
        gains.append(max(0.,g))
        node=node['branches'][int(g>1.e-7)]
    if perf_counter()+guard+.0009<deadline:
        z,g,_=improve(paths,*arrays,mode=node['order'],deadline=deadline-guard,chunk=16)
        if g>1.e-7:paths=z
        gains.append(max(0.,g))
        code+='@'+node['order']
    return paths,code,gains

def train(root,dest):
    dest.mkdir()
    rand=random.Random(714187)
    log=[]
    with (dest/'curves.jsonl').open('x') as f:
        for g,i,c,r in samples(root,'train'):
            if not log:
                arr=prepare_instance_arrays(c)
                for a in '8TL':action(r['solution'],arr,a)
                improve(r['solution'],*arr,mode='boundary',chunk=16)
            table,n=profile_case(c,r,rand)
            row=dict(g=g,i=i,n=c['size'],table=table,unique=n)
            f.write(json.dumps(row)+'\n')
            log.append(row)
    trees={}
    for ms in (4,6,8,10,12,14,15,16,18,20):
        tree=fit([(r,0.) for r in log],'',ms/1000)
        trees[str(ms)]=tree
        print(ms,round(tree['gain'],3),round(tree['time'],3),show(tree))
    base=json.loads((root/'order/protocol.json').read_bytes())['candidates'][0]
    assert base['policy']=='recent'
    write(dest/'winner.plan.json',dict(version=1,task='cvrp',candidate=dict(base,policy='elastic',
          finish=dict(largest=210,elastic=trees)),seconds=.25,rounds=1000,model_calls=0,
          training_cases=len(log),profiles=sum(x['unique'] for x in log)*len(priorities)))
if __name__=='__main__':train(*map(Path,sys.argv[1:]))