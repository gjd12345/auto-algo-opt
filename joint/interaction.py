"""Pre-specified interaction, deployment and selector comparisons using shared solves."""
from pathlib import Path
import hashlib,json,random,sys
from .search import key,write,deploy
from .sample import sample
from .value import panel
from . import routing

def digest(p):return hashlib.sha256(p.read_bytes()).hexdigest()
def read(p):return json.loads(p.read_bytes())
def signature(c):
    return hashlib.sha256(json.dumps([c['customer_coordinates'],c['demands']]).encode()).hexdigest()

def plan(folder):
    named={c['policy']:c for c in panel()}
    read_plan=lambda k:read(folder/(k+'.plan.json'))
    selected={}
    for k in ['gain','penalized','shrunk','piecewise_gain','piecewise_penalized','piecewise_shrunk']:
        p=read_plan(k)
        assert p['seconds']==.25 and p['rounds']==1000
        selected[k]=[p['candidate']['policy'],p['over120']['policy']]
        assert p['candidate']==named[selected[k][0]] and p['over120']==named[selected[k][1]]
    for k in ['recent','classic','graph12','graph12classic','direct','reduced']:
        selected[k]=[k,k]
    return dict(n=96,seed=88179,generator=9350715,order=92317,seconds=.25,rounds=1000,
         primary='graph12 - recent : positive if graph12 shorter',
         comparisons=[['graph12','recent'],['graph12classic','classic'],
                     ['piecewise_gain','recent'],['direct','graph12'],['reduced','graph12'],
                     ['graph12','classic'],['recent','classic']],
         interaction='(recent - graph12) - (classic - graph12classic), normalized by classic total',
         inference='balanced paired percentile 10000, 24 cells; signed rank Holm eight including interaction; paired per instance',
         bootstrap=84531,arms=selected,configs=named,
         files={str(p):digest(p) for p in [*sorted(Path('joint').glob('*.py')),
                     Path('agent_skill_loop/interface_design/cvrp_sisr_v2.py'),
                     Path('agent_skill_loop/interface_design/_sisr_v2_kernels.py'),
                     *sorted(folder.glob('*.plan.json'))]})

def run(root):
    cfg=plan(root/'race')
    cases=sample(cfg['generator'],cfg['n'])
    from postmid.gate import fresh,suite
    from postmid.rank_holdout import third
    previous=routing.cases('cvrp')+suite()+fresh()+third()
    for seed,n in [(9350701,312),(9350702,48),(9350711,24),(9350712,24),(9350713,24),(9350714,48)]:
        previous+=sample(seed,n)
    assert len(set(map(signature,previous+cases)))==len(previous)+len(cases)
    cfg['case_hashes']=list(map(signature,cases))
    cfg['previous']=len(previous)
    write(root/'interaction.protocol.json',cfg)
    routing.warm('cvrp')
    ids=list(range(len(cases)))
    rng=random.Random(cfg['order'])
    rng.shuffle(ids)
    with (root/'interaction.jsonl').open('x') as f:
        for j,i in enumerate(ids):
            side=int(cases[i]['size']>120)
            order=sorted(set(v[side] for v in cfg['arms'].values()))
            rng.shuffle(order)
            start=[]
            for name in order:
                p=dict(version=1,candidate=cfg['configs'][name],task='cvrp',seconds=.25,rounds=1000)
                r=deploy(p,cases[i],cfg['seed'])
                start.append(r['initial'])
                f.write(json.dumps(dict(i=i,name=name,r=r),allow_nan=False)+'\n')
                f.flush()
            assert max(start)-min(start)<1.e-7
            if (j+1)%16==0:print(j+1,flush=True)
if __name__=='__main__':run(Path(sys.argv[1]))
