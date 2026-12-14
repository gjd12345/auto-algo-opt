"""New, independent free fleet evaluation. Retain every returned route and timestamp."""
from .live import *
from tools.run_cvrp_v2_evolution import compile_native,run_native
from agent_skill_loop.interface_design.templates import run_cvrp_parallel_merge_static_v1
import random

def suite():
    seed=51723891
    count=24
    hard=False
    suite_id='prospective'
    instances=[]
    for i,child_seed in enumerate(np.random.SeedSequence(seed).spawn(count)):
        n=[60,90,120,150,180,210][i//4]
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

def methods(base):
    out={'classic':[0,cv.CLASSIC_SISR_V2_PROGRAM]}
    for j,h in enumerate(historic()[2:]):out['history'+str(j)]=[0,h]
    solvers=json.loads(Path('experiments/quality_v2/cvrp_live/solvers.json').read_bytes())
    for k,r in solvers.items():
        if k.startswith('native_'):
            out[k]=[None,r['programs']]
    for j,seed in enumerate(SEEDS):
        for arm in 'BCDE':
            r=json.loads((base/(arm+str(seed))/'winner.json').read_bytes())
            assert r['seed']==seed and r['arm']==arm and r['n']<=100 and r['cpu']<=60
            out[arm+str(j)]=[r['m'],r['program']]
    assert len(out)==25
    return out

def timed(case,m,h,sec):
    t=time.perf_counter()
    arrays=prepare_instance_arrays(case)
    d,w,q=arrays
    def remaining():return max(0.,1000*(sec*.93-time.perf_counter()+t))
    records=[]
    sanitized=False
    for rule in (h if m is None else [h]):
        if records and remaining()==0:break
        if m is None:
            try:
                with np.errstate(all='ignore'):
                    paths,info=run_native(*arrays,program=rule,time_budget_ms=remaining())
            except ValueError as e:
                if 'nonfinite_hook_scores' not in str(e):raise
                sanitized=True
                hook=compile_native(rule)
                def safe(*args):
                    with np.errstate(all='ignore'):
                        return np.nan_to_num(np.asarray(hook(*args),float),nan=-1e30,neginf=-1e30,posinf=1e30)
                paths,info=run_cvrp_parallel_merge_static_v1(*arrays,safe,time_budget_ms=remaining())
        else:
            paths,info=run_cvrp_configured(*arrays,config=CONFIGS[m],program=rule,
                    max_iterations=1000,seed=SEED,time_budget_ms=remaining())
        value=math.fsum(d[a,b] for p in paths for a,b in zip(p,p[1:]))
        records.append(dict(length=value,routes=paths,ts=time.perf_counter()-t,it=info.get('iterations_completed',0)))
    selected=min(records,key=lambda x:x['length'])
    elapsed=time.perf_counter()-t
    for row in records:
        assert verify_cvrp_solution(case,row['routes'])['valid']
        assert sorted(i for p in row['routes'] for i in p[1:-1])==list(range(1,len(w)))
        assert all(sum(w[i] for i in p)<=q for p in row['routes'])
    penalty=1+2*float(d.max())*(len(w)-1)
    return dict(length=selected['length'],elapsed=elapsed,strict=elapsed<=sec,penalty=penalty,
             loss=selected['length'] if elapsed<=sec else penalty,sanitized=sanitized,records=records,
             checkpoint=min((x['length'] for x in records if x['ts']<=sec),default=penalty))
def main(root):
    roster=methods(root.parent/'matched')
    samples=suite()
    plan=dict(version=freeze(),n=len(samples),roster=roster,suite=hashlib.sha256(json.dumps(samples).encode()).hexdigest(),
              files={p.name:hashlib.sha256(p.read_bytes()).hexdigest() for p in (Path(__file__),Path('postmid/stats.py'))},
              primary=.25,secondary=.1,order=8364,seed=SEED,
              metric='strict total loss, 2 n maxD +1 on lateness; secondary common strict and mean ratios',
              inference='9 primary E versus B,C,D by seed paired signed rank Holm; 10k paired bootstrap ratios; no pooling')
    root.mkdir()
    (root/'frozen.json').write_text(json.dumps(plan))
    warm=dev()[0]
    for m,h in roster.values():timed(warm,m,h,.05)
    rng=random.Random(plan['order'])
    jobs=[(i,s) for i in range(len(samples)) for s in (.25,.1)]
    rng.shuffle(jobs)
    with (root/'raw.jsonl').open('x') as f:
        for i,sec in jobs:
            order=list(roster)
            rng.shuffle(order)
            for name in order:
                dump(f,i=i,sec=sec,name=name,**timed(samples[i],*roster[name],sec))
            print(i,sec,flush=True)
if __name__=='__main__':main(Path(sys.argv[1]))
