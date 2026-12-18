"""Offline stages only; consumes finished search outputs. Each grading run is append-only."""
import subprocess, time, sys, itertools
from .protocol import *
from .grade import freeze
def states(name):
    panes=(BASE/'jobs'/name/'panes')
    return [read(p) for p in panes.glob('*.json') if not p.name.endswith('.spec.json')]
def wait(names,number):
    while True:
        rs=sum((states(n) for n in names),[])
        if any(r.get('returncode') not in (None,0) for r in rs) or (BASE/'STOP').exists():
            raise RuntimeError('check failed lanes '+str([(r['id'],r.get('returncode')) for r in rs if r.get('returncode')]))
        if len(rs)==number and all(r.get('returncode')==0 for r in rs):return
        time.sleep(12)
def batch(name,arms,stages,limit):
    source=read(BASE/'mux.json')[0]
    jobs=[]
    for t in CAP:
        for s in SEEDS:
            for a in arms:
                if a=='classic' and s!=SEEDS[0]:continue
                cmd=[sys.executable,'-B','-m','paired.grade',t,a,str(s),*stages]
                jobs.append(dict(source,id=f'{t}-{a}-{s}',command=cmd))
    path=BASE/(name+'.json')
    if not (BASE/'jobs'/name).exists():
        write(path,jobs)
        subprocess.run([sys.executable,'-B','tools/multi_task_mux.py','--base-dir',str(BASE/'jobs'),'start','--session',name,'--manifest',str(path),'--max-concurrent',str(limit)],check=True,stdout=subprocess.DEVNULL)
    print(name,len(jobs),flush=True)
    wait([name],len(jobs))
if __name__=='__main__':
    wait(['first','rest'],12)
    batch('reference',['classic'],['select'],2)
    batch('selection',ARMS,['select'],6)
    freeze()
    batch('evaluation',['classic',*ARMS],['test','public'],4)
    print('completed')