from pathlib import Path
"""One-time prospective experiment, randomized serial execution."""
from .engine import *
import json,random,os,platform,sys
DIR=Y/'evidence'
def sample():

    seed=9350701
    count=312
    hard=False
    suite_id='scoretime'
    instances=[]
    for i,child_seed in enumerate(np.random.SeedSequence(seed).spawn(count)):
        n=[60,90,120,150,180,210][(i//4)%6]
        rng = np.random.Generator(np.random.PCG64(child_seed))
        style = "clustered_eccentric_tight" if hard else (
            "uniform", "clustered", "eccentric", "tight_capacity",
        )[i % 4]
        clustered = hard or style in {"clustered", "tight_capacity"}
        eccentric = hard or style == "eccentric"
        tight = hard or style == "tight_capacity"
        if clustered:
            centers = rng.uniform(12, 88, size=(int(rng.integers(4, 9)), 2))
            order = np.resize(rng.permutation(len(centers)), n)
            rng.shuffle(order)
            points = np.clip(centers[order] + rng.normal(0, rng.uniform(2, 6), size=(n, 2)), 0, 100)
        else:
            points = rng.uniform(0, 100, size=(n, 2))
        depot = [-25.0, float(rng.uniform(-15, 15))] if eccentric else [50.0, 50.0]
        fleet = max(2, math.ceil(n / int(rng.integers(9, 24))))
        capacity = 100
        weights = np.empty(n, dtype=int)
        load = int(rng.integers(85, 97) if tight else rng.integers(65, 85))
        for group in np.array_split(rng.permutation(n), fleet):
            probabilities = rng.dirichlet(np.full(len(group), 4.0))
            weights[group] = 1 + rng.multinomial(load - len(group), probabilities)
        instances.append({
            "instance_id": f"{suite_id}_{i + 1:02d}", "size": int(n), "spatial": style,
            "depot_style": "eccentric" if eccentric else "centre", "depot": depot,
            "customer_coordinates": np.round(points, 8).tolist(), "demands": weights.tolist(),
            "capacity": capacity, "k_vehicles": fleet, "fleet_rho_q": load / capacity,
            "reference_kind": None, "reference_objective": None,
        })

    return instances


def plan():
    selection=read(DIR/'choice.json')
    a,b=selection['adaptive'],selection['fixed']
    names=['classic','math','early',b,a,'history']
    assert len(set(names))==6 and selection['deploy'][0]==0
    return dict(n=312,dist='4 styles x 6 sizes x 13 independent cases',generator=9350701,
        primary=[a,'classic'],comparisons=[[a,'classic'],[a,'early'],[b,'classic'],['early','classic'],['math','classic']],
        test='per seed stratified 10k case bootstrap within 24 cells, ratio of totals and mean relative improvement; signed rank approximate 2-sided on paired length differences Holm 5 per seed; replicate descriptive; seed 50173 resampling',
        seeds=[301252,407831,507127],replicate='first complete 24-cell block repeated with 2 extra seeds, never pooled',
        minimum_effect_pct=.15,design_sd=.9454183,deadline=.25,reserve=.07,it=1000,
        penalty='1+2 n maxD if late, complete pairs also',arms=names,order=643214,config=CONFIGS[0].to_dict(),
        rules=[cv.CLASSIC_SISR_V2_PROGRAM,GEN,historic()[2]],selection=selection,calls=0,
        system=platform.platform(),python=sys.version,threads={k:os.getenv(k) for k in ['NUMBA_NUM_THREADS','OMP_NUM_THREADS','OPENBLAS_NUM_THREADS']},
        files={str(p):sha(p) for p in [Path('scoring/'+x+'.py') for x in ['engine','choose','confirm','analyse','develop']]+
          [Path(cv.__file__),Path('agent_skill_loop/bilevel_v3/task_adapters.py'),Path('agent_skill_loop/interface_design/_sisr_v2_kernels.py')]})
def main():
    from postmid.confirm import suite
    from postmid.gate import fresh
    from postmid.rank_holdout import third
    cfg=plan()
    cases=sample()
    key=lambda x:hashlib.sha256(json.dumps([x['customer_coordinates'],x['demands']]).encode()).hexdigest()
    assert len(set(map(key,cases+dev()+suite()+fresh()+third())))==len(cases)+102
    cfg['sample_sha']=hashlib.sha256(''.join(map(key,cases)).encode()).hexdigest()
    save('protocol.json',cfg)
    warm()
    rng=random.Random(cfg['order'])
    jobs=[(i,s) for i in range(len(cases)) for s in (cfg['seeds'] if i<24 else cfg['seeds'][:1])]
    rng.shuffle(jobs)
    with (DIR/'formal.jsonl').open('x') as f:
        for j,(i,s) in enumerate(jobs):
            order=cfg['arms'].copy()
            rng.shuffle(order)
            same=[]
            for name in order:
                r=evaluate(cases[i],name,s)
                same.append(r['events'][0][2])
                f.write(json.dumps(dict(i=i,**r),allow_nan=False)+'\n')
                f.flush()
            if max(same)-min(same)>1e-8:raise ValueError('initial mismatch')
            if (j+1)%24==0:print(j+1,flush=True)
if __name__=='__main__':main()

