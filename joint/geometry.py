"""Adaptive candidate graph search on disjoint matched panels."""
from .discover import make,runset,collect
from .search import write,key
from .sample import sample
from . import routing
from pathlib import Path
import sys

def variants():
    return [make('recent'),make('plain','classic'),make('strict',structure='strict'),
            *[make('graph'+str(n),degree=n) for n in (6,9,12,16,24)],
            *[make('g12_'+m,degree=12,graph_mode=m)
              for m in ('intensify','explore','after','refresh')],
            make('g12_classic','classic',degree=12),
            make('g12_six','six',degree=12),
            make('g12_long','longer',degree=12),
            make('g12_short','shorter',degree=12)]
def main(root):
    root.mkdir()
    pool=variants()
    write(root/'design.json',dict(candidates=pool,seed=91357,sample=9350712,count=24,
         seconds=.25,rounds=1000,order=99013))
    routing.warm('cvrp')
    d=collect(runset(root/'timed.jsonl',sample(9350712,24),pool,91357,.25,1000,99013))
    write(root/'summary.json',d)
    print(sorted((round(x['loss'],2),k,x['it'],x['ok']) for k,x in d.items()))
if __name__=='__main__':main(Path(sys.argv[1]))
