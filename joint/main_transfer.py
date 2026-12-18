"""Evaluate a predeclared size split on remaining archived cohorts, without re-fitting terminal rules."""
from pathlib import Path
import json,sys
from .sample import sample
from .program import action,prepare_instance_arrays,scalar
from .search import write
import numpy as np

def collect(root):
    sources=[(9350701,312,root.parent/'scoring-study/evidence/formal.jsonl'),
             (9350702,48,root.parent/'joint-study/evaluation.jsonl'),
             (9350711,24,root/'data/probe/timed.jsonl'),(9350712,24,root/'data/geometry/timed.jsonl'),
             (9350713,24,root/'data/race/pilot.jsonl'),(9350714,48,root/'data/race/select.jsonl'),
             (9350717,48,root/'data/coupled/paired.jsonl')]
    previous={(9350701,x['i']):x['results']['complete']['gain'] for x in map(json.loads,(root/'residual/paired.jsonl').read_bytes().splitlines())}
    recent={(x['g'],x['i']):x['gain'] for x in json.loads((root/'cycles/residual.json').read_bytes())['states']}
    for x in json.loads((root/'cycles/transfer.json').read_bytes()):
        if x['results']['selected']['code']=='4TR':previous[x['g'],x['i']]=recent[x['g'],x['i']]
    for g,n,path in sources:
        cases=sample(g,n)
        output=[dict(i=i,g=g,n=c['size']) for i,c in enumerate(cases)]
        for row in map(json.loads,path.read_bytes().splitlines()):
            if g==9350701 and row['seed']!=301252:continue
            name=row.get('candidate',row.get('name'))
            if name not in ('classic','recent','strong/plain','strong/classic','strong/recent'):continue
            label='recent' if name.endswith('recent') else 'classic'
            r=row.get('result',row.get('r',row))
            i=row.get('i',row.get('index'))
            case=cases[i]
            p=r.get('solution',r.get('routes'))
            assert abs(scalar(case,p)-r['length'])<1.e-7 and r['ok'] and label not in output[i]
            output[i][label]=r['length']
            if label=='recent' and (g,i) in previous:
                value=r['length']-previous[g,i]
            else:
                arr=prepare_instance_arrays(case)
                value=r['length']
                for a in '4TLR':
                    if a=='L' and value==r['length']:continue
                    z,gain=action(p,arr,a)
                    if gain>1.e-7:p,value=z,value-gain
                assert abs(scalar(case,p)-value)<1.e-7
            output[i][label+'_end']=value
        assert all('classic_end' in x and 'recent_end' in x for x in output)
        yield from output

def analyse(rows):
    g=np.array([x['g'] for x in rows])
    n=np.array([x['n'] for x in rows])
    result={}
    for suffix in ['','_end']:
        r,c=[np.array([x[k+suffix] for x in rows]) for k in ['recent','classic']]
        delta=r-c
        report=[]
        for batch in np.unique(g):
            test=g==batch
            train=~test
            threshold=max([210,180,150,120,90,60,0],key=lambda t:delta[(n>t)&train].sum())
            report.append(dict(batch=int(batch),low=delta[test&(n<=120)].sum(),high=delta[test&(n>120)].sum(),
                        learned=delta[test&(n>threshold)].sum(),threshold=threshold,
                        global_choice=delta[test].sum() if delta[train].sum()>0 else 0.))
        result['terminal' if suffix else 'raw']=dict(batches=report,base=r.sum(),classic=c.sum(),
            split=100*delta[n>120].sum()/r.sum(),learned=100*sum(x['learned'] for x in report)/r.sum(),
            global_choice=100*sum(x['global_choice'] for x in report)/r.sum())
        print(suffix,round(r.sum(),2),round(c.sum(),2),round(100*delta[n>120].sum()/r.sum(),5))
        for x in report:print(x['batch'],round(x['low'],2),round(x['high'],2),x['threshold'],round(x['learned'],2))
    return result
if __name__=='__main__':
    root=Path(sys.argv[1])
    rows=list(collect(root))
    write(root/'pipeline/transfer.json',rows)
    write(root/'pipeline/transfer.summary.json',analyse(rows))