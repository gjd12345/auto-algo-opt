"""Paired DeepSeek experiment. Each process owns a persistent non-refundable ledger."""
import os, sys, time, json, hashlib, re, ast, requests
from .protocol import *
from agent_skill_loop.bilevel_v3 import outer_orchestrator as v
from agent_skill_loop.bilevel_v3.budget_ledger import STAGE2,BilevelBudgetLedger
from agent_skill_loop.file_lock import exclusive_file_lock
from tools.run_quality_evolution import MODEL,ENDPOINT

def clean_source(raw):
    chunks=re.findall(r'```(?:python|py)?\s*\n(.*?)```',raw,re.S|re.I)
    return (max(chunks,key=len) if chunks else raw).strip()

class Trial:
    def __init__(self,task,arm,seed):
        if task not in CAP or arm not in ARMS or seed not in SEEDS:raise ValueError()
        self.task,self.arm,self.seed=task,arm,seed
        self.folder=BASE/f'{task}-{arm}-{seed}'
        self.folder.mkdir(exist_ok=True)
        self.cases=panel(task,'dev')
        self.base=read(BASE/(task+'-base.json'))
        lock=read(ROOT/'paired/lock.json')
        if self.base!=lock[task]['base'] or v.archive_sha256(self.cases)!=lock[task]['dev'] or Path.cwd()!=ROOT:raise RuntimeError('protocol drift')
        self.round=0
        self.fail=0
        self.recent=[]
        self.context=('Design a heuristic to minimize total rounded Euclidean distance. '+
         ('CVRP free fleet, single depot, capacity constraint, every customer exactly once.' if task=='cvrp' else 'Symmetric TSP Hamiltonian cycle visiting every city once.')+
         ' Target 500-6000 nodes, single thread, warmed execution. Development (n,seconds) '+str([(len(c[0])-int(task=='cvrp'),c[3]) for c in self.cases])+
         '. Minimize mean ratio to fixed classical lengths '+str(self.base)+'. Invalid/late costs 10 per case. ')
    def reply(self,prompt,seed,usage,**kw):
        if (BASE/'STOP').exists():raise SystemExit('halted')
        i=self.ledger.snapshot()['total_used']
        self.round=i
        assert ENDPOINT=='https://llmapi.paratera.com/v1/chat/completions' and MODEL=='DeepSeek-V4.1-Flash'
        payload=dict(model=MODEL,temperature=.7,max_tokens=4096,seed=seed%2147483647,thinking={'type':'disabled'},
            messages=[dict(role='user',content=self.context+'\n'+prompt)])
        path=self.folder/f'{i:03d}-request.json'
        with path.open('x',encoding='utf8') as f:json.dump(payload,f,ensure_ascii=False)
        e=dict(line.split('=',1) for line in (ROOT.parent/'auto-algo-opt/.env').read_text(encoding='utf-8-sig').splitlines() if '=' in line)
        key=e['PARATERA_API_KEY'].strip().strip('"').strip("'")
        try:
            r=requests.post(ENDPOINT,headers={'Authorization':'Bearer '+key},json=payload,timeout=(10,150),allow_redirects=False)
            usage['status']=r.status_code
            text=r.content.decode('utf8',errors='replace').replace(key,'[redacted]')
            (self.folder/f'{i:03d}-response.txt').write_bytes(text.encode('utf8'))
            if r.status_code in (401,402,403,404):
                (BASE/'STOP').touch()
            if r.status_code!=200:raise ValueError('provider '+str(r.status_code))
            body=json.loads(text)
            stats=body.get('usage') or {}
            usage.update(input_tokens=stats.get('prompt_tokens'),output_tokens=stats.get('completion_tokens'),served_model=body.get('model'))
            if body.get('model') and 'deepseek-v4.1-flash' not in body['model'].lower():
                (BASE/'STOP').touch()
                raise ValueError('model mismatch')
            result=body['choices'][0]['message']['content']
            if not result:raise ValueError('empty')
            self.fail=0
            return result
        except Exception as exc:
            self.fail+=1
            write(self.folder/f'{i:03d}-error.json',dict(kind=type(exc).__name__,status=usage.get('status')))
            if self.fail>=3 and usage.get('status')!=429:(BASE/'STOP').touch()
            if usage.get('status')==429:time.sleep(15)
            raise ValueError('transport') from None
    def evaluate(self,config,program,**opts):
        return self.assess(dict(solver_config=config.to_dict(),program=program),opts['iterations'] in (40,50))
    def assess(self,entry,probe=False):
        files=list(self.folder.glob('*-eval-*.json'))
        if len(files)>=CAP[self.task]+16:raise ValueError('evaluation cap')
        i=self.ledger.snapshot()['total_used']
        p=self.folder/f'{i:03d}-eval-{len(files):03d}.json'
        rs=measure(self.task,entry,self.cases[:2] if probe else self.cases,p)
        metrics=dict(score=score(rs,self.base),completed=sum(bool(x) for x in values(rs)),
                     mean_seconds=float(np.mean([r.get('elapsed',0.) for r in rs])))
        metrics.update({f'cost_{j}':x or -1 for j,x in enumerate(values(rs))})
        self.recent=[values(rs),[str(r.get('error',''))[:320] for r in rs]]
        if not any(values(rs)):raise ValueError('all invalid: '+self.recent[1][0][:160])
        return metrics
    def direct(self):
        p=self.folder/'direct.json'
        state=read(p) if p.exists() else dict(entries=[],history=[],repair='')
        self.ledger.reconcile_inflight()
        while self.ledger.snapshot()['total_remaining'] and not (BASE/'STOP').exists():
            elite=sorted(state['entries'],key=lambda e:e['dev_metrics']['score'])[:2]
            prompt="""Return ONLY a full executable Python heuristic solver, complete replacement source, <=4096 tokens. Design all construction, search and improvement yourself. Function solve(d,w,q,seed,deadline). d is dense float64 numpy matrix of rounded Euclidean distances, seed int. deadline absolute time.perf_counter() cutoff already includes matrix prep and margin. Return best feasible before deadline. Python3.12 np (numpy), njit (numba), math, time, random provided. No disk/network/print, no packages beyond those and standard library. 3 GiB, single threaded. Can use @njit for hot kernels (no clock calls inside compiled code, no cache); first solve on 40 nodes for compilation excluded. Use seed. """+(
            'w int64 numpy demands incl 0 depot, q int capacity. Return list of routes each [0, ..., 0], indices 1..len(d)-1 covered once, no empty route.' if self.task=='cvrp' else 'w=None q=0. Return flat list of indices 0..len(d)-1 once each WITHOUT repeating starting city.')+"""
Improve on the best programs using measured feedback. Use new approaches if stagnant. Full code even for a small modification. On failure fix the supplied last attempt. Recent history, elites and failed source:\n"""+json.dumps([state['history'][-5:],elite,state['repair']])
            slot=self.ledger.reserve(purpose='inner_direct',problem=self.task,model=MODEL)
            if slot is None:break
            if (BASE/'STOP').exists():break
            self.ledger.mark_sent(slot)
            start=time.perf_counter();usage={}
            row=dict(attempt=slot.index,status='provider_error')
            try:raw=self.reply(prompt,self.seed*1009+slot.index,usage)
            except ValueError:self.ledger.finish(slot,'failed',elapsed_seconds=time.perf_counter()-start,**usage)
            else:
                self.ledger.finish(slot,'response',response_text=raw,elapsed_seconds=time.perf_counter()-start,**usage)
                source=clean_source(raw)
                state['repair']=''
                self.recent=[]
                try:
                    ast.parse(source)
                    if any(e['source']==source for e in state['entries']):row['status']='duplicate_source'
                    else:
                        metrics=self.assess(dict(source=source))
                        row.update(status='ok',**metrics)
                        state['entries'].append(dict(source=source,attempt=slot.index,dev_metrics=metrics))
                except Exception as exc:
                    row.update(status='failed',reason=str(exc)[:320])
                    state['repair']=source
                row['feedback']=self.recent
            state['history'].append(row)
            write(p,state)
            print(slot.index,row['status'],row.get('score'),flush=True)
    def run(self):
        with exclusive_file_lock(self.folder/'run.lock'):
            self.ledger=BilevelBudgetLedger(self.folder/'budget.sqlite3',run_id=self.folder.name,stage=STAGE2,
                task=self.task,total_cap=CAP[self.task],outer_cap=3 if self.arm=='guided' else 0)
            if self.arm=='direct':return self.direct()
            suite=as_suite(self.task,self.cases)
            identity=dict(task=self.task,seed=self.seed,mock=False,run_id=self.folder.name,dev_suite_sha256=v.archive_sha256(suite))
            search=v._Search(self.task,suite,self.folder,self.ledger,v.KbAdapter(self.folder),identity,1,self.reply,MODEL,eval_worker=self)
            search.run(search.checkpoint.exists())
if __name__=='__main__':
    if not __debug__:raise SystemExit('assertions required')
    Trial(sys.argv[1],sys.argv[2],int(sys.argv[3])).run()