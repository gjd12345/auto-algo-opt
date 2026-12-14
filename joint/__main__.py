"""Single entry for offline design and deployment."""
from argparse import ArgumentParser
from pathlib import Path
import json
from .search import Study, TASKS, backend, deploy, key, write

def main():
    p=ArgumentParser(prog='python -m joint')
    sub=p.add_subparsers(dest='command',required=True)
    s=sub.add_parser('design')
    s.add_argument('task',choices=TASKS)
    s.add_argument('folder',type=Path)
    s.add_argument('--paired',action='store_true')
    s.add_argument('--seconds',type=float,default=.25)
    s.add_argument('--rounds',type=int)
    s.add_argument('--seed',type=int,default=81331)
    s.add_argument('--budget',type=int,default=600)
    s.add_argument('--design-seconds',type=float,default=180)
    s=sub.add_parser('priority-design')
    s.add_argument('archive',type=Path)
    s.add_argument('folder',type=Path)
    s=sub.add_parser('terminal-design')
    s.add_argument('archive',type=Path)
    alg=s.add_mutually_exclusive_group()
    alg.add_argument('--cycles',action='store_true')
    alg.add_argument('--coverage',action='store_true')
    alg.add_argument('--chains',action='store_true')
    alg.add_argument('--iterative',action='store_true')
    s.add_argument('--select-feedback',action='store_true')
    s.add_argument('--pathwise',action='store_true')
    s.add_argument('folder',type=Path)
    s=sub.add_parser('solve')
    s.add_argument('plan',type=Path)
    s.add_argument('output',type=Path)
    s.add_argument('--seed',type=int,default=81011)
    g=s.add_mutually_exclusive_group(required=True)
    g.add_argument('--dev-index',type=int)
    g.add_argument('--input',type=Path)
    a=vars(p.parse_args())
    command=a.pop('command')
    if command=='priority-design':
        from .elastic import train
        return train(a['archive'],a['folder'])
    if command=='terminal-design':
        from .program import from_archive
        alphabet='T48LR' if a['coverage'] else ('T48LC' if a['cycles'] else 'T48L')
        if a['chains']:alphabet='T48LRDB'
        if a['iterative']:alphabet='T48LG'
        from_archive(a['archive'],a['folder'],alphabet)
        if a['select_feedback'] or a['pathwise']:
            from .complexity import train
            train(a['archive'],a['folder'])
        if a['pathwise']:
            from .pathwise import generate
            generate(a['folder'])
            from .reserve import learn
            learn(a['folder'])
        return
    if command=='design':
        from agent_skill_loop.bilevel_v3 import run_policy_design
        if a.pop('paired'):
            from .value import race
            if a.pop('task')!='cvrp':raise ValueError('paired route design requires cvrp')
            a['rounds']=a['rounds'] or 1000
            print(race(**a))
            return
        result=run_policy_design(**a)
        print(key(result['candidate']),result['evaluations'],result['design_seconds'])
    else:
        plan=json.loads(a['plan'].read_bytes())
        api=backend(plan['task'])
        api.warm(plan['task'])
        case=json.loads(a['input'].read_bytes()) if a['input'] else api.cases(plan['task'])[a['dev_index']]
        if plan['task']=='cvrp' and any(plan.get(k,{}).get('finish') for k in ('candidate','over120')):
            from .program import warm
            warm(api.cases('cvrp')[0])
        r=deploy(plan,case,a['seed'])
        write(a['output'],r)
        print(key(plan['over120'] if 'over120' in plan and len(case['demands'])>120 else plan['candidate']),r['length'],r['ok'])
if __name__=='__main__': main()
