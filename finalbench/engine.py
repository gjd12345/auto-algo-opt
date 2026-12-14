from .pilot import matrix,clock,np,load,check,direct
from joint import routing,other
from agent_skill_loop.interface_design import tsp_v2
import inspect,json,sys,psutil,traceback,threading,gc
from pathlib import Path
from importlib import import_module
path=Path('docs/heuristic-design-research/plans/pathwise.json')
spec=json.loads(path.read_bytes())['candidate']
classic=dict(routing.candidates('cvrp')[0],compiled=True)
# The upstream template ignores time_budget_ms. Add a boundary between full rounds.
src=inspect.getsource(tsp_v2.tsp_v2_alpha_gls)
loop='for iteration in range(iterations):'
assert src.count(loop)==1
src=src.replace(loop,loop+'\n        if clock() >= time_budget_ms/1000:\n            iterations=iteration\n            break')
env=dict(vars(tsp_v2),clock=clock)
exec(src,env)
tour=env['tsp_v2_alpha_gls']
def arrays(data):
    xy,w,q=data
    d=matrix(xy)
    weights=np.asarray(w,float)
    d.flags.writeable=weights.flags.writeable=False
    return d,weights,float(q)
def solve(arm,data,b,rounds=1000):
    if arm.startswith('direct'):return direct(import_module('finalbench.'+arm),data,b)
    if data[1] is not None:
        r=routing.solve('cvrp',spec if arm=='guided' else classic,data,141,b,rounds)
        return {k:r[k] for k in ['solution','elapsed','length','it','initial','used','calls','final']}
    hook=other._hooks()['full' if arm=='guided' else 'classic']
    t=clock()
    sol,info=tour(matrix(data[0]),hook,time_budget_ms=1000*(t+.96*b),
                  template_options=dict(seed=141,max_iterations=rounds))
    return dict(solution=sol,elapsed=clock()-t,length=info['best_cost'],it=info['iterations_completed'],kicks=info['kicks'])
def warm(arm):
    if arm.startswith('direct'):import_module('finalbench.'+arm).warm()
    else:
        routing.prepare_instance_arrays=arrays
        routing.verify_cvrp_solution=lambda data,paths:dict(valid=check(data,paths)>0)
        for n in ['devC260','devT100']:
            assert solve(arm,load(n),120,2)['it']==2
def run(arm,n,b):
    data=load(n)
    gc.collect()
    proc=psutil.Process()
    stop=threading.Event()
    rss=[proc.memory_info().rss]
    def watch():
        while not stop.wait(.01):rss[0]=max(rss[0],proc.memory_info().rss)
    thread=threading.Thread(target=watch,daemon=True)
    thread.start()
    r=dict(case=n,arm=arm,b=b,valid=False,ontime=False)
    t=clock()
    try:
        r.update(solve(arm,data,b))
        r['ontime']=r['elapsed']<=b
        val=check(data,r['solution'])
        assert abs(val-r.get('length',val))<1e-6
        r.update(valid=True,value=val,vehicles=len(r['solution']) if data[1] else 0)
    except Exception:
        r.setdefault('elapsed',clock()-t)
        r['error']=traceback.format_exc()
    finally:
        stop.set()
        thread.join()
    r['MiB']=round(rss[0]/2**20,2)
    print(n,arm,r.get('value'),r.get('it'),r['elapsed'],r['MiB'],r.get('error',''),flush=True)
    return r
if __name__=='__main__':
    arm=sys.argv[1]
    warm(arm)
    formal=sys.argv[2]=='formal'
    jobs=json.loads(Path('finalbench/lock.json').read_bytes())['jobs'] if formal else {'devC550':3,'devC2000':5,'devT1200':3,'devT3100':7,'devC5500':12}
    with open('finalbench/'+sys.argv[2]+'-'+arm+'.jsonl','x') as f:
        for n,b in jobs.items():print(json.dumps(run(arm,n,b),default=lambda x:x.tolist()),file=f,flush=True)