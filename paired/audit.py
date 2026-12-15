"""Reconstruct failure modes without changing any recorded candidate or rerunning a search."""
from .rounds import *
import ast,re
from agent_skill_loop.bilevel_v3.outer_orchestrator import _json_reply,_slots,validate_solver_config
def inspect_replies():
    rows=[];switch=[];probes=[]
    for p in sorted(BASE.glob('*/budget.sqlite3')):
        d=p.parent
        task,arm,_=d.name.split('-')
        replies=set()
        if arm=='guided':
            ck=read(d/'checkpoint_state.json')
            for x in ck['events']:
                if x['event'] in ('config_switch_rejected','config_switched'):
                    switch.append(dict(lane=d.name,attempt=x['attempt'],event=x['event'],config=x.get('config_id'),
                        incumbent=x.get('incumbent_metrics',{}).get('score'),trial=x.get('quick_check_metrics',{}).get('score'),
                        reason=x.get('reason','')))
            cold=[x for x in ck['events'] if x.get('purpose','').startswith('outer_cold')]
            for c in cold:
                f=d/f"{c['attempt']:03d}-response.txt"
                try:
                    msg=read(f)['choices'][0]['message']['content']
                    obj=_json_reply(msg)
                    raw=obj.get('solver_configs',obj.get('proposals',[]))
                    if not isinstance(raw,list):raw=[]
                except Exception:raw=[]
                valid=set()
                for cfg in raw:
                    try:valid.add(validate_solver_config(task,_slots(cfg,task)).config_id)
                    except Exception:pass
                probes.append(dict(lane=d.name,attempt=c['attempt'],proposed=len(raw),legal_unique=len(valid),
                    decision=c['result'],retained=sum(z['config_id'] in valid for z in ck['proposals']) if c['result']=='proposals_ready' else 0,
                    screened=len(ck['proposals']) if c['result']=='proposals_ready' else 0))
        for r in lane(d):
            response=BASE/r['response'] if r['response'] else None
            try:
                content=read(response)['choices'][0]['message']['content']
            except Exception:content=''
            duplicates=bool(content and content in replies)
            if content:replies.add(content)
            why=r['status'];alt=False
            if arm=='direct' and content:
                # Counterfactual extraction only. Never execute recovered fragments.
                for part in re.split(r'```(?:python|py)?[ \t]*\r?\n',content,flags=re.I):
                    try:
                        tree=ast.parse(part.split('```')[0].strip())
                        if any(isinstance(n,ast.FunctionDef) and n.name=='solve' for n in tree.body):alt=True
                    except (SyntaxError,ValueError,RecursionError):pass
                if why in ('partial','execution_failure'):
                    errors=collections.Counter()
                    for key in filter(None,r['evaluation'].split('|')):
                        for z in read(BASE/key)['records']:
                            error=z.get('error')
                            if error:
                                errors[('late' if error=='late' else 'certificate' if error=='invalid certificate' else
                                        'process' if error.startswith('sandbox') else error.split()[0])]+=1
                    why+=str(dict(errors))
            rows.append(dict(lane=d.name,attempt=r['attempt'],reason=why,finish=r['stop'],same_raw=duplicates,
                alternate_parse_has_solve=alt if arm=='direct' else '',status=r['status']))
    table('response-audit.csv',rows)
    if switch:table('switches.csv',switch)
    if probes:table('proposals.csv',probes)
    for name in sorted(set(r['lane'] for r in rows)):
        rr=[r for r in rows if r['lane']==name]
        print(name,'repeat',sum(r['same_raw'] for r in rr),'parse with solve',sum(bool(r['alternate_parse_has_solve']) and r['status'] in ('truncated_parse','parse_failure') for r in rr),
            dict(collections.Counter(r['status'] for r in rr)))
if __name__=='__main__':inspect_replies()