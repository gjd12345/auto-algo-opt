"""Single bounded development proposal. Credential read locally. No data sent."""
import json,time,sys,hashlib
from pathlib import Path
from agent_skill_loop.bilevel_v3.outer_orchestrator import _live_reply
from tools.run_quality_evolution import ENDPOINT,MODEL
from .develop import *

def main(root,env):
    settings={}
    for line in env.read_text(encoding='utf-8-sig').splitlines():
        name,_,val=line.partition('=')
        if name in ('PARATERA_ENDPOINT','PARATERA_API_KEY'):
            settings[name]=val.strip().strip('"').strip("'")
    assert settings.get('PARATERA_ENDPOINT')==ENDPOINT=='https://llmapi.paratera.com/v1/chat/completions'
    key=settings['PARATERA_API_KEY']
    assert len(key)>10
    rows=[json.loads(x) for x in (root/'trace.jsonl').read_bytes().splitlines()]
    fit=json.loads((root/'bank.json').read_bytes())['fit']
    ref=[sum(r[q]['loss'] for r in rows if r['i'] in fit) for q in ('base','radial','shell')]
    prompt=('Suggest one new CVRP heuristic. Ruin score = removal saving + a * shell excess. '
        'Reinsert score = 0.7 regret - length increment + b * radius increase. All terms normalized. '
        'Higher scores win. For (a,b)=(0,0),(0,0.6),(0.65,0) training total lengths were respectively '
        +str([round(x,1) for x in ref])+'. Minimize length. Return only a JSON array [a,b] of two real numbers in [-1,1] different from these pairs.')
    usage={}
    with (root/'request.json').open('x') as f:json.dump(dict(prompt=prompt,model=MODEL,seed=SEED,charged_to_cap=1),f)
    start=time.perf_counter()
    result=dict(usage=usage)
    try:
        reply=_live_reply(prompt,SEED,key,usage)
        vals=json.loads(reply.strip().removeprefix('```json').removesuffix('```'))
        assert type(vals)==list and len(vals)==2 and all(type(x) in (int,float) and abs(x)<=1 for x in vals)
        result.update(values=vals,sha=hashlib.sha256(reply.encode()).hexdigest())
    except Exception as e:
        result['error']=type(e).__name__
        if e.args and e.args[0] in ('provider_http_status','request_deadline','transport_error','network_error'):result['kind']=e.args[0]
    result['seconds']=time.perf_counter()-start
    with (root/'response.json').open('x') as f:json.dump(result,f)
    print(result,flush=True)
    if 'values' in result:
        a,b=vals
        cases=dev()
        with (root/'probe.jsonl').open('x') as f:
            for i in fit:dump(f,i=i,**solve(cases[i],0,program(b,a),24))
if __name__=='__main__':main(*map(Path,sys.argv[1:]))
