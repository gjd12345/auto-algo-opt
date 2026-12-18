"""Re-rank archived main structures after applying a common family of terminal designs."""
from pathlib import Path
from time import perf_counter
from collections import Counter
import sys,json
import numpy as np
from .complexity import as_tree
from .program import action,prepare_instance_arrays,scalar,sample
from .search import write
from .interaction import signature
names=['recent','graph12','classic','graph12classic']
def build(root):
    dest=root/'pipeline'
    dest.mkdir()
    src=root/'data'
    cfg=json.loads((src/'interaction.protocol.json').read_bytes())
    tree=json.loads((root/'auto/pathwise.plan.json').read_bytes())['candidate']['finish']['plans']['15']
    variants=dict(raw=as_tree(''),short=as_tree('4T'),core=as_tree('4TLR',True),long=as_tree('8TLR',True),learned=tree)
    write(dest/'protocol.json',dict(main=names,variants=variants,primary='graph12 versus recent after learned 15ms transformation',
          holdout='4 consecutive 24-case folds; no selection by held-out scores',generation=cfg['generator']))
    cases=sample(cfg['generator'],cfg['n'])
    assert list(map(signature,cases))==cfg['case_hashes']
    runs=[]
    with (dest/'results.jsonl').open('x') as f:
        for x in map(json.loads,(src/'interaction.jsonl').read_bytes().splitlines()):
            if x['name'] not in names:continue
            i=x['i']
            r=x['r']
            c=cases[i]
            arr=prepare_instance_arrays(c)
            assert r['ok'] and abs(scalar(c,r['solution'])-r['length'])<1.e-7
            if not runs:
                for a in '8TLR':action(r['solution'],arr,a)
            cache={}
            out={}
            for k,t in variants.items():
                path=r['solution']
                cost=r['length']
                seconds=0.
                code=''
                while t['op']:
                    a=t['op']
                    sig=(tuple(tuple(p) for p in path),a)
                    if sig not in cache:
                        start=perf_counter()
                        nxt,gain=action(path,arr,a)
                        dt=perf_counter()-start
                        assert abs(scalar(c,nxt)-cost+gain)<1.e-7
                        cache[sig]=nxt,gain,dt
                    nxt,gain,dt=cache[sig]
                    code+=a
                    seconds+=dt
                    if gain>1.e-7:path,cost=nxt,cost-gain
                    t=t['branches'][int(gain>1.e-7)]
                out[k]=dict(cost=cost,code=code,time=seconds)
            record=dict(i=i,main=x['name'],base_time=r['elapsed'],steps=out,states=len(cache))
            f.write(json.dumps(record)+'\n')
            runs.append(record)
    assert len(runs)==4*96
    analyse(runs,dest)
def analyse(runs,dest):
    tab={(r['i'],r['main']):r for r in runs}
    variants=list(runs[0]['steps'])
    a=np.array([[[tab[i,n]['steps'][k]['cost'] for k in variants] for n in names] for i in range(96)])
    total=a.sum(0)
    print(variants)
    for j,n in enumerate(names):
        print(n,np.round(total[j],2),np.round(100*(1-total[j]/total[0,0]),4),[sum(tab[i,n]['steps'][k]['time']+tab[i,n]['base_time']>.25 for i in range(96)) for k in variants])
    print('graph effects',np.round(100*(1-total[1]/total[0]),4),np.round(100*(1-total[3]/total[2]),4))
    log=[]
    for b in range(4):
        test=np.arange(96)//24==b
        train=a[~test].sum(0)
        held=a[test].sum(0)
        m=int(train[:,0].argmin())
        f=np.unravel_index(train.argmin(),train.shape)
        decisions={'base':(0,0),'fixed':(0,train[0].argmin()),'sequential':(m,train[m].argmin()),
                   'joint':f,'anchor':(0,4)}
        log.append({k:dict(main=names[i],terminal=variants[j],length=held[i,j]) for k,(i,j) in decisions.items()})
    for k in log[0]:
        print(k,round(100*(1-sum(row[k]['length'] for row in log)/total[0,0]),4),[(row[k]['main'],row[k]['terminal']) for row in log])
    write(dest/'summary.json',dict(variants=variants,names=names,totals=total.tolist(),folds=log))
if __name__=='__main__':build(Path(sys.argv[1]))