"""Bind the local evidence to the physical request ledgers. No network or API key needed."""
import sys
from .rounds import *
from .grade import suite,LOCK
from zipfile import ZipFile,ZIP_DEFLATED
def verify():
    counts=collections.Counter()
    for task in CAP:
        for seed in SEEDS:
            for arm in ARMS:
                d=BASE/f'{task}-{arm}-{seed}'
                with sqlite3.connect(d/'budget.sqlite3') as db:
                    rows=db.execute('select slot_index,state,content from attempts order by slot_index').fetchall()
                assert [i for i,_,_ in rows]==list(range(1,CAP[task]+1))
                for i,state,content in rows:
                    req=read(d/f'{i:03d}-request.json')
                    resp=read(d/f'{i:03d}-response.txt')
                    assert req['model']==resp['model']==LOCK['model']
                    assert req['seed']==(seed*1009+i)%2147483647
                    assert req['temperature']==LOCK['temperature'] and req['max_tokens']==LOCK['max_tokens']
                    assert state=='response' and content==resp['choices'][0]['message']['content']
                    counts['requests']+=1
                for stage,pattern in [('dev','*-eval-*.json'),('select','select-*.json')]:
                    cases=suite(task,stage)
                    for path in d.glob(pattern):
                        rs=read(path)['records']
                        counts[stage+'_batches']+=1
                        assert len(rs) in ([2,4] if stage=='dev' else [6])
                        for case,r in zip(cases,rs):
                            counts[stage+'_rows']+=1
                            if r['valid']:
                                assert check(case[:3],r['solution'])==r['cost']
                                counts[stage+'_valid']+=1
                assert hashlib.sha256((d/'winner.json').read_bytes()).hexdigest()==read(BASE/'finalists.json')[d.name]
    print(counts)
    write(BASE/'audit-counts.json',counts)
def pack():
    files=[p for p in BASE.rglob('*') if p.is_file() and p.relative_to(BASE).parts[0] not in ('lib','jobs','agent_artifacts')
          and p.name not in ('mux.json','a.json','b.json','selection.json','evaluation.json','reference.json','SHA256SUMS')
          and not p.name.endswith(('.lock','-shm','-wal','.part'))]
    assert len([f for f in files if f.name.endswith('-response.txt')])==960
    manifest=BASE/'SHA256SUMS'
    manifest.write_text(''.join(hashlib.sha256(p.read_bytes()).hexdigest()+'  '+p.relative_to(BASE).as_posix()+'\n' for p in sorted(files)),encoding='utf8')
    out=BASE.parent/'DeepSeek-960-local.zip'
    with ZipFile(out,'x',ZIP_DEFLATED,compresslevel=5) as z:
        for p in [*files,manifest]:z.write(p,p.relative_to(BASE).as_posix())
        for p in (ROOT/'paired').glob('*'):
            if p.is_file():z.write(p,'paired/'+p.name)
    with ZipFile(out) as z:assert z.testzip() is None
    print(len(files),out.stat().st_size,hashlib.sha256(out.read_bytes()).hexdigest())
if __name__=='__main__':
    verify()
    if '--pack' in sys.argv:pack()