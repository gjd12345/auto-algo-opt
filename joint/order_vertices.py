"""Learn the order in which to expose admissible strings using realized prefix value."""
from pathlib import Path
import sys,json
import numpy as np
from .program import action,scalar,prepare_instance_arrays,samples
from .progressive import improve
from .search import write

def collect(root,group,choices):
    result=[]
    old={(r['g'],r['i']):r for r in map(json.loads,(root/'chains/paired.jsonl').read_bytes().splitlines())}
    for g,i,c,r in samples(root,group):
        d=prepare_instance_arrays(c)
        paths=r['solution']
        cost=r['length']
        for a in '4TL':
            if a=='L' and cost==r['length']:continue
            nxt,s=action(paths,d,a)
            if s>1.e-7:paths,cost=nxt,cost-s
        archived=old[g,i]
        assert abs(archived['prefix']-cost)<1.e-7
        if not archived['two']>1.e-7:continue
        profiles={}
        for k in choices:
            events=[]
            z,val,label=improve(paths,*d,mode=k,trace=events,chunk=16)
            assert abs(scalar(c,z)+val-cost)<1.e-7 and abs(val-archived['two'])<1.e-7
            profiles[k]=[next(e[2] for e in events if e[0]>=e[1]*p/4) for p in (1,2,3,4)]
        result.append(dict(g=g,i=i,n=c['size'],profiles=profiles))
    return result

def run(root):
    choices=['natural','short','external','detour','boundary']
    dest=root/'chains'
    def table(z,names):
        scores={k:np.sum([r['profiles'][k] for r in z],0) for k in names}
        print('nonzero',len(z))
        for k,v in scores.items():print(k,np.round(v,3))
        return scores
    a=collect(root,'train',choices)
    s=table(a,choices)
    winner=max(s,key=lambda k:s[k][:3].sum())
    write(dest/'order_fit.json',dict(winner=winner,rows=a))
    print('winner',winner)
    names=list(dict.fromkeys([winner,'natural','short']))
    b=collect(root,'eval',names)
    table(b,names)
    write(dest/'order_transfer.json',b)

if __name__=='__main__':run(Path(sys.argv[1]))