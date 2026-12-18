"""Check exact Git blobs, including the protected baseline implementation and reports."""
import subprocess as sp,hashlib,sys
from pathlib import Path
def git(*args):return sp.check_output(['git',*args])
manifest=Path('finalbench/SHA256SUMS')
if '--stage' in sys.argv:
    files=git('ls-files','-z','finalbench','docs/heuristic-design-research','joint','scoring',
              'agent_skill_loop/bilevel_v3/task_adapters.py','agent_skill_loop/interface_design',
              'agent_skill_loop/cvrp_workbench','experiments/quality_v2/tsp_live/solvers_eval.json').decode().split('\0')
    lines=[hashlib.sha256(git('show',':'+p)).hexdigest()+'  '+p for p in files if p and p!=manifest.as_posix()]
    manifest.write_text('\n'.join(lines)+'\n',encoding='utf8')
else:
    lines=manifest.read_text(encoding='utf8').splitlines()
    for line in lines:
        digest,p=line.split('  ',1)
        if hashlib.sha256(git('show','HEAD:'+p)).hexdigest()!=digest:raise ValueError(p)
print(len(lines),'blobs')