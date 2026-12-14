"""Generate ruin coefficients using total variation of the actual rank sampler."""
from .develop import *
from .breakpoints import rank_law,_stable_scores
import sys
class Anchors(Trace):
    def __init__(self):
        super().__init__(.6,.65)
        self.lines=[]
    def observe_anchor(self,columns,scores,rank,anchor):
        b,u=columns[1].copy(),columns[4].copy()
        assert np.array_equal(_stable_scores(b+.65*u),scores)
        self.lines.append((b,u))

def propose(lines,n):
    edges=np.linspace(-1.,1.,129)
    weight=np.zeros(128)
    first=np.zeros(128)
    for b,u in lines:
        values=np.stack([_stable_scores(b+t*u) for t in edges])
        mass=np.stack([rank_law(v) for v in values])
        assert np.allclose(mass.sum(1),1)
        tv=np.abs(np.diff(mass,axis=0)).sum(1)/2
        weight+=tv
        first+=np.argmax(values,axis=1)[1:]!=np.argmax(values,axis=1)[:-1]
    w=np.cumsum(weight)
    result=[]
    for f in (np.arange(n)+.5)/n:
        j=int(np.searchsorted(w,f*w[-1]))
        x=float((edges[j]+edges[j+1])/2)
        if x not in result:result.append(x)
    for j in np.argsort(-weight):
        x=float((edges[j]+edges[j+1])/2)
        if len(result)==n:break
        if x not in result:result.append(x)
    return result,weight.tolist(),first.tolist()

def main(out):
    cases=dev()
    bank=json.loads((out.parent/'results/cvrp1/bank.json').read_bytes())
    lines=[]
    solve(cases[0],5,program(.6,.65),1)
    t=time.process_time()
    for i in bank['cal']:
        fn=Anchors()
        solve(cases[i],5,fn,18)
        lines.extend(fn.lines)
    values,weights,first=propose(lines,6)
    overhead=time.process_time()-t
    methods={'tv':values,'grid':np.linspace(-1,1,6).tolist(),
             'random':np.random.default_rng(1042).uniform(-1,1,6).tolist()}
    report=dict(n=len(lines),overhead=overhead,tv=weights,top=first,methods=methods,winners={})
    seedrows=[json.loads(z) for z in (out.parent/'results/matched/E728181/scores.jsonl').read_bytes().splitlines()]
    base=next(x['loss'] for x in seedrows if x['m']==5 and x['source']=='transfer')
    with (out/'anchors.jsonl').open('x') as f:
        for name,candidates in methods.items():
            def run(a,indices):
                sums=0
                for i in indices:
                    r=solve(cases[i],5,program(.6,a),18)
                    sums+=r['loss']
                    dump(f,method=name,i=i,a=a,**r)
                return sums
            scores=[(base,.65)]+[(run(a,bank['fit']),a) for a in candidates]
            best,a=min(scores,key=lambda x:x[0])
            if a==.65:
                test=json.loads((out/'factorial.json').read_bytes())[0]
                assert test['m']==5 and test['h']==program(.6,.65)
                v=test['audit']
            else:v=run(a,bank['audit'])
            report['winners'][name]=dict(scores=scores,best=best,a=a,audit=v)
            print(name,best,a,v)
    with (out/'anchors.json').open('x') as f:json.dump(report,f)
if __name__=='__main__':main(Path(sys.argv[1]))
