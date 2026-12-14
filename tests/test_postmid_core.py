import numpy as np
import pytest
from postmid.breakpoints import hull, rank_law
from postmid.policy import search,regret
from postmid.online_check import smallest
from postmid.develop import dev,verify_cvrp_solution
from postmid.tsp_scale import canonical,lattice

def test_hull():
    assert hull([0,0,0,0],[0,0,-1,1])==[0.]
    assert hull([0,1,0],[-1,0,1])==[-1,1]
    rng=np.random.default_rng(938)
    for n in (2,5,32):
        b,u=rng.normal(size=(2,n))
        true=[]
        for j in range(n):
            for i in range(j):
                x=(b[j]-b[i])/(u[i]-u[j])
                if -1<=x<=1 and max(b+x*u)<=b[i]+x*u[i]+1e-12:true.append(x)
        assert np.allclose(hull(b,u),sorted(true))
    assert np.allclose(rank_law(np.array([1,1,0])),[np.cbrt(2/3)/2]*2+[1-np.cbrt(2/3)])

def test_rollout():
    def observe(m,j,r):return (100+m*.01 if j==-1 else 100-2*m),1.
    a=search(observe,list(range(6)),'shrink',limit=7,seconds=10)
    assert len(a['log'])==7 and a['m']!=0
    b=search(observe,[0,1],'fixed',limit=3,seconds=1.5)
    assert not b['complete'] and b['j']==-1
    assert regret(np.array([2,2,3]),np.array([2,1,0]))==(2,2)

def test_verifier():
    r=dev()[0]
    paths=[[0,j+1,0] for j in range(len(r['demands']))]
    assert verify_cvrp_solution(r,paths)['valid']
    for bad in (True,1.,1.01,np.bool_(True)):
        paths[0][1]=bad
        assert not verify_cvrp_solution(r,paths)['valid']

def test_tight_scale():
    assert smallest(3)==(7,5,3,5)
    d=lattice(4)
    assert np.array_equal(canonical(d)[0],canonical(1e-9*d)[0])
