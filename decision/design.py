"""Bounded incremental design. Run fixed, train and select in order."""
from .create import *
from .solver import evaluate
import sys,time
def run(task,stage,plans):
    panel=cases(task,'train' if stage=='fixed' else stage)
    records=[]
    start=time.perf_counter();cpu=time.process_time()
    for j,p in enumerate(plans):
        file=OUT/f'{task}-{stage}-{j:02}.json'
        if file.exists():
            r=read(file)
            assert digest(r['plan'])==digest(p)
        else:
            before=time.perf_counter();c=time.process_time()
            rows=evaluate(task,p,panel,rounds=12 if stage=='fixed' else None)
            costs=valid(panel,rows,stage!='fixed')
            ref=records[0]['costs'] if records else costs
            assert all(ref)
            score=sum(a/b if a else 10 for a,b in zip(costs,ref))/len(ref)
            r=dict(plan=p,rows=rows,costs=costs,score=score,wall=time.perf_counter()-before,cpu=time.process_time()-c)
            write(file,r)
        records.append(r)
        print(j,p['name'],round(r['score'],6),r['costs'],[x['rounds'] for x in r['rows']],flush=True)
    print('wall/cpu',time.perf_counter()-start,time.process_time()-cpu)
    return records
def grid(task):
    bank=build(task)
    write(OUT/f'{task}-bank.json',bank)
    return [dict(**rule,structure=i,name=str(i)+'-'+rule['rule'],solver_config=c.to_dict(),use='always')
        for i,c in enumerate(structures(task)) for rule in bank['rules']]
def load(task,stage):
    return [read(p) for p in sorted(OUT.glob(f'{task}-{stage}-??.json'))]
if __name__=='__main__':
    task,stage=sys.argv[1:]
    if stage=='fixed':run(task,stage,grid(task))
def best(rs):return min(rs,key=lambda r:r['score'])
def schedule(p,k):return dict(p,use=k,name=p['name']+'-'+k)
def train(task):
    fixed=load(task,'fixed')
    assert len(fixed)==24
    slate=[]; signals=[]
    for i in range(4):
        group=fixed[6*i:6*i+6]
        a=group[0];b=best(group[1:])
        slate.extend([a['plan'],b['plan']])
        gain=max(0,a['score']-b['score'])
        rate=sum(r['score']<a['score'] for r in group[1:])/5
        distinct=len({tuple(r['costs']) for r in group})
        sec=sum(x['elapsed'] for r in group for x in r['rows'])
        signals.append(dict(i=i,neutral=a['score'],potential=gain,hits=rate,outcomes=distinct,
            efficiency=gain/sec,proxy=a['score']-gain*(1+rate*(distinct-1)/5)))
    order=sorted(range(4),key=lambda i:signals[i]['proxy'])
    write(OUT/f'{task}-signals.json',signals)
    for i in order:
        if signals[i]['outcomes']>1:
            slate.append(schedule(slate[2*i+1],'revisit'))
    if task=='cvrp':
        from .vehicle import plans
        bank=plans()
        bank.append(dict(bank[2],adaptive=False,name='neutral_finish'))
        slate.extend(dict(name=v['name'],vehicle=v) for v in bank)
    else:
        for r in fixed[1:6]:
            if r['plan'] not in slate:slate.append(r['plan'])
    for i in dict.fromkeys([0]+order):
        if len(slate)<18:slate.append(schedule(slate[2*i+1],'early'))
    assert len(slate)<=18
    run(task,'train',slate)
if __name__=='__main__' and stage=='train':train(task)
def select(task):
    rs=load(task,'train')
    assert len(rs)==18
    slate=[rs[0]['plan']]
    def add(pred):
        pool=[r for r in rs if r['plan'] not in slate and pred(r['plan'])]
        if pool:slate.append(best(pool)['plan'])
    add(lambda p:p.get('structure')==0)
    add(lambda p:p.get('structure',0)>0)
    if task=='cvrp':
        for n in ['adaptive','pathwise','neutral_finish']:
            add(lambda p:p['name']==n)
    else:
        add(lambda p:p.get('structure')==0)
        add(lambda p:p.get('structure',0)>0)
        add(lambda p:p['use']!='always')
    assert len(slate)==6
    run(task,'select',slate)
if __name__=='__main__' and stage=='select':select(task)
