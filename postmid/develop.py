"""CVRP development only. Full solutions retained as node indices in a separate archive."""
from pathlib import Path
import argparse, hashlib, json, time, math
import numpy as np
from tools.eval_bilevel_v3 import DEV_SUITES, load_suite
from agent_skill_loop.bilevel_v3.solver_spaces import enumerate_legal_configs
from agent_skill_loop.bilevel_v3.task_adapters import run_cvrp_configured
from agent_skill_loop.cvrp_workbench.protocol import prepare_instance_arrays,verify_cvrp_solution
from agent_skill_loop.interface_design import cvrp_sisr_v2 as cv
from .breakpoints import Trace, representative_values

CONFIGS=enumerate_legal_configs('cvrp')
SEED=20261212

def historic():
    programs=[cv.CLASSIC_SISR_V2_PROGRAM,cv.THEOREM_A2_ANALYTICAL_PROGRAM]
    for p in sorted(Path('experiments/bilevel_v3/stage2').glob('cvrp*/select_evaluation.json')):
        programs.append(json.loads(p.read_bytes())['champion']['program'])
    assert len(programs)==5
    return programs

def program(theta,anchor=0.):
    return cv._program(f'removal_saving_norm + ({float(anchor)!r}) * route_shell_excess',
                       f'0.7 * regret2_norm - delta_len_norm + ({float(theta)!r}) * radius_increase_norm')

def solve(r,m,rule,it,seed=SEED,ms=None):
    t=time.perf_counter()
    arr=prepare_instance_arrays(r)
    budget=None if ms is None else max(0.,ms-1000*(time.perf_counter()-t))
    hooks=rule if isinstance(rule,str) else {cv._RUIN.name:rule,cv._RECREATE.name:rule}
    paths,info=run_cvrp_configured(*arr,config=CONFIGS[m],program=hooks,max_iterations=it,
                      seed=seed,time_budget_ms=budget)
    elapsed=time.perf_counter()-t
    check=verify_cvrp_solution(r,paths)
    assert check['valid'],check
    # Independently reconstruct the raw cost, capacity and coverage from indices.
    d,w,q=arr
    assert sorted(i for path in paths for i in path[1:-1])==list(range(1,len(w)))
    assert all(path[0]==path[-1]==0 and sum(w[i] for i in path)<=q for path in paths)
    cost=math.fsum(d[a,b] for path in paths for a,b in zip(path,path[1:]))
    assert abs(cost-info['tour_length'])<1e-7
    return dict(loss=cost,elapsed=elapsed,it=info['iterations_completed'],routes=paths)

def diff(x,y):
    return next((j for j,(a,b) in enumerate(zip(x,y)) if a!=b),min(len(x),len(y)) if len(x)!=len(y) else -1)

def dev():
    return load_suite('cvrp',DEV_SUITES['cvrp'])['instances']

def dump(f,**row):
    f.write(json.dumps(row,separators=(',',':'),allow_nan=False)+'\n')
    f.flush()

def main(root):
    root.mkdir(exist_ok=False,parents=True)
    cases=dev()
    panel=[0,2,5,8,12,16,21,29]
    programs=historic()
    (root/'sources.json').write_text(json.dumps(dict(configs=[c.to_dict() for c in CONFIGS],
          historic=programs,seed=SEED,panel=panel)),encoding='utf8')
    for m in [0,1,2,8]:solve(cases[0],m,programs[0],2)
    with (root/'cross.jsonl').open('x') as f:
        for m,c in enumerate(CONFIGS):
            for i in panel:
                for j,h in enumerate(programs if c.evolvable else programs[:1]):
                    dump(f,m=m,i=i,j=j,**solve(cases[i],m,h,12))
            print('cross',m,flush=True)
    run_bank(root,cases)

def run_bank(root,cases):
    # No selected or test cases. Independent index sets for proposing, choosing and checking.
    cal=[1,4,7,11,17,25]
    fit=[0,3,6,9,13,16,20,24,27]
    audit=[2,5,8,10,12,14,15,18,19,21,22,23,26,28,29]
    assert len(set(cal+fit+audit))==30
    states=[]
    with (root/'trace.jsonl').open('x') as f:
        for i in cal+fit+audit:
            ref=Trace()
            base=solve(cases[i],0,ref,24)
            if i in cal:states.extend(ref.states)
            row=dict(i=i,n=ref.n,flip=ref.flip,rank=ref.rank_diff,scale=ref.scale_errors,
                     anchor_tv=np.mean(ref.tv),base=base)
            for key,t,a in [('radial',.6,0.),('shell',0.,.65)]:
                alt=Trace(t,a)
                v=solve(cases[i],0,alt,24)
                row[key]=dict(first=diff(ref.events,alt.events),**v)
            dump(f,**row)
    t=time.process_time()
    crit,k=representative_values(states,8)
    cat=dict(critical=crit,grid=np.linspace(-1,1,8).tolist(),random=np.random.default_rng(SEED).uniform(-1,1,8).tolist())
    (root/'bank.json').write_text(json.dumps(dict(cat=cat,cal=cal,fit=fit,audit=audit,
                n_states=len(states),crossings=k,proposal_cpu=time.process_time()-t)),encoding='utf8')
    print('bank',cat,flush=True)
    with (root/'bank.jsonl').open('x') as f:
        for m in [0,1,4,8]:
            for i in fit+audit:
                for method,values in cat.items():
                    for j,theta in enumerate(values):
                        dump(f,m=m,i=i,method=method,j=j,theta=theta,**solve(cases[i],m,program(theta),18))
            print('bank done',m,flush=True)

if __name__=='__main__':
    p=argparse.ArgumentParser()
    p.add_argument('root',type=Path)
    main(p.parse_args().root)

