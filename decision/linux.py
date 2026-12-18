from .data import *
from paired import linux
import sys, time

def sha(p):return hashlib.sha256(p.read_bytes()).hexdigest()
def lock():
    from .design import best,load
    path=OUT/'lock.json'
    assert not path.exists()
    plans={}
    for task in ('cvrp','tsp'):
        rows=load(task,'select')
        assert len(rows)==6
        r=best(rows)
        p=r['plan']
        assert p['use']=='always' and all(r['costs']) and r['score']<1
        plans[task]={**frozen(task),'new':p}
        print(task,p['name'],r['score'])
    linux.BASE=OUT
    linux.stage()
    files=list((OUT/'lib').rglob('*.py'))+list((ROOT/'decision').glob('*.py'))+list((ROOT/'paired').glob('*.py'))+list(OUT.glob('*-select-??.json'))
    write(path,dict(seed=71835391,plans=plans,sources={str(p.relative_to(ROOT.parent)):sha(p) for p in files}))
    print(sha(path))
def deploy(task,name):
    linux.BASE=OUT
    spec=read(OUT/'lock.json')
    for k,h in spec['sources'].items():assert sha(ROOT.parent/k)==h,k
    out=OUT/f'{task}-{name}.json'
    assert not out.exists()
    entry=spec['plans'][task][name]
    assert entry is not None
    panel=cases(task,'confirm')
    t=time.perf_counter()
    rows=linux.evaluate(task,entry,panel,141)
    valid(panel,rows)
    write(out,rows)
    print(task,name,len(rows),time.perf_counter()-t)
if __name__=='__main__':
    if sys.argv[1]=='lock':lock()
    else:deploy(*sys.argv[1:])