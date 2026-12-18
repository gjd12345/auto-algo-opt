"""Offline two-level design. Never calls a provider or reads a test suite."""
from collections import defaultdict
from pathlib import Path
import json, math, random, time

TASKS=('cvrp','tsp','obp','fleet')

def backend(task):
    if task not in TASKS:
        raise ValueError(task)
    if task=='cvrp':
        from . import routing as impl
    else:
        from . import other as impl
    return impl

def write(path,value):
    with path.open('x',encoding='utf8') as f:
        json.dump(value,f,ensure_ascii=False,indent=2,allow_nan=False)

def key(c):
    return c['structure']+'/'+c['policy']

def deploy(plan,case,seed=81011):
    if plan['version']!=1:
        raise ValueError('unknown design format')
    selected=plan['candidate']
    if 'over120' in plan and len(case['demands'])>120:
        selected=plan['over120']
    return backend(plan['task']).solve(plan['task'],selected,case,seed,
                                      plan['seconds'],plan['rounds'])

def radius_proposal(cases,seed):
    """Sample penalized insertion states, then take an interior near a real crossing."""
    from postmid.develop import solve, Trace, representative_values
    class Probe(Trace):
        def __call__(self,*f):
            if len(f)==10:
                return 1.8*f[1]-1.1*f[4]-1.2*f[2]
            return .7*f[1]-f[0]+self.theta*f[3]-.3*f[5]+.4*f[7]
    probe=Probe(theta=1.7,limit=128)
    runs=[solve(x,0,probe,6,seed,ms=1e6) for x in cases]
    proposals,events=representative_values(probe.states,2,0.,2.)
    from postmid.breakpoints import _stable_scores
    import numpy as np
    flips=[sum(int(np.argmax(_stable_scores(b+v*u))!=np.argmax(_stable_scores(b+1.7*u)))
               for b,u in probe.states) for v in proposals]
    return dict(sampled=len(probe.states),events=events,observed=probe.n,
                proposals=proposals,changes=flips,theta=proposals[flips.index(max(flips))],
                seconds=sum(x['elapsed'] for x in runs),calls=len(runs))

def evolve(pool,scores,theta):
    """One feedback generation. Recombine the best short-run windows and perturb radius."""
    children=[]
    for m in sorted(set(x['structure'] for x in pool)):
        group=[c for c in pool if c['structure']==m]
        best=lambda f:min((x for x in group if x['family']==f),key=lambda x:(scores[key(x)],key(x)))
        h,d=best('shared'),best('split')
        children.extend([dict(best('static'),policy='crossing',radius=theta),
                         dict(h,policy='adaptive_crossing',radius=theta),
                         dict(d,policy='operator_crossing',radius=theta),
                         dict(d,policy='recombine',destroy=h['destroy'],radius=h['radius'],family='shared' if h['destroy']==d['insert'] else 'split')])
    return children

def dedup(pool):
    unique={}
    for c in pool:
        sig={k:v for k,v in c.items() if k not in ('family','policy')}
        if not any(sig['insert']):sig.pop('radius',None)
        unique.setdefault(json.dumps(sig,sort_keys=True),c)
    return list(unique.values())

class Study:
    def __init__(self,task,folder,seconds=.25,rounds=None,budget=600,seed=81331,design_seconds=180.):
        if not math.isfinite(seconds) or seconds<=0 or budget<=0 or (rounds is not None and rounds<=0):
            raise ValueError('positive limits required')
        self.task,self.folder,self.seconds,self.seed=task,Path(folder),seconds,seed
        self.rounds=rounds or (1000 if task=='cvrp' else 24)
        self.api=backend(task)
        self.budget=budget
        if not math.isfinite(design_seconds) or design_seconds<=0:raise ValueError("design seconds")
        self.design_seconds=design_seconds
        self.spent=0
        self.log={}
        self.rng=random.Random(seed)
        self.cases=self.api.cases(task)
        self.pool=self.api.candidates(task)
        self.folder.mkdir(parents=True,exist_ok=False)

    def batch(self,name,pool,indices,seconds,rounds,seed):
        required=len(pool)*len(indices)
        if required+self.spent>self.budget:
            raise ValueError(f'insufficient design budget before {name}: need {required}, remaining {self.budget-self.spent}')
        costs=defaultdict(list)
        elapsed=0.
        with (self.folder/(name+'.jsonl')).open('x',encoding='utf8') as f:
            for i in indices:
                order=pool.copy()
                self.rng.shuffle(order)
                init=[]
                for c in order:
                    if time.perf_counter()>=self.deadline:raise TimeoutError("design cap, no partial ranking")
                    self.spent+=1
                    r=self.api.solve(self.task,c,self.cases[i],seed,seconds,rounds)
                    if not math.isfinite(r['loss']):raise ValueError('nonfinite loss')
                    elapsed+=r['elapsed']
                    costs[key(c)].append(r['loss'])
                    if 'initial' in r:init.append(r['initial'])
                    f.write(json.dumps(dict(index=i,candidate=key(c),seed=seed,result=r),allow_nan=False)+'\n')
                    f.flush()
                if init and max(init)-min(init)>1e-7:raise ValueError('unmatched initial solutions')
        scores={k:math.fsum(v) for k,v in costs.items()}
        self.log[name]=dict(indices=indices,totals=scores.copy(),seconds=seconds,rounds=rounds,
                            elapsed=elapsed,evaluations=required)
        return scores

    def search(self):
        start=time.perf_counter()
        route=self.task=='cvrp'
        self.api.warm(self.task)
        clock=time.perf_counter()
        self.deadline=clock+self.design_seconds
        n=len(self.cases)
        if route:
            fit=[0,5,10,15,20,25]
            pilot=[2,7,12,17,22,27]
            selection=[i for i in range(n) if i not in fit+pilot]
            self.rng.shuffle(selection)
        else:
            fit=list(range(n//3))
            pilot=list(range(n//3,2*n//3))
            selection=list(range(2*n//3,n))
        assert min(map(len,(fit,pilot,selection)))>0
        write(self.folder/'design.json',dict(task=self.task,fit=fit,pilot=pilot,selection=selection,
              seed=self.seed,budget=self.budget,design_limit=self.design_seconds,seconds=self.seconds,rounds=self.rounds,
              candidates=self.pool,model_calls=0))
        allpool=self.pool
        if route:
            if self.budget<2:raise ValueError('need two diagnostic solves')
            self.log['diagnostic']=radius_proposal([self.cases[i] for i in fit[:2]],self.seed)
            self.spent+=2
            initial=self.batch('short',allpool,fit,None,24,self.seed)
            allpool=dedup(allpool+evolve(allpool,initial,self.log['diagnostic']['theta']))
            new=[x for x in allpool if key(x) not in initial]
            initial.update(self.batch('offspring',new,fit,None,24,self.seed))
            # Keep all paired controls and the best short candidate in each family/structure.
            preserve={'classic','static','recent','six','adaptive_crossing','operator_crossing'}
            keep=set(c['policy'] for c in allpool if c['policy'] in preserve)
            for m in ('strong','strict'):
                for family in ('static','shared','split'):
                    g=[c for c in allpool if c['structure']==m and c['family']==family]
                    keep.add(min(g,key=lambda c:initial[key(c)])['policy'])
            pool=[c for c in allpool if c['policy'] in keep]
        else:
            initial=self.batch('short',allpool,fit,self.seconds,min(8,self.rounds),self.seed)
            pool=allpool
        pilot_scores=self.batch('pilot',pool,pilot,self.seconds,self.rounds,self.seed+1)
        structures=sorted({x['structure'] for x in pool})
        best=lambda g:min(g,key=lambda c:(pilot_scores[key(c)],key(c)))
        outer={}
        for m in structures:
            group=[x for x in pool if x['structure']==m]
            neutral=next((x for x in group if x['policy']=='classic'),group[0])
            v=pilot_scores[key(best(group))]
            d=pilot_scores[key(neutral)]
            outer[m]=dict(default=key(neutral),start=d,value=v,gain=d-v)
        neutral_m=min(structures,key=lambda m:outer[m]['start'])
        lead=min(structures,key=lambda m:outer[m]['value'])
        finalists=pool
        if route:
            # Stop on a dominant incumbent unless a challenger is within 0.1% or wins.
            eligible={'strong',neutral_m,lead}
            eligible.update(m for m in structures if outer[m]['value']<=1.001*outer[lead]['value'])
            finalists=[]
            for m in structures:
                group=[x for x in pool if x['structure']==m]
                if m in eligible:
                    finalists.extend(best([x for x in group if x['family']==f]) for f in ('static','shared','split'))
                    finalists.extend(x for x in group if x['policy']=='classic')
                if m=='strong':
                    finalists.extend(x for x in group if x['policy'] in ('recent','six'))
            finalists=list({key(x):x for x in finalists}.values())
        self.log['outer']=dict(structures=outer,neutral=neutral_m,leader=lead,
                              regret=outer[neutral_m]['value']-outer[lead]['value'],
                              stopped=sorted(set(structures)-{x['structure'] for x in finalists}))
        write(self.folder/'pool.json',allpool)
        scores=self.batch('selection',finalists,selection,self.seconds,self.rounds,self.seed+2)
        def select(pred):
            return min(filter(pred,finalists),key=lambda c:(scores[key(c)],key(c)))
        winner=select(lambda c:True)
        choices={'joint':winner}
        if route:
            strong=lambda c:c['structure']=='strong'
            choices.update(classic=select(lambda c:strong(c) and c['policy']=='classic'),
                fixed_static=select(lambda c:strong(c) and c['family']=='static'),
                neutral_static=select(lambda c:c['structure']==neutral_m and c['family']=='static'),
                human=select(lambda c:strong(c) and c['policy']=='recent'),
                prefix=select(lambda c:strong(c) and c['policy']=='six'),
                fixed_shared=select(lambda c:strong(c) and c['family']!='split'),
                outer_shared=select(lambda c:c['family']!='split'),
                split_only=select(lambda c:c['family']=='split'))
        else:
            choices['control']=pool[0]
        result=dict(version=1,task=self.task,seconds=self.seconds,rounds=self.rounds,candidate=winner,
                    choices=choices,log=self.log,evaluations=self.spent,budget=self.budget,
                    design_seconds=time.perf_counter()-clock,warm_seconds=clock-start,model_calls=0)
        write(self.folder/'plan.json',result)
        return result
