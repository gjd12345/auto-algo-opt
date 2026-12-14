"""Frozen comparison. No fitting, no lookahead. Identical submissions run once."""
from pathlib import Path
from .sample import sample
from .search import write, deploy, backend, key
import random, hashlib, json, sys
def sha(p): return hashlib.sha256(p.read_bytes()).hexdigest()
def main(root):
    from postmid.gate import fresh,suite
    from postmid.rank_holdout import third
    planpath=root/'cvrp/plan.json'
    plan=json.loads(planpath.read_bytes())
    methods=plan['choices']
    configs={key(c):c for c in methods.values()}
    assert all(configs[key(c)]==c for c in methods.values())
    api=backend('cvrp')
    cases=sample()
    def signature(c):
        return hashlib.sha256(json.dumps([c['customer_coordinates'],c['demands']]).encode()).hexdigest()
    union=cases+api.cases('cvrp')+sample(9350701,312)+fresh()+third()+suite()
    assert len(union)==len(set(map(signature,union)))==462
    paths=[planpath,*sorted(Path('joint').glob('*.py')),
           Path('agent_skill_loop/bilevel_v3/task_adapters.py'),
           Path('agent_skill_loop/interface_design/cvrp_sisr_v2.py')]
    cfg=dict(n=len(cases),generator=9350702,order=74431,seed=79901,seconds=plan['seconds'],
        hashes={str(p):sha(p) for p in paths},cases=list(map(signature,cases)),
        arms={k:key(v) for k,v in methods.items()},primary=['joint','human'],
        comparisons=[['joint','human'],['joint','classic'],['fixed_shared','human'],
        ['outer_shared','fixed_shared'],['joint','outer_shared'],['split_only','human'],
        ['human','prefix'],['neutral_static','fixed_static']],
        test='exploratory; pairs stratified by size x style with 10000 draws, total ratio and mean; Holm signed-rank across eight contrasts, zero statistic when identical',bootstrap=70311)
    write(root/'protocol.json',cfg)
    rng=random.Random(cfg['order'])
    api.warm('cvrp')
    ids=list(range(len(cases)))
    rng.shuffle(ids)
    with (root/'evaluation.jsonl').open('x') as f:
        for j,i in enumerate(ids):
            order=list(configs)
            rng.shuffle(order)
            starts=[]
            for label in order:
                r=deploy(dict(plan,candidate=configs[label]),cases[i],cfg['seed'])
                starts.append(r['initial'])
                f.write(json.dumps(dict(index=i,candidate=label,result=r),allow_nan=False)+'\n')
                f.flush()
            assert max(starts)-min(starts)<1.e-7
            if (j+1)%12==0:print(j+1,flush=True)
if __name__=='__main__':main(Path(sys.argv[1]))
