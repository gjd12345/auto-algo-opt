"""Prospective matched design, real responses only. One immutable directory per run."""
from .develop import *
from agent_skill_loop.bilevel_v3.outer_orchestrator import _live_reply
from tools.run_quality_evolution import ENDPOINT,MODEL
import sys,sqlite3
M=[0,1,5,13]
FIT=[0,3,6,9,13,16,20,24,27]
SELECT=[2,5,8,10,12,14,15,18,19,21,22,23,26,28,29]
SEEDS=[728181,728182,728183]
CAP=100
SLOTS=26
CPU=60
def mutate(v):
    a,b,c,d,e,f=map(float,v)
    return cv._program(f'({a})*removal_saving_norm+({b})*route_shell_excess+({c})*route_detour_norm',
        f'0.7*regret2_norm-delta_len_norm+({d})*radius_increase_norm+({e})*after_load_frac+({f})*is_new_route')

def run(base,arm,seed,env):
    if arm not in list("BCDE") or seed not in SEEDS:raise ValueError("arm")
    cfg=json.loads((base/'freeze.json').read_bytes())
    if cfg!=freeze():raise ValueError("freeze")
    folder=base/(arm+str(seed))
    folder.mkdir()
    setting=dict(line.split('=',1) for line in env.read_text(encoding='utf-8-sig').splitlines()
                 if line.startswith(('PARATERA_ENDPOINT=','PARATERA_API_KEY=')))
    if not setting['PARATERA_ENDPOINT'].strip(" '\"")==ENDPOINT=='https://llmapi.paratera.com/v1/chat/completions':raise ValueError('endpoint')
    key=setting['PARATERA_API_KEY'].strip(" '\"")
    if len(key)<=10:raise ValueError('key')
    db=sqlite3.connect(folder/'calls.db')
    db.execute('create table requests(id integer primary key, prompt text, status text)')
    wall=time.perf_counter()
    start=time.process_time()
    cpu=lambda:time.process_time()-start
    n=0
    def ask(prompt):
        nonlocal n
        if n>=CAP or cpu()>CPU or (base/'STOP').exists():raise RuntimeError('stopped')
        n+=1
        with db:db.execute('insert into requests values(?,?,?)',(n,prompt,'reserved'))
        usage={}
        before=time.perf_counter()
        try:
            content=_live_reply(prompt,seed*1000+n,key,usage)
        except Exception:
            (base/'STOP').touch()
            with db:db.execute('update requests set status=? where id=?',(json.dumps(dict(error=True,usage=usage)),n))
            raise RuntimeError('provider failure') from None
        try:
            r=json.loads(content)
            if not isinstance(r,list) or len(r)>6 or not all(type(x) in (int,float) and -13<=x<=13 for x in r):r=None
        except (ValueError,RecursionError):r=None
        with db:db.execute('update requests set status=? where id=?',(json.dumps(dict(values=r,usage=usage,seconds=time.perf_counter()-before)),n))
        return r
    cases=dev()
    archive=[]
    file=(folder/'scores.jsonl').open('x')
    def assess(m,h,source,ids=FIT,steps=18):
        rows=[]
        for i in ids:
            if cpu()>=CPU:raise TimeoutError
            rows.append(dict(i=i,**solve(cases[i],m,h,steps)))
        row=dict(m=m,program=h,source=source,loss=sum(x['loss'] for x in rows),rows=rows,cpu=cpu())
        dump(file,**row)
        if cpu()>CPU:raise TimeoutError
        return row
    rules=[cv.CLASSIC_SISR_V2_PROGRAM,cv.THEOREM_A2_ANALYTICAL_PROGRAM,program(.6,.65)]
    neutral=rules[0]
    if arm=='D':
        r=ask('CVRP. Order three distinct structure IDs from [0,1,5,13] for short tests. 0 string regret soft, 1 string regret strict, 5 string greedy strict, 13 radial greedy strict. Return JSON integer array only.')
        ids=list(dict.fromkeys([j for j in (r or []) if type(j)==int and j in M]+M))[:3]
        short=[assess(m,neutral,'pilot',FIT[:3],8) for m in ids]
        ids=[x['m'] for x in sorted(short,key=lambda x:x['loss'])[:2]]
    else:ids=[0] if arm=='B' else M
    for m in ids:archive.append(assess(m,neutral,'neutral'))
    def best():return min(archive,key=lambda z:z['loss'])
    active=best()['m']
    if arm!='E':archive.append(assess(active,rules[2],"transfer"))
    if arm=='E':
        # Common transferred rule yields a matched gain, not a neutral-only ranking.
        for m in ids:archive.append(assess(m,rules[2],'transfer'))
        active=best()['m']
    def count():return len(archive)+(3 if arm=='D' else 0)
    history=[]
    bad=stale=0
    switched=False
    while count()<SLOTS and n<CAP and cpu()<CPU*.70 and bad<3 and stale<12:
        before=best()['loss']
        if arm=='E':
            def forecast(m):
                values=[x['loss'] for x in archive if x['m']==m]
                g=values[0]-min(values)
                return min(values)-(g+.0025*before)/(len(values)+1)/len(values)
            active=min(ids,key=forecast)
        if arm=='D' and stale>=6 and not switched:
            switched=True
            r=ask('CVRP stuck. Suggest alternative ID in [0,1,5,13] for 0 string regret soft, 1 string regret strict, 5 string greedy strict, 13 radial greedy strict. Current '+str(active)+'. Return JSON [id].')
            if r and type(r[0])==int and r[0] in M and r[0]!=active:
                row=assess(r[0],best()['program'],'retest')
                archive.append(row)
                active=best()['m']
            continue
        prompt=('CVRP structure '+str(active)+' (0 string regret soft,1 string regret strict,5 string greedy strict,13 radial greedy strict). Maximize ruin score a*removal_saving+b*shell_excess+c*detour and insert score 0.7*regret-delta_length+d*radius_increase+e*after_load_fraction+f*new_route. Normalized features. Minimize total length. Propose ONE diverse mutation as JSON numeric array [a,b,c,d,e,f] in [-2,2] only. Best total '+str(round(before,3))+'; recent [structure,coefficients,total] '+json.dumps(history[-6:]))
        r=ask(prompt)
        if not r or len(r)!=6 or any(abs(x)>2 for x in r):
            bad+=1
            continue
        h=mutate(r)
        if any(x['m']==active and x['program']==h for x in archive):
            bad+=1
            continue
        bad=0
        row=assess(active,h,'mutation')
        archive.append(row)
        history.append([active,r,round(row['loss'],3)])
        stale=stale+1 if best()['loss']>=before else 0
    top=sorted(archive,key=lambda z:z['loss'])[:2]
    selected=min([assess(z['m'],z['program'],'select',SELECT,32) for z in top],key=lambda z:z['loss'])
    file.close()
    with (folder/'winner.json').open('x') as f:
        json.dump(dict(arm=arm,seed=seed,n=n,count=count(),m=selected['m'],program=selected['program'],
            fit=next(z["loss"] for z in top if (z["m"],z["program"])==(selected["m"],selected["program"])),best_fit=best()["loss"],selection=selected['loss'],cpu=cpu(),wall=time.perf_counter()-wall),f)
def freeze():
    return dict(files={str(x):hashlib.sha256(x.read_bytes()).hexdigest() for x in
        [Path('postmid/live.py'),Path('agent_skill_loop/bilevel_v3/outer_orchestrator.py'),Path('tools/run_quality_evolution.py'),Path('agent_skill_loop/client.py'),Path('postmid/develop.py'),Path(cv.__file__),Path('agent_skill_loop/bilevel_v3/task_adapters.py')]},
        pool=hashlib.sha256(json.dumps([cv.CLASSIC_SISR_V2_PROGRAM,program(.6,.65)]).encode()).hexdigest(),arms='BCDE',seeds=SEEDS,fit=FIT,selection=SELECT,model=MODEL,calls=CAP,cpu=CPU,slots=SLOTS)
if __name__=='__main__':
    path=Path(sys.argv[1])
    if len(sys.argv)==2:
        path.mkdir()
        (path/'freeze.json').write_text(json.dumps(freeze()))
        jobs=[dict(id=a+str(s),command=[sys.executable,'-B','-m','postmid.live',str(path),a,str(s),str(Path.cwd().parent/'auto-algo-opt'/'.env')],
               cwd=str(Path.cwd()),env=dict(OPENBLAS_NUM_THREADS='1',OMP_NUM_THREADS='1',NUMBA_CACHE_DIR=str(path.parent.parent/'jit')))
              for s in SEEDS for a in 'BCDE']
        (path/'jobs.json').write_text(json.dumps(jobs))
    else:run(path,sys.argv[2],int(sys.argv[3]),Path(sys.argv[4]))
