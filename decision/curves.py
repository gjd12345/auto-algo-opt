"""Recheck saved development certificates and expose the best curve by stage."""
from .design import load
from .data import *
import csv
out=[]
for task in ('cvrp','tsp'):
    for stage,count in [('fixed',24),('train',18),('select',6)]:
        rs=load(task,stage)
        assert len(rs)==count
        panel=cases(task,'train' if stage=='fixed' else stage)
        incumbent=10
        cpu=wall=solver=hits=budget=0
        for i,r in enumerate(rs):
            y=valid(panel,r['rows'],stage!='fixed')
            assert y==r['costs']
            score=np.mean([a/b if a else 10 for a,b in zip(y,rs[0]['costs'])])
            assert abs(score-r['score'])<1e-12
            cpu+=r['cpu'];wall+=r['wall']
            duration=sum(x['elapsed'] for x in r['rows'])
            solver+=duration
            if stage!='fixed':budget+=sum(c[-1] for c in panel)
            if i and score<incumbent:hits+=1
            incumbent=min(score,incumbent)
            out.append(dict(task=task,stage=stage,number=i+1,plan=r['plan']['name'],score=score,best=incumbent,
                refreshes=hits,valid=sum(bool(a) for a in y),seconds=duration,cumulative_s=solver,cpu=cpu,wall=wall,
                nominal=budget,rounds=sum(x['rounds'] for x in r['rows']),active=sum(x['active'] for x in r['rows']),
                terminal_gain=sum(x.get('terminal',{}).get('gain',0) for x in r['rows'])))
        print(task,stage,hits,round(incumbent,6),*[round(z,3) for z in [budget,solver,cpu,wall]])
with (OUT/'design.csv').open('w',newline='') as f:
    w=csv.DictWriter(f,fieldnames=out[0])
    w.writeheader();w.writerows(out)