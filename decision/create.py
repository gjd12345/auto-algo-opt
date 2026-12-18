"""Small stratified rule bank, derived using only development candidates and states."""
from .data import *
from .behavior import signature,states
from .solver import champion_config,neutral_probe_program
from agent_skill_loop.bilevel_v3.solver_spaces import validate_solver_config
from postmid.breakpoints import representative_values
import ast

def structures(task):
    c=champion_config(task)
    changes=([dict(infeasible_excursion='strict_feasible'),dict(infeasible_excursion='strict_feasible',recreate='greedy_best_insert'),
              dict(destroy='radial_random')] if task=='cvrp' else
             [dict(local_search='two_or_opt'),dict(candidate_graph='geometric_knn'),dict(perturbation='gls_only')])
    return [c]+[validate_solver_config(task,{**c.slots,**d}) for d in changes]
def build(task):
    rows=read(OUT/'behavior-pool.json')[task]
    result=[]
    seen=set()
    def add(name,src):
        key=signature(task,src)
        result.append(dict(rule=name,program=src,signature=key,repeated=key in seen))
        seen.add(key)
    add('neutral',neutral_probe_program(task,champion_config(task)))
    unique=[r for r in rows if r['signature'] not in seen]
    first=unique[0];add('elite',first['program'])
    other=next(r for r in unique if r['signature'] not in seen)
    add('diverse',other['program'])
    data=states(task)
    if task=='cvrp':
        candidates=[(.7*x[1]-x[0]-x[-1],x[3]) for k,x in data if k.startswith('i')]
        vals,n=representative_values(candidates,2,-1.,2.)
        p=ast.parse(first['program'])
        insert=next(f for f in p.body if 'recreate' in f.name)
        insert.body=ast.parse('return 0.7 * regret2_norm - delta_len_norm + ('+repr(vals[-1])+') * radius_increase_norm').body
        add('crossing',ast.unparse(p))
        p.body=[f for f in p.body if 'recreate' not in f.name]+[f for f in ast.parse(other['program']).body if 'recreate' in f.name]
        add('splice',ast.unparse(p))
    else:
        candidates=[(x[0]/(1+x[5]),x[1]/(1+x[5])) for k,x in data if k.startswith('t_0')]
        vals,n=representative_values(candidates,2,-1.,2.)
        header=first['program'].split(':',1)[0]+':\n    return '
        add('crossing',header+f'(edge_len_norm + ({vals[-1]}) * alpha_norm) / (1.0 + penalty_norm)')
        add('splice',header+'edge_len_norm * (1.0 + alpha_norm) * (1.0 + np.maximum(alpha_rank_u, alpha_rank_v)) / (1.0 + penalty_norm * (1.0 + stag_ratio))')
    reserve=next((r for r in rows if r['signature'] in seen and r['program'] not in [x['program'] for x in result]),None)
    if reserve:add('reserve',reserve['program'])
    else:add('reserve',next(r for r in rows if r['signature'] not in seen)['program'])
    return dict(events=n,coefficients=vals,raw=len(rows),classes=len(set(x['signature'] for x in rows)),rules=result)
