from itertools import combinations_with_replacement, product

from postmid.fleet import balanced_split, project, solve_exact
from postmid.fleet_study import check, prepare_instance_arrays, synthetic


def test_pair_projection_exhaustive():
    for size in range(2, 7):
        nodes = list(range(size))
        for w in combinations_with_replacement(range(1, 6), size):
            a,b,z = balanced_split(nodes,w)
            assert a and b and sorted(a+b) == nodes
            assert sum(w[v] for v in a) == z
            optimum = min(abs(sum(x*t for x,t in zip(w,s)))
                          for s in product((-1,1), repeat=size))
            assert sum(w)-2*z == optimum


def test_integral_guard_and_timeout():
    assert project(None,[0,1.2,1],2,2,seed=1) is None
    assert project(None,[0,1,1],2,1,seed=1,deadline=0) is None
    assert project(None,[0,6,6,6],10,2,seed=1,steps=3) is None


def test_opt_in_and_original_integration():
    case = synthetic(1)
    k = case["k_vehicles"]
    d,w,q = prepare_instance_arrays(case, "euc_2d_nint")
    before = []
    paths,stats = solve_exact(d,w,q,k,mode="early",extra_ms=500,max_iterations=1,
                              on_initial=lambda routes: before.append(check(routes,d,w,q,k)))
    assert stats["tour_length"] == check([r[1:-1] for r in paths],d,w,q,k)
    assert len(before) == 1 and stats['iterations_completed'] == 1
