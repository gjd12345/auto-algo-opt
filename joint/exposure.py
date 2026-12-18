"""Development-only observation of unrestricted CVRP insertion incentives."""
from pathlib import Path
from math import fsum
import json
import numpy as np
from .routing import BASE, R, I, _destroy, _active, cv, dev, prepare_instance_arrays, run_cvrp_configured, STRUCTURES, verify_cvrp_solution

IDS = [0,5,10,15,16,21,26,27]
SEED=81355
STEPS=36
RULES={'classic':0.,'recent':.4,'full':.4,'zero':0.,'negative':-.4,'lower':-.8}

class Record:
    def __init__(self,mode):
        self.mode=mode
        self.log=[]
        self.cuts=[]
        self.disagreements=0
    def initial(self,best):
        self.initial_value=best
    def update(self,*args):pass
    def choose(self,i,features,best,gap):
        active=self.mode!='classic' and (self.mode!='recent' or _active((6,20,4),i,gap))
        self.bonus=RULES[self.mode] if active else 0.
        self.log.append(dict(active=int(active),calls=0,changed=0,opened=0,pre=0))
        return {R:_destroy if active else BASE[R],I:self}
    def __call__(self,*f):
        if not self.log[-1]['active']:return BASE[I](*f)
        return .7*f[1]-f[0]+1.7*f[3]-.3*f[5]+self.bonus*f[7]
    def observe_insertion(self,f,score,chosen,customer,dest):
        new=f[:,7].astype(bool)
        base=score-self.bonus*f[:,7]
        control=int(np.argmax(cv._stable_scores(base)))
        row=self.log[-1]
        row['calls']+=1
        row['changed']+=int(control!=chosen)
        row['opened']+=int(new[chosen])
        row['pre']=int(dest[new].max())+int(new[chosen])
        if (~new).any():
            t=float(base[~new].max()-base[new].max())
            self.cuts.append(t)
            self.disagreements+=int(t!=self.bonus and (self.bonus>t)!=bool(new[chosen]))

def run(c,mode,i):
    ctl=Record(mode)
    d,w,q=prepare_instance_arrays(c)
    paths,z=run_cvrp_configured(d,w,q,config=STRUCTURES['strong'],program={'_policy':ctl},
            max_iterations=STEPS,seed=SEED,time_budget_ms=1e6)
    assert z['iterations_completed']==len(ctl.log)==STEPS and verify_cvrp_solution(c,paths)['valid']
    length=fsum(d[a,b] for r in paths for a,b in zip(r,r[1:]))
    assert abs(length-z['tour_length'])<1.e-7
    return dict(index=i,mode=mode,initial=ctl.initial_value,length=length,paths=paths,
                counts=ctl.log,disagreements=ctl.disagreements,
                thresholds=np.percentile(ctl.cuts,[10,25,50,75,90]).tolist())

def main():
    cases=dev()
    data=[run(cases[i],mode,i) for i in IDS for mode in RULES]
    for i in IDS:assert len(set(x['initial'] for x in data if x['index']==i))==1
    out={}
    for mode in RULES:
        group=[r for r in data if r['mode']==mode]
        loops=[p for x in group for p in x['counts']]
        tot=lambda k:sum(p[k] for p in loops)
        out[mode]=dict(length=fsum(r['length'] for r in group),calls=tot('calls'),
             opened=tot('opened'),changed=tot('changed'),pre=tot('pre')/len(loops),
             open_percent=100*tot('opened')/tot('calls'),active=tot('active'),
             mismatches=sum(x['disagreements'] for x in group))
    print(json.dumps(out,indent=2))
    with Path('../joint-value/data/exposure.json').open('x') as f:
        json.dump(dict(indices=IDS,seed=SEED,rounds=STEPS,coefficients=RULES,summary=out,data=data),f)
if __name__=='__main__':main()
