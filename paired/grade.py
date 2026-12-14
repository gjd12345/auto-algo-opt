"""Offline selection and deployment. Never imports any API client or sends prompts."""
import sys, time
from .protocol import *
from .linux import evaluate
from finalbench.data import load,reference,names,opt,root
LOCK=read(ROOT/'paired/lock.json')
def suite(task,stage):
    if stage=='public':
        prev=read(ROOT/'finalbench/lock.json')
        for n,(_,digest) in prev['inputs'].items():
            if hashlib.sha256((root/n).read_bytes()).hexdigest()!=digest:raise ValueError(n)
        return [(*load(n),prev['jobs'][n]) for n in (names if task=='cvrp' else opt)]
    cases=panel(task,stage)
    assert hashlib.sha256(json.dumps(cases,ensure_ascii=False,sort_keys=True,allow_nan=False).encode()).hexdigest()==LOCK[task][stage]
    return cases
def run(task,entry,stage,path):
    cases=suite(task,stage)
    if path.exists():
        record=read(path)
        assert entry==record['entry'] and stage==record['stage']
        return record['records']
    start=time.perf_counter()
    try:
        rows=evaluate(task,entry,cases)
        assert len(rows)==len(cases)
    except Exception as e:
        rows=[dict(error=type(e).__name__+': '+str(e)[:500]) for _ in cases]
    for i,(r,(xy,w,q,b)) in enumerate(zip(rows,cases)):
        r.update(valid=False,budget=b,n=len(xy)-int(w is not None),case=i)
        if stage=='public':
            r['name']=list(names if task=='cvrp' else opt)[i]
            r['reference'],r['ref_fleet']=reference(r['name'])
        try:
            val=check((xy,w,q),r['solution'])
            r.update(cost=val,valid=True,fleet=len(r['solution']) if w is not None else None)
            if not 0<=r['elapsed']<=b:r['error']='late'
        except Exception:r.setdefault('error','invalid certificate')
    write(path,dict(stage=stage,task=task,entry=entry,records=rows,wall=time.perf_counter()-start))
    print(path.name,values(rows),flush=True)
    return rows
def finalists(d,arm):
    data=entries(d,arm)
    seen=set()
    for e in sorted(data,key=lambda e:e['dev_metrics']['score']):
        source=e.get('program',e.get('source'))
        if source in seen or not e.get('solver_config',{}).get('evolvable',True):continue
        seen.add(source)
        yield e
        if len(seen)==3:return
def grade(task,arm,seed,stage):
    if arm=='classic':
        return run(task,{},stage,BASE/f'{task}-{stage}-classic.json')
    d=BASE/f'{task}-{arm}-{seed}'
    if stage=='select':
        if arm=='guided':
            state=read(d/'checkpoint_state.json')
            assert state['search_complete'] and state['budget']['total_used']==CAP[task]
        else:assert len(read(d/'direct.json')['history'])==CAP[task]
        base=values(read(BASE/f'{task}-select-classic.json')['records'])
        assert all(base)
        pool=[]
        for j,e in enumerate(finalists(d,arm)):
            rows=run(task,e,'select',d/f'select-{j}.json')
            pool.append(dict(entry=e,score=score(rows,base),index=j))
        out=dict(candidates=pool,winner=min(pool,key=lambda r:r['score']) if pool else None)
        file=d/'winner.json'
        if file.exists():assert read(file)==out
        else:write(file,out)
    else:
        manifest=read(BASE/'finalists.json')
        e=read(d/'winner.json')['winner']
        assert manifest[d.name]==hashlib.sha256((d/'winner.json').read_bytes()).hexdigest()
        if e:run(task,e['entry'],stage,d/(stage+'.json'))
def freeze():
    m={}
    for task in CAP:
        for arm in ARMS:
            for s in SEEDS:
                d=BASE/f'{task}-{arm}-{s}'
                m[d.name]=hashlib.sha256((d/'winner.json').read_bytes()).hexdigest()
    file=BASE/'finalists.json'
    if file.exists():assert read(file)==m
    else:write(file,m)
if __name__=='__main__':
    if not __debug__:raise SystemExit()
    if sys.argv[1]=='freeze':freeze()
    else:
        task,arm,seed=sys.argv[1:4]
        for stage in sys.argv[4:]:grade(task,arm,int(seed),stage)