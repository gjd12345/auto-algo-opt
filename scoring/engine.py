"""Policy-selected CVRP hooks. All timing in seconds; seeds shared between policies."""
from .heritage import D,X,Y,read,rows,save,sha
from postmid.develop import cv,dev,CONFIGS,prepare_instance_arrays,run_cvrp_configured,verify_cvrp_solution,historic
from postmid.breakpoints import rank_law,_stable_scores
from postmid.audit import scalar
import numpy as np,math,hashlib
from time import perf_counter as clock
from numba import njit
R,I=cv._RUIN.name,cv._RECREATE.name
GEN=read(D/'results/matched/E728182/winner.json')['program']
assert GEN==read(D/'results/gate/plan.json')['choices']['phase1'][1]
C=cv.compile_program(cv.CLASSIC_SISR_V2_PROGRAM)
M=cv.compile_program(GEN)
H=cv.compile_program(historic()[2])
@njit(cache=True)
def fast_insert(a,b,c,d,e,f,g,h,i):
    out=np.empty(len(a))
    for j in range(len(a)):
        out[j]=.7*b[j]-a[j]+1.7*d[j]-.3*f[j]+.4*h[j]
    return out
F={R:M[R],I:fast_insert}
OPTIONS=[C,M,F,{R:M[R],I:C[I]},{R:C[R],I:fast_insert},H]
class Policy:
    def __init__(self,name,t0,sec,limit,detail=False):
        self.name=name
        self.t0=t0
        self.sec=sec
        self.limit=limit
        self.detail=detail
        self.cost=[0.,0.]
        self.calls=[0,0]
        self.count=[0]*len(OPTIONS)
        self.overhead=0.
        self.rewards=[0.,0.]
        self.times=[0.,0.]
        self.log=[]
        self.events=[]
        self.route=None
        self.last=None
        self.last_t=None
        self.idx=0
        self.metric=None
        self.freeze=False
        self.table=[{k:self.wrap(v,int(k==I)) for k,v in h.items()} for h in OPTIONS]
    def wrap(self,fn,j):
        def action(*x):
            t=clock()
            result=fn(*x)
            self.cost[j]+=clock()-t
            self.calls[j]+=1
            return result
        return action
    def initial(self,value):
        self.start=value
        self.events.append((0,clock()-self.t0,value))
    def update(self,i,value,best):
        self.events.append((i+1,clock()-self.t0,value))
    def select(self,i,f,gap,elapsed):
        name=self.name
        if name=='classic':return 0
        if name=='math':return 1
        if name=='history':return 5
        if name=='early':return int(i<18)
        if name=='reverse':return int(i>=18)
        if name=='cycle':return int((i//6)%2==0)
        if name=='time':return int(elapsed<.025)
        if name=='fraction':return int(elapsed<.15*self.sec)
        if name=='fast':return 2
        if name=='probe':return 2 if i<5 else 0
        if name=='fast18':return 2 if i<18 else 0
        if name=='anchor':return 3
        if name=='insert':return 4
        if elapsed>.85*self.sec:return 0
        if name=='budget':
            # Start with a five-step probe. Continue only while refreshing the incumbent.
            if i>=5 and (gap>=4 or elapsed>=.15*self.sec):
                self.freeze=True
            return 0 if self.freeze else 2
        if name=='recent':return 2 if i<6 or (gap>=16 and gap%20<4) else 0
        if name=='structure':
            if i%6==0:
                # route features by customer, computed once per block
                self.metric=float(np.mean(f[2]+f[4])/(.05+np.mean(np.maximum(0,f[5]))))
                if not i:self.base=self.metric
                self.idx=2 if i<6 or (self.metric>self.base*.96 and gap>=6) else 0
            return self.idx
        if name=='tv':
            if i%8==0:
                s=_stable_scores(M[R](*f))
                self.metric=float(np.abs(rank_law(s)-1/len(s)).sum()/2)
                self.idx=2 if self.metric>.35 and (i<16 or gap>=16) else 0
            return self.idx
        if name=='rate':
            if i<12:return 2 if i<6 else 0
            if i%6==0:
                self.metric=self.rewards[1]/max(self.times[1],1e-10)-self.rewards[0]/max(self.times[0],1e-10)
                self.idx=2 if self.metric>0 and gap<24 else 0
            return self.idx
        raise ValueError(name)
    def choose(self,i,f,best,gap):
        now=clock()
        if self.last_t is not None:
            j=int(self.idx!=0)
            self.times[j]+=now-self.last_t
            self.rewards[j]+=max(0.,self.last-best)
        self.last,self.last_t=best,now
        self.idx=self.select(i,f,gap,now-self.t0)
        self.count[self.idx]+=1
        if self.detail:
            self.log.append([i,now-self.t0,best,self.idx,gap,*self.cost,*self.calls,
                float(f[2].mean()),float(f[4].mean()),float(f[5].mean()),self.metric])
        hooks=self.table[self.idx]
        self.overhead+=clock()-now
        return hooks

def evaluate(c,name,seed,sec=.25,limit=1000,m=0,detail=False):
    t=clock()
    arr=prepare_instance_arrays(c)
    ctl=Policy(name,t,sec if sec else math.inf,limit,detail)
    # use the same timed CW initialization even for fixed iteration diagnostics
    ms=1e6 if sec is None else 1000*max(0.,.93*sec-(clock()-t))
    paths,info=run_cvrp_configured(*arr,config=CONFIGS[m],program={'_policy':ctl},
                           max_iterations=limit,seed=seed,time_budget_ms=ms)
    loss=info['tour_length']
    elapsed=clock()-t
    assert verify_cvrp_solution(c,paths)['valid'] and abs(scalar(c,paths)-loss)<1e-7
    assert abs(loss-ctl.events[-1][2])<1e-7
    ok=sec is None or elapsed<=sec
    return dict(name=name,seed=seed,m=m,sec=sec,size=c['size'],style=c['spatial'],rho=c['fleet_rho_q'],
        length=loss,loss=loss if ok else 1+2*c['size']*float(arr[0].max()),ok=ok,
        elapsed=elapsed,it=info['iterations_completed'],count=ctl.count,
        cost=ctl.cost,calls=ctl.calls,control=ctl.overhead,events=ctl.events,trace=ctl.log,routes=paths)
def warm():
    c=dev()[0]
    for m in (0,5):
        for name in ('classic','math','fast','history'):
            evaluate(c,name,141,None,3,m)

