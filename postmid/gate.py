"""Second, separately sampled study after the first timed comparison. No model calls."""
from .confirm import *

import inspect
def blend(h):
    hooks=cv.compile_program(h)
    default=cv.compile_program(cv.CLASSIC_SISR_V2_PROGRAM)
    class Phase:
        def __init__(self):self.round=0
        def __call__(self,*f):
            ruin=len(f)==10
            if ruin:self.round+=1
            bundle=hooks if self.round<=18 else default
            return bundle[cv._RUIN.name if ruin else cv._RECREATE.name](*f)
    p=Phase()
    return {cv._RUIN.name:p,cv._RECREATE.name:p}

def fresh():
    seed=51723892
    count=24
    hard=False
    suite_id='validation'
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
    root.mkdir()
    candidates=methods(root.parent/'matched')
    choices={'classic':candidates['classic']}
    for j in range(3):
        m,h=candidates['E'+str(j)]
        choices['joint'+str(j)]=(m,h)
        choices['phase'+str(j)]=(0,h)
    def evaluate(case,key):
        m,h=choices[key]
        start=time.perf_counter()
        if key.startswith('phase'):h=blend(h)
        row=timed(case,m,h,max(.001,.25-time.perf_counter()+start))
        row['end']=time.perf_counter()-start
        if row['end']>.25:row.update(loss=row['penalty'],strict=False)
        return row
    plan=dict(calibration=[0,1,6,7,8,9,14,15,16,17,22,23],seed=51723892,
        primary='sum strict loss vs classic, retain only if both halves improve; minimum overall sum, tie name',
        secondary='ungated first joint and best two-phase on development',limit=.25,choices=choices,
        generator='same four strata x six sizes, new child seeds',
        fingerprint=hashlib.sha256(Path(__file__).read_bytes()).hexdigest())
    (root/'plan.json').write_text(json.dumps(plan))
    cases=dev()
    for k in choices:evaluate(cases[0],k)
    rng=random.Random(351)
    def batch(name,cases,keys):
        scores={k:[] for k in keys}
        with (root/(name+'.jsonl')).open('x') as f:
            for i,c in enumerate(cases):
                order=list(keys)
                rng.shuffle(order)
                for k in order:
                    v=evaluate(c,k)
                    scores[k].append(v['loss'])
                    dump(f,i=i,name=k,**v)
        return {k:np.array(v) for k,v in scores.items()}
    train=batch('development',[cases[i] for i in plan['calibration']],choices)
    ok=[k for k,v in train.items() if all(v[j::2].sum()<train['classic'][j::2].sum() for j in (0,1))]
    winner=min(['classic']+ok,key=lambda k:(train[k].sum(),k))
    phase=min((k for k in train if k.startswith('phase')),key=lambda k:(train[k].sum(),k))
    frozen=dict(winner=winner,phase=phase,training={k:v.sum() for k,v in train.items()})
    (root/'frozen.json').write_text(json.dumps(frozen))
    result=batch('new',fresh(),list(dict.fromkeys(['classic','joint0',phase,winner])))
    from .stats import compare
    summary={k:dict(loss=v.sum(),**compare(result['classic'],v)) for k,v in result.items()}
    (root/'summary.json').write_text(json.dumps(summary))
    print(frozen,summary)
if __name__=='__main__':main(Path(sys.argv[1]))
