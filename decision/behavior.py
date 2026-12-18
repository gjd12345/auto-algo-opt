"""Empirical stochastic anchor and deterministic action fingerprints, development data only."""
from __future__ import annotations

import ast
from collections import Counter
from functools import lru_cache
import hashlib
import json
from pathlib import Path
import time
import numpy as np

from agent_skill_loop.bilevel_v3 import task_adapters as ta
from agent_skill_loop.bilevel_v3.solver_spaces import (
    champion_config, neutral_probe_program, validate_solver_config,
)
from finalbench.pilot import matrix
from paired.protocol import BASE, ROOT, SEEDS, read, write

OUT = ROOT.parent/'decision-evidence'
STATE = OUT/'behavior-states.npz'
R, I = ta.cvrp._RUIN.name, ta.cvrp._RECREATE.name


def tie_blocks(scores):
    """Left endpoint of each complete tie in descending order, indexed by original action."""
    idx = np.argsort(-scores, kind='stable')
    labels = np.empty(len(scores), dtype='<i4')
    labels[idx] = np.maximum.accumulate(np.where(np.r_[True, np.diff(scores[idx]) != 0],
                                                 np.arange(len(scores)), 0))
    return labels


def probabilities(labels):
    n = len(labels)
    end = labels + np.bincount(labels)[labels]
    return (np.cbrt(end/n) - np.cbrt(labels/n))/(end - labels)


def _capture_panel(cvrp_configs, tsp_configs):
    # One fixed short trajectory per size and configuration, without deadline feedback.
    bank = {}
    for n in (74, 128):
        rng = np.random.default_rng(10406+n)
        xy = rng.integers(0, 10001, (n+1, 2))
        d = matrix(xy)
        w = np.r_[0, rng.integers(1, 11, n)].astype(float)
        for j, cfg in enumerate(cvrp_configs):
            base = ta.compile_configured_program('cvrp', cfg, neutral_probe_program('cvrp', cfg))
            anchor, insert = [], []

            def remove(*x):
                return base[R](*x)

            def repair(*x):
                return base[I](*x)

            def observe_anchor(columns, scores, rank, node):
                anchor.append(columns)
                insert.append([])

            def observe_insertion(columns, effective, selected, customers, destinations, charge=None):
                # Frozen callbacks expose only net scores. Replay the pure neutral
                # hook to recover the charge up to subtraction roundoff.
                if charge is None:
                    charge = repair(*columns.T) - effective
                if not np.isfinite(charge).all():
                    raise ValueError('nonfinite insertion charge')
                insert[-1].append(np.vstack([columns.T, charge]))

            remove.observe_anchor = observe_anchor
            repair.observe_insertion = observe_insertion
            _, info = ta.run_cvrp_configured(d, w, 56. if n == 74 else 95., config=cfg,
                    program={R:remove, I:repair}, seed=141, max_iterations=12, time_budget_ms=120000)
            if info['iterations_completed'] != 12 or len(anchor) != 12:
                raise RuntimeError('incomplete CVRP probe')
            for k, (x, seq) in enumerate(zip(anchor, insert)):
                bank[f'r_{j}_{n}_{k}'] = x
                if seq:
                    for z in sorted({0, len(seq)//2}):
                        bank[f'i_{j}_{n}_{k}_{z}'] = seq[z]
        for j, cfg in enumerate(tsp_configs):
            ts = []
            def penalize(*x):
                ts.append(np.stack(x))
                return x[0]/(1.+x[5])
            ta.run_tsp_configured(d[1:,1:].copy(), penalize, config=cfg, template_options=dict(seed=141,max_iterations=20))
            if len(ts) != 20:
                raise RuntimeError('incomplete TSP probe')
            for k,x in enumerate(ts):
                bank[f't_{j}_{n}_{k}'] = x
    return bank


def _mixed_panel():
    cvrp = [validate_solver_config('cvrp', {
        **champion_config('cvrp').slots,
        'recreate':'greedy_best_insert' if greedy else 'regret_blink',
        'infeasible_excursion':'strict_feasible' if strict else 'adaptive_penalty',
    }) for strict, greedy in [(False, False),(True, False),(True, True)]]
    tsp = [validate_solver_config('tsp', {**champion_config('tsp').slots, 'candidate_graph':graph})
           for graph in ('alpha_1tree','geometric_knn')]
    return _capture_panel(cvrp, tsp)


def capture():
    np.savez_compressed(STATE, **_mixed_panel())
    states.cache_clear()


@lru_cache(28)
def _target_states(cfg):
    # Every slot, including radial_random, controls the sampled trajectory.
    bank = _capture_panel([cfg], []) if cfg.problem_family == 'cvrp' else _capture_panel([], [cfg])
    for x in bank.values():
        x.setflags(write=False)
    return tuple(bank.items())


def capture_target(task, config):
    """Return in-memory probes for one exact solver, leaving historical files alone."""
    if isinstance(config, dict):
        config = (ta.SolverConfig.from_dict(config) if 'slots' in config
                  else validate_solver_config(task, config))
    if (task not in ('tsp','cvrp') or not isinstance(config, ta.SolverConfig)
            or config.problem_family != task or not config.evolvable):
        raise ValueError('target probes require a matching evolvable routing configuration')
    return _target_states(config)


@lru_cache(None)
def states(task):
    if not STATE.exists():
        return [(k,x) for k,x in _mixed_panel().items() if (k[0]=='t')==(task=='tsp')]
    with np.load(STATE,allow_pickle=False) as f:
        return [(k, f[k]) for k in f.files if (k[0]=='t')==(task=='tsp')]


def score_task(task, program, data):
    compiled = ta.compile_configured_program(task, champion_config(task), program)
    for k,x in data:
        if k[0]=='t':
            yield ta.tsp._score_edges(compiled,tuple(x))
        else:
            yield ta.cvrp._hook_scores(compiled[R if k[0]=='r' else I], x if k[0]=='r' else x[:-1])


def action(k,x,s):
    if k[0]=='r':
        return tie_blocks(ta.cvrp._stable_scores(s))
    return np.array([np.argmax(s if k[0]=='t' else ta.cvrp._stable_scores(s-x[-1]))],dtype='<i4')


def digest(parts):
    return hashlib.sha256(b''.join(p.tobytes() for p in parts)).hexdigest()


def fingerprint(data,scores):
    return digest(action(k,x,s) for (k,x),s in zip(data,scores))


def signature(task, program, config=None, *, target=False):
    """Use a shared panel by default, or the exact structure's trajectory on request."""
    data = capture_target(task, config) if target else states(task)
    return fingerprint(data,score_task(task,program,data))


def orig(task):
    for seed in SEEDS:
        lane = f'{task}-guided-{seed}'
        source=read(BASE/lane/'archive.json')['entries']
        for e in source:
            a = e['generation_meta'].get('attempt','neutral')
            yield dict(program=e['program'], metric=e['dev_metrics']['score'], config=e['solver_config'],
                       i=f'{lane}:{a}')


def pool_task(task):
    unique={}
    all_sources=sorted(orig(task),key=lambda e:e['metric'])
    for row in all_sources:
        if row['program'] in unique:continue
        row['signature']=signature(task,row['program'])
        unique[row['program']]=row
    return list(unique.values())


def main():
    start=time.process_time()
    if not STATE.exists():capture()
    prep=time.process_time()
    pool={task:pool_task(task) for task in ('cvrp','tsp')}
    write(OUT/'behavior-pool.json',pool)
    for task,rows in pool.items():
        print(task,len(rows),len(set(r['signature'] for r in rows)),len(states(task)))
    print('prep',prep-start,'pool',time.process_time()-prep,flush=True)


def rewrite(n, env):
    # Expand only the syntax actually encountered in the frozen archives.
    if isinstance(n, ast.Constant):
        return ('num',float(n.value))
    if isinstance(n, ast.Name):
        return env.get(n.id, ('input',n.id))
    if isinstance(n, ast.BinOp):
        op = type(n.op).__name__
        args = [rewrite(v,env) for v in (n.left,n.right)]
        if op in ('Add','Mult'):
            args.sort()
        return (op,*args)
    if isinstance(n, ast.UnaryOp):
        return (type(n.op).__name__,rewrite(n.operand,env))
    if isinstance(n, ast.Compare):
        assert len(n.ops)==1
        return (type(n.ops[0]).__name__,rewrite(n.left,env),rewrite(n.comparators[0],env))
    if isinstance(n, ast.Call):
        assert not n.keywords and n.func.value.id=='np'
        if n.func.attr=='nan_to_num':
            return rewrite(n.args[0],env)   # conditional on finite intermediate output
        return (n.func.attr,*(rewrite(a,env) for a in n.args))
    raise TypeError(ast.dump(n))


def formula(fn):
    env={}
    for st in fn.body:
        if isinstance(st, ast.Assign):
            assert len(st.targets)==1
            env[st.targets[0].id]=rewrite(st.value,env)
        elif isinstance(st, ast.Return):
            return rewrite(st.value,env)
        else:raise TypeError(st)


def variables(z):
    if z[0]=='input':return {z[1]}
    if z[0]=='num':return set()
    return set().union(*(variables(t) for t in z[1:]))


def sign(z):
    """Strictly positive=2, nonnegative=1, unknown=0. Only under solver feature domains."""
    if z[0]=='num':return 2 if z[1]>0 else int(z[1]==0)
    if z[0]=='input':
        return int(z[1] in {'iter_frac','stag_ratio','dual_gap_norm','scale_m_norm','fleet_rho_q'})
    if z[0]=='abs':return 1
    if z[0]=='exp':return 2
    if z[0]=='tanh':return sign(z[1])
    if z[0]=='Sub' and z[1]==('num',1.) and z[2] in [('input','iter_frac'),('input','stag_ratio')]:return 1
    if z[0] in ('Add','Mult'):
        a,b = sign(z[1]),sign(z[2])
        if a and b:return max(a,b) if z[0]=='Add' else min(a,b)
    return 0


def scale_out(z,common):
    """For multiplication/division recursively return an expression up to a positive factor."""
    if variables(z)<=common and sign(z)==2:return ('num',1.)
    if z[0] not in ('Mult','Div'):return z
    a,b=(scale_out(t,common) for t in z[1:])
    if b==('num',1.):return a
    if z[0]=='Mult' and a==('num',1.):return b
    return (z[0],a,b)


def order_form(z,common,penalized=False):
    if not penalized:
        z=scale_out(z,common)
        if z[0]=='tanh':return order_form(z[1],common)
    if variables(z)<=common:return ('num',0.)
    if z[0] in ('Add','Sub') and variables(z[2])<=common:
        return order_form(z[1],common,penalized)
    if z[0]=='Add' and variables(z[1])<=common:
        return order_form(z[2],common,penalized)
    return z


COMMON={'r':{'scale_m_norm','fleet_rho_q','iter_frac','stag_ratio'},
        'i':{'fleet_slack_frac'},
        't':{'dual_gap_norm','iter_frac','stag_ratio'}}
MASKS={'t':{'gap':{4:0.},'dual_edges':{1:0.,2:1.,3:1.}},
       'r':{'context':{6:1.,7:.5,8:0.,9:0.},'shell':{4:0.}},
       'i':{'radius_increment':{3:0.},'regret':{1:0.}}}


def ablate(x, mask):
    y=x.copy()
    for j,v in mask.items():y[j,:]=v
    return y


def profiles(task,row):
    program=row['program']
    rec={}
    for fn in ast.parse(program).body:
        kind = {R:'r', I:'i'}.get(fn.name,'t')
        data=[(k,x) for k,x in states(task) if k[0]==kind]
        vals=list(score_task(task,program,data))
        actions=[action(k,x,s) for (k,x),s in zip(data,vals)]
        raw=formula(fn)
        reduced=order_form(raw, COMMON[kind], kind=='i')
        sha=lambda z:hashlib.sha256(repr(z).encode()).hexdigest()
        rec[kind]=dict(expression=sha(raw), order=sha(reduced), action=digest(actions),
                       dropped=sorted(variables(raw)-variables(reduced)),
                       live=sorted(variables(reduced)))
        target=rec[kind]
        for name,mask in MASKS[kind].items():
            alt=[(k,ablate(x,mask)) for k,x in data]
            total=0; tv=0.;changed=0
            for (k,x),s,old,new_s in zip(data,vals,actions,score_task(task,program,alt)):
                new=action(k,x,new_s)
                changed+=int(not np.array_equal(old,new))
                if kind=='r':tv+=float(np.abs(probabilities(old)-probabilities(new)).sum())*.5
                total+=1
            target[name+'_changes']=changed
            if kind=='r':target[name+'_mean_tv']=tv/total
        if kind=='i':
            target['double_changes']=sum(not np.array_equal(a,action(k,x,2*s)) for (k,x),s,a in zip(data,vals,actions))
            target['penalty_changes']=sum(int(a[0])!=int(np.argmax(ta.cvrp._stable_scores(s))) for s,a in zip(vals,actions))
        target['strata']={str(j):digest(a for a,(k,x) in zip(actions,data) if int(k[2])==j) for j in range(2+(task=='cvrp'))}
    return rec


def witness(rows):
    # Scaling is a strict monotone transform of the raw score; location of the first global switch.
    for row in rows:
        data=[(k,x) for k,x in states('cvrp') if k.startswith('i_0')]
        for (k,x),s in zip(data,score_task('cvrp',row['program'],data)):
            a=int(action(k,x,s)[0])
            b=int(action(k,x,2*s)[0])
            if a==b or s[b]<=s[a]:continue
            rise=s-s[a]
            delta=x[-1]-x[-1,a]
            roots=np.full(len(s),np.inf)
            np.divide(delta,rise,out=roots,where=rise>0)
            j=int(roots.argmin())
            if not 1.<roots[j]<2.:continue
            return dict(i=row['i'],state=k,old=a,scaled=b,first_competitor=j,
                        critical_scale=float(roots[j]),scores=s.tolist(),penalty=x[-1].tolist())
    return None


def analyze():
    summary={}
    for task,rows in read(OUT/'behavior-pool.json').items():
        meta=[dict(origin=r['i'],code=hashlib.sha256(r['program'].encode()).hexdigest(),**profiles(task,r)) for r in rows]
        heads='ri' if task=='cvrp' else 't'
        sel=[]
        for seed in SEEDS:
            code=read(BASE/f'{task}-guided-{seed}'/'winner.json')['winner']['entry']['program']
            rid=next(j for j,r in enumerate(rows) if r['program']==code)
            sel.append(dict(seed=seed,index=rid,fields=meta[rid]))
        kindstats={}
        for h in heads:
            by=[r[h] for r in meta]
            counts=Counter(k for r in by for k in r['dropped'])
            masks=[key for key in by[0] if key.endswith('changes')]
            kindstats[h]=dict(dropped=counts, changes={k:[sum(z[k]>0 for z in by),sum(z[k] for z in by)] for k in masks})
        overall={k:len({tuple(r[h][k] for h in heads) for r in meta}) for k in ['expression','order','action']}
        strata=[len({tuple(r[h]['strata'][str(j)] for h in heads) for r in meta}) for j in range(2+int(task=='cvrp'))]
        summary[task]=dict(total=len(rows),classes=overall,profiles=strata,features=kindstats,selected=sel,rows=meta)
        if task=='cvrp':summary['witness']=witness(rows)
    write(OUT/'behavior-audit.json',summary)


def trajectories(task):
    winner=read(BASE/f'{task}-guided-{SEEDS[-1]}'/'winner.json')['winner']['entry']
    cfg=ta.SolverConfig.from_dict(winner['solver_config'])
    f=ta.compile_configured_program(task,cfg,winner['program'])
    def edge(*x):return f(*ablate(np.stack(x),MASKS['t']['dual_edges']))
    def no_shell(*x):
        y=list(x)
        y[4]=np.zeros_like(y[4])
        return f[R](*y)
    trials=[]
    for j in range(8):
        n=80+j*12
        rng=np.random.default_rng(92781+j+int(task=='tsp')*100)
        xy=rng.integers(0,10001,(n+int(task=='cvrp'),2)).tolist()
        d=matrix(xy);q=45 if j%2==0 else 100
        w=np.r_[0,rng.integers(1,11,n)].astype(float)
        rec={}
        for method in (['full','masked'] if j%2==0 else ['masked','full']):
            start=time.perf_counter()
            if task=='cvrp':
                h=f if method=='full' else {R:no_shell,I:f[I]}
                sol,info=ta.run_cvrp_configured(d,w,q,config=cfg,program=h,seed=141,max_iterations=24,time_budget_ms=120000)
                assert sorted(v for t in sol for v in t[1:-1])==list(range(1,n+1))
                assert all(t[0]==t[-1]==0 and sum(w[v] for v in t)<=q for t in sol)
                value=sum(d[a,b] for t in sol for a,b in zip(t,t[1:]))
            else:
                h=f if method=='full' else edge
                sol,info=ta.run_tsp_configured(d,h,config=cfg,template_options=dict(seed=141,max_iterations=24))
                assert sorted(sol)==list(range(n))
                value=d[sol,np.roll(sol,-1)].sum()
            assert info['iterations_completed']==24
            rec[method]=dict(sol=sol,seconds=time.perf_counter()-start,value=int(value))
        trials.append(rec)
    return trials


def detect_common_factor_degeneracy(task, program):
    """Detect provably order-invariant state-wide offsets or positive factors in a scoring program."""
    if task not in ('cvrp', 'tsp'):
        raise ValueError(f'unsupported task: {task!r}')
    details = {}
    warnings = []
    try:
        tree = ast.parse(program)
    except SyntaxError as exc:
        return dict(ok=False, has_degeneracy=False, details={}, warnings=[f'syntax_error: {exc}'])
    for fn in tree.body:
        if not isinstance(fn, ast.FunctionDef):
            continue
        kind = {R: 'r', I: 'i'}.get(fn.name, 't')
        try:
            raw = formula(fn)
            reduced = order_form(raw, COMMON[kind], kind == 'i')
        except Exception as exc:
            details[fn.name] = dict(kind=kind, parsed=False, reason=type(exc).__name__, dropped=[], live=[])
            continue
        raw_vars = sorted(variables(raw))
        live_vars = sorted(variables(reduced))
        dropped = sorted(set(raw_vars) - set(live_vars))
        details[fn.name] = dict(kind=kind, parsed=True, dropped=dropped, live=live_vars)
        if dropped:
            warnings.append(f"{fn.name}: order-invariant common variables dropped ({', '.join(dropped)})")
    return dict(ok=True, has_degeneracy=bool(warnings), details=details, warnings=warnings)


if __name__=='__main__':
    import sys
    if '--audit' in sys.argv:
        t=time.process_time()
        analyze()
        print('audit',time.process_time()-t,flush=True)
    elif '--features' in sys.argv:
        t=time.process_time()
        data={task:trajectories(task) for task in ['cvrp','tsp']}
        write(OUT/'behavior-features.json',data)
        print('features',time.process_time()-t,flush=True)
    else:main()
