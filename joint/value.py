"""Structure-conditioned racing and matched selection under a fixed number of calls."""
from pathlib import Path
from time import perf_counter
from .discover import make,runset,collect
from .sample import sample
from .search import write,key
from .paired import estimate,decide
from .threshold import limit
from . import routing
import numpy as np

def panel():
    # Opening=.4 is historical, envelope+eps enforces mathematical separation.
    return [dict(c,compiled=True) for c in [
        make('recent'),make('classic','classic'),make('graph12',degree=12),
        make('graph12classic','classic',degree=12),make('graph9',degree=9),
        make('light',degree=12,radius=1.1),make('far',degree=12,radius=2.),
        make('separate',degree=12,opening=limit(1.7)+1.e-4),
        make('direct',degree=12,direct='near'),
        make('reduced',degree=12,destroy=[4,16,2],insert=[4,16,2])]]

def scores(batch,configs,cases):
    values=np.array([[z['r']['loss'] for z in batch[key(c)]] for c in configs]).T
    sizes=np.array([len(c['demands']) for c in cases])
    result={}
    for name,mask in [('all',sizes>0),('small',sizes<=120),('large',sizes>120)]:
        estim=estimate(values[mask],sizes[mask],0)
        result[name]=dict(**{k:v.tolist() for k,v in estim.items()},pick=decide(estim,0))
    return result

def race(folder,budget=480,seconds=.25,seed=81360,design_seconds=180.,rounds=1000):
    if budget<360 or not np.isfinite([design_seconds,seconds]).all() or min(design_seconds,seconds,rounds)<=0:
        raise ValueError('need positive limits and at least 360 case-solves')
    folder=Path(folder)
    folder.mkdir()
    pool=panel()
    # Three mandatory paired controls, plus winners of each search region.
    blocks=(budget-24*len(pool))//(5*24)
    seeds=[seed,seed+1]
    write(folder/'design.json',dict(budget=budget,seconds=seconds,rounds=rounds,design_seconds=design_seconds,
         calls=0,fit_generator=9350713,select_generator=9350714,blocks=blocks,seeds=seeds,
         candidates=pool,primary='piecewise_penalized',order=[seed+50,seed+51]))
    routing.warm('cvrp')
    start=perf_counter()
    deadline=start+design_seconds
    def stage(name,configs,gen,amount,j):
        cases=sample(gen,amount)
        raw=runset(folder/(name+'.jsonl'),cases,configs,seeds[j],seconds,rounds,seed+50+j,deadline=deadline)
        out=scores(raw,configs,cases)
        write(folder/(name+'.json'),dict(scores=out,summary=collect(raw),candidates=configs))
        return out
    fit=stage('pilot',pool,9350713,24,0)
    indices=[0,1,2]
    for k in ('small','large'):
        eligible=[i for i in range(len(pool)) if i not in indices]
        indices.append(max(eligible,key=lambda j:fit[k]['gain'][j]))
    finalists=[pool[i] for i in indices]
    out=stage('select',finalists,9350714,24*blocks,1)
    plans={}
    for rule in ('gain','shrunk','penalized'):
        plans[rule]=[finalists[out['all']['pick'][rule]]]*2
        plans['piecewise_'+rule]=[finalists[out[k]['pick'][rule]] for k in ('small','large')]
    for c in finalists:plans[c['policy']]=[c]*2
    elapsed=perf_counter()-start
    for name,(low,high) in plans.items():
        write(folder/(name+'.plan.json'),dict(version=1,task='cvrp',candidate=low,
                 over120=high,seconds=seconds,rounds=rounds,method=name,model_calls=0,
                 evaluations=len(pool)*24+len(finalists)*24*blocks,design_seconds=elapsed))
    result={k:[x['policy'] for x in v] for k,v in plans.items()}
    write(folder/'submissions.json',result)
    return result
