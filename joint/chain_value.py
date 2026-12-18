"""Estimate the value of extending the final operator while holding its input fixed."""
import sys,json
from pathlib import Path
from time import perf_counter
from collections import Counter
import numpy as np
from .program import action,prepare_instance_arrays,scalar,samples
from .chains import improve
from .search import write

def evaluate(root):
    dest=root/'chains'
    dest.mkdir()
    write(dest/'protocol.json',dict(prefix='4TL, skip L if no previous gain',
        primary='length-2 cyclic transfer vs one-customer at identical prefix',extended=2))
    rows=[]
    with (dest/'paired.jsonl').open('x') as f:
        for role in ['train','eval']:
            for g,i,case,r in samples(root,role):
                arr=prepare_instance_arrays(case)
                p=r['solution']
                if not rows:
                    improve(p,*arr,2)
                    for a in '4TLR':action(p,arr,a)
                current=r['length']
                start=perf_counter()
                for a in '4TL':
                    if a=='L' and r['length']==current:continue
                    z,s=action(p,arr,a)
                    if s>1.e-7:current,p=current-s,z
                prefix=perf_counter()-start
                start=perf_counter()
                old,one=action(p,arr,'R')
                time_r=perf_counter()-start
                start=perf_counter()
                new,two,kind=improve(p,*arr,2)
                time_b=perf_counter()-start
                assert abs(scalar(case,new)+two-current)<1.e-7 and abs(scalar(case,old)+one-current)<1.e-7
                assert two>=one-1.e-7
                x=dict(role=role,g=g,i=i,n=case['size'],original=r['length'],prefix=current,one=one,two=two,
                       kind=kind,prefix_time=prefix,one_time=time_r,two_time=time_b)
                rows.append(x)
                f.write(json.dumps(x)+'\n')
    for role in ['train','eval']:
        z=[r for r in rows if r['role']==role]
        tot=lambda k:sum(r[k] for r in z)
        print(role,len(z),round(tot('one'),3),round(tot('two'),3),
              round(100*(tot('two')-tot('one'))/(tot('prefix')-tot('one')),5),
              round(100*(1-(tot('prefix')-tot('two'))/tot('original')),5),
              Counter(r['kind'] for r in z if r['two']>r['one']+1.e-7),
              np.round(np.percentile([r['two_time']*1e3 for r in z],[50,95,100]),2),
              sum(r['prefix_time']+r['two_time']>.015 for r in z))
if __name__=='__main__':evaluate(Path(sys.argv[1]))