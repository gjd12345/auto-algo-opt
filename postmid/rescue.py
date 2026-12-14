"""Targeted regression on failures, and hash-selected controls. No claim of fresh inference."""
from .fleet import project,cv,legacy
from .fleet_study import check,prepare_instance_arrays
from tools.eval_bilevel_v3 import load_suite
from time import perf_counter
from pathlib import Path
import json,sys,hashlib
def run(case):
    t=perf_counter()
    d,w,q=prepare_instance_arrays(case,'euc_2d_nint')
    k=case['k_vehicles']
    log=dict(case=case['instance_id'],penalty=1+2*(len(w)-1)*float(d.max()))
    def repair(r,matrix,demands,capacity,k):
        p=project(matrix,demands,capacity,k,seed=121296,log=log,deadline=min(t+.42,perf_counter()+.05))
        log['hit']=p is not None
        if p is None:
            return legacy.repair_exact_k(r,matrix,demands,capacity,k)
        return p
    def capture(r):
        log['initial']=check(r,d,w,q,k)
        log['saved']=[list(map(int,x)) for x in r]
        log['init_s']=perf_counter()-t
    try:
        r,stats=cv.run_sisr_v2(d,w,q,target_k=k,fleet_mode='exact_k',seed=121296,
            max_iterations=120,initial_repair=repair,on_initial=capture,
            time_budget_ms=max(0.,(.45+t-perf_counter())*1000))
        log['routes']=[list(map(int,x[1:-1])) for x in r]
        log['cost']=check(log['routes'],d,w,q,k)
    except ValueError as e:
        if not str(e).startswith('exact_k_repair_failed:'):raise
    log['elapsed']=perf_counter()-t
    log['strict']='cost' in log and log['elapsed']<=.5
    return log
def main(root):
    cases=load_suite('cvrp','cvrp_ext_cvrplib_x_100')['instances']
    bad=set(json.loads((root/'report.json').read_bytes())['original_failures'])
    key=lambda c:hashlib.sha256(c['instance_id'].encode()).hexdigest()
    easy=sorted([c for c in cases if c['instance_id'] not in bad],key=key)[:16]
    from .fleet_study import synthetic
    run(synthetic(1))
    with (root/'rescue.jsonl').open('x') as f:
        for c in sorted([c for c in cases if c['instance_id'] in bad]+easy,key=key):
            row=run(c)
            f.write(json.dumps(dict(**row,failed_before=row['case'] in bad))+'\n')
            f.flush()
if __name__=='__main__':main(Path(sys.argv[1]))
