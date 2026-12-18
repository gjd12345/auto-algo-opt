"""Cross-check costs and areas with independent scalar formulas, no service."""
from .gate import fresh,suite,dev
from .fleet_summary import audit
from tools.eval_bilevel_v3 import load_suite
from pathlib import Path
import sys,json,math
def rows(path):
    for l in path.read_bytes().splitlines():yield json.loads(l)
def scalar(c,sol):
    points=[c['depot']]+c['customer_coordinates']
    assert sorted(i for p in sol for i in p[1:-1])==list(range(1,len(points)))
    assert all(p[0]==p[-1]==0 and sum(c['demands'][i-1] for i in p[1:-1])<=c['capacity'] for p in sol)
    return math.fsum(math.dist(points[i],points[j]) for p in sol for i,j in zip(p,p[1:]))
def check(root):
    count={}
    seen=set()
    for name,cases in [('confirm/raw',suite()),('gate/new',fresh()),('dev',dev())]:
        ids={json.dumps([c['customer_coordinates'],c['demands']]) for c in cases}
        assert len(ids)==len(cases) and not seen&ids
        seen|=ids
        n=0
        if name=='dev':
            for file in (root/'matched').glob('*/scores.jsonl'):
                for a in rows(file):
                    for x in a['rows']:
                        assert abs(scalar(cases[x['i']],x['routes'])-x['loss'])<1e-7
                        n+=1
        else:
            for x in rows(root/(name+'.jsonl')):
                for rec in x['records']:
                    assert abs(scalar(cases[x['i']],rec['routes'])-rec['length'])<1e-7
                    n+=1
                assert x['length']==min(r['length'] for r in x['records'])
        count[name]=n
    cases={c['instance_id']:c for c in load_suite('cvrp','cvrp_ext_cvrplib_x_100')['instances']}
    old={r['case']:r for r in rows(root/'fleet/public.jsonl') if r['mode']=='original'}
    b=list(rows(root/'fleet/bounded.jsonl'))
    for r in rows(root/'fleet/rescue.jsonl'):
        if 'cost' in r:assert audit(cases[r['case']],r['routes'])==r['cost']
    count['fleet']={}
    for group in ('all','failed','common'):
        a=[r for r in b if group=='all' or group=='failed' and 'failure' in old[r['case']] or group=='common' and old[r['case']]['strict']]
        count['fleet'][group]=dict(n=len(a),strict=sum(r['strict'] for r in a),cost=sum(r['length'] for r in a),
            reference=sum(old[r['case']]['reference'] for r in a),original=sum(old[r['case']]['loss'] for r in a))
    with (root/'audit.json').open('x') as f:json.dump(count,f)
    print(count)
if __name__=='__main__':check(Path(sys.argv[1]))
