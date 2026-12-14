from .data import load,names,opt,root
from .fetch import urls
from pathlib import Path
from hashlib import sha256
import json,numpy,numba,platform,psutil
def sha(p):return sha256(p.read_bytes()).hexdigest()
def budget(n):
    m=len(load(n)[0])
    if n in opt:return 4 if m<2000 else 8 if m<4000 else 20
    return 3 if m<1200 else 6 if m<2500 else 12 if m<4000 else 32
def read(f):
    rows=[json.loads(x) for x in Path('finalbench/'+f+'.jsonl').read_text().splitlines()]
    assert len(rows)==3 and all(x['elapsed']<=x['b'] for x in rows)
    return [x['value'] for x in rows]
if __name__=='__main__':
    assert sha(Path('finalbench/candidate.py'))==sha(Path('finalbench/direct3.py'))
    ratio=sum(x/y for x,y in zip(read('candidate'),read('direct2')))/3
    lock=dict(base='6292d7f20382c5e029297c90085aeae6cbcc335e',dev_ratio=ratio,
        arms=['classic','guided','direct3' if ratio<1 else 'direct2'],
        jobs={n:budget(n) for n in [*names,*opt]},seed=141,threads=1,
        primary='paired common feasible on-time, per family, equal-case mean 100*(1-A/B); also ratio of sums, W/T/L. All pairwise. No imputation. All attempts reported. No reselection.',
        interval='paired case bootstrap 10000 percentile 95%, reset default_rng(141) per pair; descriptive only',
        deployment='wall including rounded distance, free fleet, single warm product per arm; 3 GiB sampled RSS target; one run per instance; no pooled design inference',
        versions=[platform.platform(),platform.python_version(),numpy.__version__,numba.__version__,psutil.__version__],
        inputs={n:[url,sha(root/n)] for n,url in urls.items()})
    print(lock['arms'],ratio)
    with open('finalbench/lock.json','x') as f:json.dump(lock,f,indent=2)