from .fetch import root,names,opt
import re,math,numpy as np
def load(name):
    if name.startswith('dev'):
        n=int(name[4:])
        rng=np.random.default_rng(819+n)
        return (rng.integers(0,1001,(n+int(name[3]=='C'),2)).tolist(),
                [0]+rng.integers(1,11,n).tolist() if name[3]=='C' else None,100)
    raw=(root/(name+('.vrp' if name in names else '.tsp'))).read_text()
    assert 'EUC_2D' in raw
    n=int(re.search(r'DIMENSION\s*:\s*(\d+)',raw)[1])
    def block(k):
        rows=[x.split() for x in raw.split(k)[1].strip().splitlines()[:n]]
        assert [int(r[0]) for r in rows]==list(range(1,n+1))
        return rows
    xy=[list(map(float,r[1:3])) for r in block('NODE_COORD_SECTION')]
    if name in opt:return xy,None,0
    assert raw.split('DEPOT_SECTION')[1].split()[:2]==['1','-1']
    w=[int(r[1]) for r in block('DEMAND_SECTION')]
    assert w[0]==0
    return xy,w,int(re.search(r'CAPACITY\s*:\s*(\d+)',raw)[1])
def check(data,sol):
    xy,w,q=data
    assert all(type(i)==int for i in (sol if w is None else [i for r in sol for i in r]))
    if w is None:
        assert sorted(sol)==list(range(len(xy)))
        paths=[sol+[sol[0]]]
    else:
        paths=sol
        assert all(len(r)>2 and r[0]==r[-1]==0 and sum(w[i] for i in r)<=q for r in paths)
        assert sorted(i for r in paths for i in r[1:-1])==list(range(1,len(xy)))
    return sum(math.floor(math.dist(xy[a],xy[b])+.5) for r in paths for a,b in zip(r,r[1:]))
def reference(n):
    if n in opt:return opt[n],0
    raw=(root/(n+'.sol')).read_text()
    paths=[[0]+list(map(int,x.split(':')[1].split()))+[0] for x in raw.splitlines() if x.startswith('Route')]
    val=check(load(n),paths)
    assert val==float(raw.split('Cost')[1].split()[0]),(n,val,raw[-40:])
    return val,len(paths)
if __name__=='__main__':
    for n in [*names,*opt]:print(n,len(load(n)[0]),reference(n))