"""Independent evidence joins. Run offline against the existing release."""
from .rank_holdout import third
from .gate import fresh
from .confirm import suite,freeze,methods,dev
from .audit import scalar
from .fleet_summary import audit
from tools.eval_bilevel_v3 import load_suite
from pathlib import Path
import subprocess,hashlib,json,csv,sqlite3,sys,zipfile,gzip,math
import numpy as np

def validate(d):
    r=d/'results'
    w=d/'extension'
    read=lambda p:json.loads(p.read_bytes())
    rows=lambda p:[json.loads(x) for x in p.read_bytes().splitlines()]
    h=lambda p:hashlib.sha256(p.read_bytes()).hexdigest()
    proof={}
    old=(d/'SHA256SUMS.txt').read_text(encoding='utf8').splitlines()
    assert all(h(d/x[66:])==x[:64] for x in old)
    for x in csv.DictReader((d/'checks/baseline-hashes.csv').open(encoding='utf-8-sig')):
        assert h(Path(x['Path']))==x['Hash'].lower()
    with zipfile.ZipFile(d/'baseline/materials.zip') as z:
        for x in csv.DictReader((d/'baseline/materials.csv').open(encoding='utf-8-sig')):
            assert hashlib.sha256(z.read(x['path'])).hexdigest()==x['sha256']
    for repo in ('auto-algo-opt','fudan-master-thesis'):
        saved=(d/'baseline'/(repo+'.status')).read_text('utf-8-sig').splitlines()
        current=subprocess.check_output(['git','--no-optional-locks','-C',str(d.parent/repo),
             'status','--porcelain=v2','--branch','-uall']).decode().splitlines()
        assert saved==current
    for p,y in read(d/'source-sha256.json').items():assert h(Path(p))==y
    proof['snapshot']=len(old)
    assert read(r/'matched/freeze.json')==freeze()
    plan=read(r/'confirm/frozen.json')
    assert plan['roster']==methods(r/'matched') and plan['version']==freeze()
    assert plan['suite']==hashlib.sha256(json.dumps(suite()).encode()).hexdigest()
    for p,y in plan['files'].items():assert h(Path('postmid')/p)==y
    assert h(Path('postmid/gate.py'))==read(r/'gate/plan.json')['fingerprint']
    for p,y in read(w/'protocol.json')['files'].items():assert h(Path('postmid')/(p+'.py'))==y
    sets=[dev(),suite(),fresh(),third()]
    unique={json.dumps([c['customer_coordinates'],c['demands']]) for group in sets for c in group}
    assert len(unique)==102
    proof['distinct_cases']=len(unique)
    budgets={}
    for a in 'BCDE':
        calls=0
        for seed in freeze()['seeds']:
            folder=r/'matched'/(a+str(seed))
            z=read(folder/'winner.json')
            db=sqlite3.connect((folder/'calls.db').resolve().as_uri()+'?mode=ro',uri=True)
            records=list(db.execute('select id,status from requests order by id'))
            db.close()
            assert [x[0] for x in records]==list(range(1,z['n']+1))
            assert all(json.loads(x[1])['usage']['status']==200 for x in records)
            assert z['cpu']<=60 and z['count']<=26 and len(records)<=100
            calls+=len(records)
            archive=rows(folder/'scores.jsonl')
            assert len(archive)==z['count']+2
            for x in archive:
                assert [v['i'] for v in x['rows']]==(freeze()['selection'] if x['source']=='select' else
                            freeze()['fit'][:3] if x['source']=='pilot' else freeze()['fit'])
                assert abs(sum(scalar(sets[0][v['i']],v['routes']) for v in x['rows'])-x['loss'])<1e-7
            key=lambda x:(x['m'],x['program'])
            shortlist=sorted([x for x in archive[:-2] if x['source']!='pilot'],key=lambda x:x['loss'])[:2]
            assert list(map(key,shortlist))==list(map(key,archive[-2:]))
            assert key(min(archive[-2:],key=lambda x:x['loss']))==key(z)
        budgets[a]=calls
    proof['requests']=budgets
    for p,cases,n in [(r/'confirm/raw.jsonl',sets[1],1200),(r/'gate/new.jsonl',sets[2],72),(w/'third.jsonl',sets[3],120)]:
        data=rows(p)
        assert len(data)==n==len(set((x['name'],x['i'],x.get('sec',.25)) for x in data))
        for x in data:
            assert x['strict']==(x.get('return_s',x.get('end',x['elapsed']))<=x.get('sec',.25))
            assert x['loss']==(x['length'] if x['strict'] else x['penalty'])
            assert abs(min(scalar(cases[x['i']],v['routes']) for v in x['records'])-x['length'])<1e-7
        proof[p.name]=[len(data),sum(x['strict'] for x in data)]
    cases={x['instance_id']:x for x in load_suite('cvrp','cvrp_ext_cvrplib_x_100')['instances']}
    for p in ['public','bounded','rescue']:
        data=rows(r/'fleet'/(p+'.jsonl'))
        for row in data:
            if 'routes' in row:assert audit(cases[row['case']],row['routes'])==row.get('objective',row.get('length',row.get('cost')))
        proof[p]=[len(data),sum(x['strict'] for x in data)]
    panel=rows(r/'cvrp1/cross.jsonl')
    loss=lambda m,j:sum(x['loss'] for x in panel if x['m']==m and x['j']==j)
    D=np.array([loss(m,0) for m in range(18)])
    V=np.array([min(loss(m,j) for j in range(5) if loss(m,j)>0) for m in range(18)])
    G=D-V
    assert np.allclose(V-V.min(),np.max(G[None,:]-G[:,None]-(D[None,:]-D[:,None]),axis=1))
    proof['tolerance']=[dict(tol=p,models=np.where(D<=D.min()*(1+p))[0].tolist(),
             regret=(V[D<=D.min()*(1+p)]-V.min()).tolist()) for p in [0,.005,.01,.02]]
    proof['matrix']=[dict(m=m,D=D[m],V=V[m],G=G[m],rank=int(sum(D<D[m])+1),poolrank=int(sum(V<V[m])+1)) for m in range(18)]
    assert len(read(w/'factorial.json'))==144
    for p in ['anchors','missing']:
        data=rows(w/(p+'.jsonl'))
        for x in data:assert abs(scalar(sets[0][x['i']],x['routes'])-x['loss'])<1e-7
        proof[p]=len(data)
    for p in ['new','dev']:
        a=rows(r/'tsp/new.jsonl') if p=='new' else read(r/'tsp/dev.json')['data']
        assert all(sorted(x['tour'])==list(range(len(x['tour']))) for x in a)
        proof['tsp_'+p]=len(a)
    obp=read(r/'obp/new.json')
    assert len(obp)==768
    with gzip.open(r/'obp/new.gz','rt') as f:
        traces=[json.loads(x) for x in f]
    assert len(traces)==len(obp)
    for x,z in zip(obp,traces):
        assert z['label']==x['label'] and x['id']==z['id'] and x['bins']==max(z['assignments'])+1
    proof['obp']=len(obp)
    with (w/'validation.json').open('x') as f:json.dump(proof,f,indent=1)
    print({k:v for k,v in proof.items() if k!='matrix'})
if __name__=='__main__':validate(Path(sys.argv[1]))
