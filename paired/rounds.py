"""Join each physical attempt to exact requests, replies, metrics, traces and best-so-far."""
import csv,sqlite3,collections
from .protocol import *
def table(name,rows):
    with (BASE/name).open('w',encoding='utf-8-sig',newline='') as f:
        w=csv.DictWriter(f,fieldnames=list(rows[0]))
        w.writeheader();w.writerows(rows)
def lane(p):
    arm=p.name.split('-')[1]
    g=arm=='guided'
    file=p/('checkpoint_state.json' if g else 'direct.json')
    d=read(file) if file.exists() else {}
    hist={r['attempt']:r for r in d.get('history',[])}
    events={r['attempt']:r for r in d.get('events',[]) if r['event']=='request_applied'}
    halving=max([0]+[k for k,v in events.items() if v['purpose'].startswith('outer_cold')])
    elite=collections.defaultdict(list)
    for e in d.get('archive' if g else 'entries',[]):
        i=e['generation_meta'].get('attempt',halving) if g else e['attempt']
        elite[i].append(e)
    with sqlite3.connect(p/'budget.sqlite3') as db:
        data=db.execute('select slot_index,purpose,state,details,sent_at,finished_at from attempts order by slot_index').fetchall()
    best=best_round=best_generated=None
    for i,purpose,state,details,started,finished in data:
        info=json.loads(details or '{}')
        rec=hist.get(i,{})
        raw=p/f'{i:03d}-response.txt'
        try:finish=read(raw)['choices'][0]['finish_reason']
        except Exception:finish=''
        status=rec.get('status',events.get(i,{}).get('result',state))
        paths=sorted(p.glob(f'{i:03d}-eval-*.json'))
        ev=[read(f) for f in paths]
        old=best
        for e in elite[i]:
            m=e['dev_metrics']
            if m['completed']!=4:continue
            v=m['score']
            if best is None or v<best:best=v;best_round=i
            if (not g or e['generation_meta']['source'].startswith('inner')) and (best_generated is None or v<best_generated):best_generated=v
        def short(path):return path.relative_to(BASE).as_posix() if path.exists() else ''
        problems=[r.get('error','') for trial in ev for r in trial['records'] if r.get('error')]
        reason=rec.get('reason') or rec.get('repair_context',{}).get('error_message') or next(iter(problems),'')
        if status=='failed' and finish=='length' and not ev:status='truncated_parse'
        if status=='failed' and not ev:status='parse_failure'
        if status=='failed' and ev:status='execution_failure'
        if status=='ok' and rec.get('completed',4)<4:status='partial'
        configs=[r['entry'].get('solver_config',{}).get('config_id','') for r in ev]
        yield dict(lane=p.name,attempt=i,purpose=purpose,state=state,status=status,model=info.get('served_model'),
                   stop=finish,started=started,ended=finished,in_tokens=info.get('input_tokens'),out_tokens=info.get('output_tokens'),
                   api_s=info.get('elapsed_seconds'),evaluation_wall=sum(x['wall'] for x in ev),
                   evaluated=len(ev),configs='|'.join(configs),costs=json.dumps([values(x['records']) for x in ev]),
                   times=json.dumps([[r.get('elapsed') for r in x['records']] for x in ev]),
                   score=rec.get('score'),full_best=best,full_best_at=best_round,inner_generated_best=best_generated,
                   improved=best!=old,failure=(' '+str(reason)[:450] if reason else ''),
                   request=short(p/f'{i:03d}-request.json'),response=short(raw),evaluation='|'.join(map(short,paths)))
def report():
    records=[];summary=[]
    for folder in sorted(BASE.glob('*/budget.sqlite3')):
        rows=list(lane(folder.parent))
        if not rows:continue
        records+=rows
        n=rows[-1]
        def total(key):return sum(r[key] or 0 for r in rows)
        summary.append(dict(lane=n['lane'],charged=len(rows),responses=sum(r['state']=='response' for r in rows),
            outer=sum(r['purpose'].startswith('outer') for r in rows),candidates=total('evaluated'),
            full=sum(r['status']=='ok' and r['score'] is not None for r in rows),
            truncated=sum(r['stop']=='length' for r in rows),duplicates=sum(r['status']=='duplicate_source' for r in rows),
            first=next((r['attempt'] for r in rows if r['full_best'] is not None),None),
            improvements=total('improved'),best=n['full_best'],at=n['full_best_at'],generated=n['inner_generated_best'],
            input=total('in_tokens'),output=total('out_tokens'),API=round(total('api_s'),2),evaluation=round(total('evaluation_wall'),2)))
    table('rounds.csv',records);table('lanes.csv',summary)
    print(len(records),'charged',sum(s['responses'] for s in summary),'responses')
    for s in summary:print(*[s[k] for k in ('lane','charged','full','truncated','duplicates','first','at','best')])
if __name__=='__main__':report()