from .data import *
import sys,os,subprocess
session,stage=sys.argv[1:]
jobs=[]
for task in ('cvrp','tsp'):
    if stage=='confirm':
        specs=[['decision.linux',task,k] for k,v in read(OUT/'lock.json')['plans'][task].items() if v is not None and (k!='new' or v)]
    else:specs=[['decision.design',task,stage]]
    for spec in specs:
        jobs.append(dict(id=task+'-'+spec[-1],cwd=str(ROOT),command=[sys.executable,'-B','-m',*spec],
            env={k:os.environ[k] for k in ('PYTHONPATH','OPENBLAS_NUM_THREADS','MKL_NUM_THREADS','NUMBA_NUM_THREADS','OMP_NUM_THREADS','PYTHONIOENCODING')}))
f=OUT/(session+'.json')
assert not f.exists()
write(f,jobs)
subprocess.run([sys.executable,'-B','tools/multi_task_mux.py','--base-dir',str(OUT/'jobs'),'start','--session',session,'--manifest',str(f),'--max-concurrent','4'],check=True)