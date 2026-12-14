"""Can verified graph savings be reinvested in another improving step?"""
from pathlib import Path
from time import perf_counter
import json,sys
from .program import action,samples,scalar,prepare_instance_arrays
from .search import write

def run(root):
    p=root/'chains'
    rows=[]
    for role in ('train','eval'):
        for g,i,c,r in samples(root,role):
            paths=r['solution']
            base=r['length']
            arr=prepare_instance_arrays(c)
            for a in '4TL':
                if a=='L' and base==r['length']:continue
                z,v=action(paths,arr,a)
                if v>1.e-7:base,paths=base-v,z
            if not rows:action(paths,arr,'G')
            start=perf_counter()
            z,v=action(paths,arr,'G')
            first=perf_counter()-start
            assert abs(scalar(c,z)+v-base)<1.e-7
            y=dict(g=g,i=i,n=c['size'],value=base,role=role,first=v,time=first,options={})
            cache={}
            for seq in ['G','T','L','GT','TG','GGG','GTL']:
                elapsed=0.
                gain=0.
                current=z
                for a in seq:
                    if v<=1.e-7:break
                    key=(tuple(tuple(w) for w in current),a)
                    if key not in cache:
                        t=perf_counter()
                        after,amt=action(current,arr,a)
                        dt=perf_counter()-t
                        assert abs(scalar(c,after)+amt+gain+v-base)<1.e-7
                        cache[key]=(after,amt,dt)
                    nxt,amt,dt=cache[key]
                    elapsed+=dt
                    if amt>1.e-7:gain,current=gain+amt,nxt
                    elif seq=='GGG':break
                y['options'][seq]=dict(gain=gain,seconds=elapsed)
            rows.append(y)
    write(p/'reinvest.json',rows)
    for role in ('train','eval'):
        r=[x for x in rows if x['role']==role]
        print(role,sum(x['first'] for x in r),sum(x['time'] for x in r))
        for seq in rows[0]['options']:
            z=[x['options'][seq] for x in r]
            print(seq,round(sum(v['gain'] for v in z),3),sum(v['gain']>1.e-7 for v in z),round(sum(v['seconds'] for v in z)*1e3/len(z),3))
if __name__=='__main__':run(Path(sys.argv[1]))