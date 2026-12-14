"""Matched final execution on Linux. No run directory, secrets or generated code visible outside sandbox."""
import json, subprocess, math
from .protocol import ROOT,BASE
from .box import LIB
from pathlib import Path
def stage():
    # Include only static Python modules, never experimental inputs/logs or generated sources.
    for mod in ['reports/evidence/cvrp_p0_p1_p2_20261107','agent_skill_loop','finalbench','paired','experiments/island605_archive/rules/all','experiments/cvrp_midterm/selection_s2/rules_s2','experiments/cvrp_midterm/runs/s2_autonomous_math_r8/rounds/round_0004/eoh_run/skills/candidate_1']:
        for src in (ROOT/mod).rglob('*.py'):
            if mod=='paired' and src.name!='guided.py':continue
            if mod=='finalbench' and src.name not in ('pilot.py','fetch.py','data.py'):continue
            dest=BASE/'lib'/src.relative_to(ROOT)
            dest.parent.mkdir(exist_ok=True,parents=True)
            dest.write_bytes(src.read_bytes())
def linuxpath(p):
    return '/mnt/'+p.drive[0].lower()+p.as_posix()[2:]
DRIVER="""import sys,types,json
for n in ['agent_skill_loop','agent_skill_loop.bilevel_v3','agent_skill_loop.interface_design','agent_skill_loop.cvrp_workbench']:
 m=sys.modules[n]=types.ModuleType(n)
 m.__path__=['/libsrc/'+n.replace('.','/')]
from paired.guided import evaluate,adapters
task,entry,cases,seed=json.loads(input())
cfg=adapters.SolverConfig.from_dict(entry['solver_config']) if 'solver_config' in entry else None
print(json.dumps(evaluate(task,cfg,entry.get('program'),cases,seed),default=lambda v:v.tolist()))
"""
def evaluate(task,entry,cases,seed=141):
    if 'source' in entry:
        from .box import evaluate as direct
        return direct(task,entry['source'],cases,seed)
    timeout=180+math.ceil(sum(c[-1]+1 for c in cases))
    cmd=['wsl.exe','-d','Ubuntu','--exec','/usr/bin/env','-i','/usr/bin/timeout','-k','2',str(timeout),
         '/usr/bin/bwrap','--unshare-all','--unshare-user','--unshare-net','--disable-userns','--new-session','--die-with-parent','--clearenv','--cap-drop','ALL',
         '--ro-bind','/usr','/usr','--ro-bind',LIB,'/deps','--ro-bind',linuxpath(BASE/'lib'),'/libsrc',
         '--symlink','usr/lib','/lib','--symlink','usr/lib64','/lib64','--symlink','usr/bin','/bin','--dev','/dev','--proc','/proc',
         '--size','33554432','--tmpfs','/tmp','--chdir','/tmp']
    env=dict(HOME='/tmp',PATH='/usr/bin',PYTHONPATH='/deps:/libsrc',PYTHONHASHSEED='0',NUMBA_CACHE_DIR='/tmp/cache',
        OPENBLAS_NUM_THREADS='1',OMP_NUM_THREADS='1',MKL_NUM_THREADS='1',NUMBA_NUM_THREADS='1')
    for k,v in env.items():cmd.extend(['--setenv',k,v])
    cmd+=['--','/usr/bin/prlimit','--core=0','--as=3221225472','--nproc=256','--nofile=64','--fsize=1048576','--cpu='+str(timeout),
          '--','/usr/bin/python3','-B','-s','-c','import json;exec(json.loads(input()))']
    out=subprocess.run(cmd,input=(json.dumps(DRIVER)+'\n'+json.dumps([task,entry,cases,seed])+'\n').encode(),capture_output=True,timeout=timeout+15)
    if out.returncode:raise RuntimeError(out.stderr.decode(errors='replace')[-500:])
    return json.loads(out.stdout)
if __name__=='__main__':
    from .protocol import panel
    stage()
    for t in ['cvrp','tsp']:
        r=evaluate(t,{},panel(t,'dev')[:1])[0]
        print(t,r.get('elapsed'),r.get('error'),flush=True)