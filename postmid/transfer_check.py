from .tsp import *
from .tsp_scale import canonical
from tools.eval_tsp_v2 import _compile_solver,_load_manifests

def main(root):
    summary=json.loads((root/'summary.json').read_bytes())
    theta=summary['generators']['critical']['theta']
    methods={'base':None,'critical':partial(affine,theta),**historical()}
    opts=dict(seed=SEED,max_iterations=64)
    path=Path('experiments/quality_v2/tsp_live/solvers.json')
    for k,r in _load_manifests(path).items():
        if k.startswith('native_') and k.endswith('1124'):
            methods[k]=_compile_solver(k,r,opts).run
    key='native_eohs_tsp_s20261124'
    methods[key]=_compile_solver(key,dict(kind='portfolio',members=[_load_manifests(path)[key+'_m'+str(j)] for j in (1,2,3)]),opts).run
    assert len(methods)==8
    plan=dict(seed=912781,instances=24,sizes=[50,100,160],limit=.25,methods=list(methods),
              theta=theta,opts=opts,primary='sum of lengths, late = twice sequential tour',
              sha=[hashlib.sha256(x.read_bytes()).hexdigest() for x in [Path(__file__),path,root/'summary.json']])
    with (root/'frozen.json').open('x') as f:json.dump(plan,f)
    def apply(k,x):
        t=time.perf_counter()
        d=compute_tsp_distance_matrix(x)
        if k.startswith('native_'):
            tour,info=methods[k](d)
        else:
            tour,info=run_tsp_configured(d,hook=methods[k],config=CONFIGS[0],template_options=opts,
                        time_budget_ms=max(0.,230-1000*(time.perf_counter()-t)))
        elapsed=time.perf_counter()-t
        length=verify(d,tour)
        return dict(name=k,tour=tour,elapsed=elapsed,length=length,strict=elapsed<=.25,
                    loss=length if elapsed<=.25 else 2*verify(d,list(range(len(x)))))
    for k in methods:apply(k,np.random.default_rng(1).random((50,2)))
    with (root/'new.jsonl').open('x') as f:
        for i,s in enumerate(np.random.SeedSequence(plan['seed']).spawn(24)):
            rng=np.random.default_rng(s)
            n=plan['sizes'][i%3]
            x=rng.random((n,2)) if i%2 else rng.random((5,2))[np.arange(n)%5]+rng.normal(0,.04,(n,2))
            for k in rng.permutation(list(methods)):
                f.write(json.dumps(dict(case=i,**apply(k,x)))+'\n')
                f.flush()
if __name__=='__main__':main(Path(sys.argv[1]))
