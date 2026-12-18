from .engine import *
import sys,random,json
FIT=[0,1,6,7,8,9,14,15,16,17,22,23]
CHECK=[i for i in range(30) if i not in FIT]
BASE=['classic','math','early','reverse','cycle','fast','anchor','insert']
FIX=['time','fraction','probe','fast18']
ADAPT=['recent','structure','tv','rate']
def batch(out,tasks):
    rng=random.Random(9334)
    cases=dev()
    with (Y/'evidence'/out).open('x') as f:
        for j,(i,sec,limit,m,names,detail,seed) in enumerate(tasks):
            names=list(names);rng.shuffle(names)
            initial=[]
            for name in names:
                r=evaluate(cases[i],name,seed,sec,limit,m,detail)
                initial.append(r['events'][0][2])
                if sec is None:assert r['it']==limit
                f.write(json.dumps(dict(i=i,**r))+'\n')
                f.flush()
            assert max(initial)-min(initial)<1e-7
            if j%10==0:print(out,j,flush=True)
def main():
    warm()
    batch('rounds.jsonl',[(i,None,72,0,BASE,True,7113) for i in FIT])
    batch('timing.jsonl',[(i,s,1000,0,BASE[:6]+FIX+ADAPT if s==.25 else ['classic','math','early','fast18'],False,7113)
        for s in [.25,.1,.5,1.,2.] for i in (FIT if s==.25 else [0,7,14,17] if s<=.5 else [7,17])])
    batch('cross.jsonl',[(i,.25,1000,5,['classic','math','early','fast18','recent'],False,7113) for i in FIT])
if __name__=='__main__':main()
