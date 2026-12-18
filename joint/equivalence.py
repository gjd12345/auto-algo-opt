"""Compare the optimized repair with the generic hook on matched full paths."""
from .discover import make,runset,collect,routing,sample,write
from pathlib import Path
import sys

def main(path):
    path.mkdir()
    spec=[make('classic','classic'),make('recent'),make('graph12',degree=12),
          make('limit',opening=.462),make('below',opening=-.4)]
    pool=spec+[dict(c,policy='native_'+c['policy'],compiled=True) for c in spec]
    routing.warm('cvrp')
    cases=sample(9350712,24)[::3]
    z=runset(path/'raw.jsonl',cases,pool,78132,None,48,9991)
    for c in spec:
        k=c['policy']
        for x,y in zip(z['strong/'+k],z['strong/native_'+k]):
            assert x['r']['solution']==y['r']['solution'],(k,x['i'])
            assert [(i,v) for i,t,v in x['r']['events']]==[(i,v) for i,t,v in y['r']['events']]
    out=collect(z)
    write(path/'totals.json',out)
    print({k:round(v['elapsed'],3) for k,v in out.items()})
if __name__=='__main__':main(Path(sys.argv[1]))
