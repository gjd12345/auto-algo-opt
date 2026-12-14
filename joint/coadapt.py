"""Budgeted discovery of coupled neighborhood and reconstruction schedules."""
from pathlib import Path
from time import perf_counter
import json,sys
import numpy as np
from . import routing
from .depth import policies,assess
from .discover import runset
from .sample import sample
from .search import write,key

def spawn(pilot,metadata):
    params=metadata['candidates']
    eligible=[c for c in params if c.get('split')]
    selected=[next(c for c in params if c['policy']=='recent')]
    for g in ('small','large'):
        winner=max(eligible,key=lambda c:pilot[c['policy']][g]['gain'])
        selected.append(winner)
        eligible.remove(winner)
    out=[]
    for parent in selected:
        out.extend([parent,dict(parent,degree=12,policy='sparse_'+parent['policy'])])
    return out+[next(c for c in params if c['policy']=='classic')]

def choose(s):
    # One-standard-error rule relative to the incumbent. Within a fixed size,
    # ties prefer the first key (the reference). Interaction calculated in absolute units.
    result={}
    for g in ['all','small','large']:
        result[g]={j:max(s,key=lambda k:s[k][g][j]) for j in ['gain','conservative']}
    return result

def run(folder,seed,amount,seconds,first=None):
    folder=Path(folder)
    folder.mkdir()
    if first is None:
        from .depth import run as pilot
        pilot(folder/'first')
        first=folder/'first'
    first=Path(first)
    metadata=json.loads((first/'setup.json').read_bytes())
    previous=json.loads((first/'pilot.json').read_bytes())
    assert seed!=metadata['suite'] and amount%24==0 and amount>0 and seconds==metadata['seconds']
    cfg=spawn(previous,metadata)
    protocol=dict(candidates=cfg,n=amount,seed=41779,generator=seed,seconds=seconds,order=79128,
                  rounds=1000,primary='global conservative',object='sum of timed losses',
                  counts=[metadata['n']*len(metadata['candidates']),amount*len(cfg)],calls=0)
    write(folder/'protocol.json',protocol)
    routing.warm('cvrp')
    start=perf_counter()
    cases=sample(seed,amount)
    data=runset(folder/'paired.jsonl',cases,cfg,41779,seconds,1000,79128)
    submit(folder,protocol,data,cases,start)

def reselect(folder,dest):
    folder=Path(folder)
    dest=Path(dest)
    protocol=json.loads((folder/'protocol.json').read_bytes())
    cases=sample(protocol['generator'],protocol['n'])
    data={key(c):[] for c in protocol['candidates']}
    for line in (folder/'paired.jsonl').read_bytes().splitlines():
        row=json.loads(line)
        assert row['seed']==protocol['seed']
        data[row['name']].append(row)
    for rows in data.values():
        rows.sort(key=lambda x:x['i'])
        assert [x['i'] for x in rows]==list(range(len(cases)))
    dest.mkdir()
    write(dest/'protocol.json',protocol)
    submit(dest,protocol,data,cases,None,json.loads((folder/'result.json').read_bytes())['second_seconds'])

def submit(folder,protocol,data,cases,start,original=None):
    cfg=protocol['candidates']
    seconds=protocol['seconds']
    out=assess(data,cfg,cases)
    write(folder/'scores.json',out)
    choices=choose(out)
    byname={c['policy']:c for c in cfg}
    selections={}
    for rule in ['gain','conservative']:
        a=choices['all'][rule]
        selections['global_'+rule]=(a,a)
        selections['split_'+rule]=(choices['small'][rule],choices['large'][rule])
    # Preserve a pure matched comparison within each neighborhood.
    for degree in (0,12):
        group=[c['policy'] for c in cfg if c.get('degree',0)==degree and c.get('split')]
        a=max(group,key=lambda k:out[k]['all']['gain'])
        selections[f'partial{degree}']=(a,a)
    for label,(a,b) in selections.items():
        write(folder/(label+'.plan.json'),dict(task='cvrp',candidate=byname[a],over120=byname[b],
              version=1,seconds=seconds,rounds=1000,model_calls=0,evaluations=sum(protocol['counts'])))
    stats=dict(winners=choices,decisions=selections,second_seconds=original if start is None else perf_counter()-start)
    write(folder/'result.json',stats)
    print(stats)
    for k,v in out.items():print(k,round(v['loss'],3),v['ok'],v['iterations'],[round(v[h]['pct'],3) for h in ('small','large','all')])

if __name__=='__main__':
    import argparse
    a=argparse.ArgumentParser()
    a.add_argument('folder')
    a.add_argument('--first')
    a.add_argument('--generator',type=int,default=9350717)
    a.add_argument('--blocks',type=int,default=2)
    x=a.parse_args()
    run(x.folder,x.generator,x.blocks*24,.25,x.first)
