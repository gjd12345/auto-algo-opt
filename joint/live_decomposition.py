"""Cross all terminal transformations on the exact same observed main-search outputs."""
from pathlib import Path
from collections import Counter
import json,sys
from .program import execute,action,sample,prepare_instance_arrays,scalar
from .search import write
from .complexity import as_tree
from math import fsum

def main(root):
    dest=root/'live'
    setup=json.loads((dest/'protocol.json').read_bytes())
    plans={c['policy']:c['finish']['plans']['15'] for c in setup['candidates'][1:]}
    plans.update(fixed4=as_tree('4TLR'),gate4=as_tree('4TLR',True),fixed8=as_tree('8TLR'),short=as_tree('4T'))
    data={(r['i'],r['name'].split('/')[-1]):r['r'] for r in map(json.loads,(dest/'paired.jsonl').read_bytes().splitlines())}
    rows=[]
    for i,c in enumerate(sample(setup['generator'],setup['n'])):
        arrays=prepare_instance_arrays(c)
        z=data[i,'recent']
        cache={}
        results={}
        for name,node in plans.items():
            paths=z['solution']
            value=z['length']
            code=''
            while node['op']:
                a=node['op']
                sig=(tuple(tuple(p) for p in paths),a)
                if sig not in cache:
                    new,gain=action(paths,arrays,a)
                    assert abs(scalar(c,new)-value+gain)<1.e-7
                    cache[sig]=new,gain
                new,gain=cache[sig]
                if gain>1.e-7:
                    paths=new
                    value-=gain
                code+=a
                node=node['branches'][int(gain>1.e-7)]
            results[name]=dict(gain=z['length']-value,code=code)
        rows.append(dict(i=i,n=c['size'],base=z['length'],results=results))
    write(dest/'shared.json',rows)
    for name in plans:
        gain=fsum(x['results'][name]['gain'] for x in rows)
        d=[x['results']['pathwise']['gain']-x['results'][name]['gain'] for x in rows]
        print(name,round(gain,5),round(gain*100/fsum(x['base'] for x in rows),5),sum(v>1.e-7 for v in d),
              sum(v< -1.e-7 for v in d),Counter(x['results'][name]['code'] for x in rows))
if __name__=='__main__':main(Path(sys.argv[1]))