"""Counterfactual 6-round pulses after identical classical prefixes. No future info."""
from .engine import *
from .develop import FIT
import json
class Pulse(Policy):
    def select(self,i,f,gap,elapsed):
        return int(self.first<=i<self.first+6)
    def choose(self,i,f,best,gap):
        if self.first==i:
            p=rank_law(cv._stable_scores(M[R](*f)))
            self.tv=float(np.abs(p-1/len(p)).sum()/2)
        return super().choose(i,f,best,gap)

def main():
    warm()
    base={x['i']:x for x in rows(Y/'evidence/rounds.jsonl') if x['name']=='classic'}
    cases=dev()
    out=[]
    with (Y/'evidence/pulse.jsonl').open('x') as fp:
        for i in FIT:
            c=cases[i]
            for a in (0,18,48):
                t=clock()
                ctl=Pulse('pulse',t,math.inf,72,True)
                ctl.first=a
                p,z=run_cvrp_configured(*prepare_instance_arrays(c),config=CONFIGS[0],
                  program={'_policy':ctl},max_iterations=72,seed=7113,time_budget_ms=1e6)
                elapsed=clock()-t
                assert abs(scalar(c,p)-z['tour_length'])<1.e-7
                ref=base[i]
                assert all(np.allclose(x[9:12],y[9:12]) and x[2]==y[2] and x[4]==y[4]
                  for x,y in zip(ctl.log[:a+1],ref['trace'][:a+1]))
                r=ctl.log[a]
                row=dict(i=i,start=a,lag=r[4],detour=r[9],shell=r[10],slack=r[11],tv=ctl.tv,
                     immediately=ref['trace'][a+6][2]-ctl.log[a+6][2],end=ref['length']-z['tour_length'],
                     control=ref['length'],length=z['tour_length'],elapsed=elapsed,
                     routes=p,events=ctl.events)
                fp.write(json.dumps(row)+'\n')
                out.append(row)
    for a in (0,18,48):
        q=[x for x in out if x['start']==a]
        print(a,sum(r['immediately'] for r in q),sum(r['end'] for r in q))
if __name__=='__main__':main()
