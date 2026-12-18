"""Frozen validation for the TV proposal, separate from earlier cohorts."""
from .gate import *
from .stats import compare,holm

def third():
    seed=51723893
    count=24
    hard=False
    suite_id='ranktest'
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

def main(root):
    tv=json.loads((root/'anchors.json').read_bytes())['winners']['tv']['a']
    m=methods(root.parent/'results/matched')
    options={'classic':(0,cv.CLASSIC_SISR_V2_PROGRAM),'transfer':(5,program(.6,.65)),
             'tv':(5,program(.6,tv)),'phase':(0,m['E1'][1]),'tv_phase':(0,program(.6,tv))}
    plan=dict(primary='tv vs transfer at 0.25 seconds, paired ratio bootstrap 10000, signed rank; Holm 4 comparisons',
              secondary=['tv_phase vs phase','tv_phase vs classic','tv vs classic'],rules=options,
              seed=51723893,n=24,limit=.25,order=7884,burn=18,
              files={k:hashlib.sha256(Path('postmid',k+'.py').read_bytes()).hexdigest()
                     for k in ('rank_holdout','rank_design','gate','stats','confirm')})
    with (root/'protocol.json').open('x') as f:json.dump(plan,f)
    def run(case,k):
        config,h=options[k]
        t=time.perf_counter()
        if k.endswith('phase'):h=blend(h)
        x=timed(case,config,h,max(.001,.25-time.perf_counter()+t))
        x['return_s']=time.perf_counter()-t
        x['strict']=x['return_s']<=.25
        x['loss']=x['length'] if x['strict'] else x['penalty']
        return x
    for k in options:run(dev()[0],k)
    rng=random.Random(plan['order'])
    losses={k:[] for k in options}
    with (root/'third.jsonl').open('x') as f:
        for i,c in enumerate(third()):
            order=list(options)
            rng.shuffle(order)
            for k in order:
                x=run(c,k)
                dump(f,i=i,name=k,**x)
                losses[k].append(x['loss'])
    stats={a+'-'+b:compare(losses[b],losses[a]) for a,b in
           [('tv','transfer'),('tv_phase','phase'),('tv_phase','classic'),('tv','classic')]}
    holm(list(stats.values()))
    with (root/'third.json').open('x') as f:json.dump(dict(totals={k:sum(v) for k,v in losses.items()},stats=stats),f)
if __name__=='__main__':main(Path(sys.argv[1]))
