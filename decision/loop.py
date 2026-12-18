"""Opt-in search class plus an offline, prefix-only intervention audit.

Run from repo root with python -B -m decision.loop after decision.behavior.
All archived scores are read-only. No provider is constructed in the replay.
"""
from collections import Counter
from copy import copy
import csv
import json
from pathlib import Path
import time

from agent_skill_loop.bilevel_v3 import outer_orchestrator as base
from agent_skill_loop.bilevel_v3.budget_ledger import STAGE2

ROOT = Path(__file__).resolve().parents[1]
OLD = ROOT.parent / 'paired-evidence-960'
OUT = ROOT.parent / 'decision-evidence'


class DecisionSearch(base._Search):
    """Keep all evaluated entries, but use only the best parent of each action class.

    Explicit opt-in. The caller must give this policy a separate ledger and identity.
    The inherited safety filter, ledger, archive, rank, switches and cooldown still apply.
    """
    def __init__(self, task, suite, run_dir, ledger, kb, identity, eval_workers, reply, model,
                 *, eval_worker, policy=None, signature_fn=None, **kwargs):
        if task not in ('cvrp', 'tsp'):
            raise ValueError('Only routing tasks supported')
        if policy is None:
            policy = identity.get('policy')
        if policy not in ('decision_clock_1', 'decision_clock_2') or identity.get('policy', policy) != policy:
            raise ValueError('New policy needs its own run identity and directory')
        super().__init__(task, suite, run_dir, ledger, kb, dict(identity, policy=policy),
                         eval_workers, reply, model, eval_worker=eval_worker, **kwargs)
        if signature_fn is None:
            from .behavior import signature
            signature_fn = signature
        self.signature_fn = signature_fn
        self._digests = {}

    def _intervention(self, diagnostics):
        # An outer request would consume the last attempt, leaving no adaptation step.
        if self.ledger.snapshot()['total_remaining'] <= 1:
            return False
        return super()._intervention(diagnostics)

    def behavior(self, entry):
        cfg = entry['solver_config']
        key = (cfg['config_id'], entry['program'])
        if key not in self._digests:
            sig = self.signature_fn(self.task, entry['program'], cfg)
            if not isinstance(sig, str) or not sig:
                raise ValueError('Missing action signature')
            self._digests[key] = sig
        return self._digests[key]

    def parent_rows(self):
        cid = self.state['active_config']['config_id']
        candidates = (e for e in self.state['archive'] if e['solver_config']['config_id'] == cid)
        ranked = sorted(candidates, key=lambda e: base._rank(e['dev_metrics']))
        elite = {}
        for entry in ranked:
            elite.setdefault(self.behavior(entry), entry)
            if len(elite) == 4:
                break
        return list(elite.values())

    def _inner_prompt(self, diagnostics):
        # Do not transiently prune the archive: a prompt exception must leave it intact.
        view = copy(self)
        view.state = dict(self.state, archive=self.parent_rows())
        hint = ('Prefer a decision change on a feasible action. Explain it through the score '
                'itself. Avoid changing only a state-wide offset or common positive factor. '
                'For insertion compare after external load penalties. A finite-panel match '
                'does not prove global equivalence. Use a different trade-off if repeated.\n')
        return hint + base._Search._inner_prompt(view, diagnostics)

    def _diagnostics(self):
        d = super()._diagnostics()
        hist = self.state['history']
        rows = self.state['archive']
        # min is stable: the earliest strict winner survives ties. A successful switch
        # starts a new plateau, even though the switch was an outer request.
        best = self._best()
        origin = best['generation_meta'].get('attempt', 0)
        charged = sum(r['attempt'] > origin for r in hist)
        recent = hist[-base._WINDOWS[self.task]:]
        active = self.state['active_config']['config_id']
        eligible = [e for e in rows if e['solver_config']['config_id'] == active]
        seen = set()
        novel = set()
        for entry in eligible:
            sig = self.behavior(entry)
            if sig not in seen and entry['generation_meta']['source'].startswith('inner'):
                novel.add(entry['generation_meta']['attempt'])
            seen.add(sig)
        d.update(
            evaluated_stagnation=d['stagnation_window_length'],
            stagnation_window_length=charged,
            physical_inner_requests=len(hist),
            recent_source_repeats=sum(r['status'] == 'duplicate_source' for r in recent),
            recent_new_active_behaviors=sum(r['attempt'] in novel for r in recent),
            active_program_count=len(eligible),
            active_observed_action_classes=len(seen),
        )
        return d


def run_decision_search(task, *, run_dir, seed, total_cap, outer_cap, reply, model,
                        policy='decision_clock_2', signature_fn=None):
    """Start a fresh serial development search with an explicitly supplied provider."""
    if task not in ('tsp', 'cvrp') or policy not in ('decision_clock_1', 'decision_clock_2'):
        raise ValueError('Unsupported decision search task or policy')
    if type(seed) is not int or seed < 0 or not callable(reply) or not model:
        raise ValueError('Expected a nonnegative seed, reply callable and model name')
    folder = base.guard_run_output_paths(Path(run_dir))
    if any(folder.is_relative_to(path.resolve()) for path in (OLD, OUT)):
        raise ValueError('Historical evidence is read-only')
    suite = base.load_dev_suite(task)
    identity = dict(task=task, seed=seed, policy=policy, model=model, mock=False,
                    run_id=folder.name, dev_suite_sha256=base.archive_sha256(suite),
                    release_id=base.DEFAULT_KB_RELEASE_ID, manifest_sha256=base.DEFAULT_KB_MANIFEST_SHA256)
    folder.mkdir(parents=True, exist_ok=False)
    with base.exclusive_file_lock(folder / 'bilevel.lock'):
        ledger = base.BilevelBudgetLedger(folder / 'budget.sqlite3', run_id=folder.name,
                                          stage=STAGE2, task=task, total_cap=total_cap, outer_cap=outer_cap)
        kb = base.KbAdapter(folder)
        with base.DevEvaluationWorker(task, suite, base.DEFAULT_EVAL_TIMEOUT_S, base.evaluate_dev) as worker:
            search = DecisionSearch(task, suite, folder, ledger, kb, identity, 1, reply, model,
                                    eval_worker=worker, signature_fn=signature_fn)
            return search.run(resume=False)


class _ReadOnlyReplay(DecisionSearch):
    """Reuse the real intervention gate but intercept it before making any request."""
    def __init__(self, task, data, lookup):
        self.task = task
        self.signature_fn = lambda task, source, cfg: lookup[source]
        self._digests = {}
        self.catalog = []
        self.kb = self.ledger = self
        self.counter = data['budget']
        self.state = dict(sh=data['sh'], active_config=data['sh']['winner'],
                          history=[], archive=[], inner_evaluations=0,
                          activated_card_ids=[], last_intervention_attempt=0)

    def snapshot(self):
        remaining = self.counter['total_cap'] - self.pos
        return dict(total_remaining=remaining,
                    outer_remaining=min(self.counter['outer_cap'] - self.cold, remaining))

    def search_boundary_cards(self, *args):
        return []

    def _request(self, purpose, prompt):
        assert purpose == 'outer_stagnation_intervention'
        self.reached = True
        return None

    def trigger(self, pos, cold, new_clock):
        self.pos, self.cold = pos, cold
        self.reached = False
        diag = self._diagnostics() if new_clock else base._Search._diagnostics(self)
        if new_clock:
            self._intervention(diag)
        else:
            base._Search._intervention(self, diag)
        return self.reached


def load(p):
    return json.loads(p.read_bytes())


def replay(folder, lookup):
    d = load(folder / 'checkpoint_state.json')
    task = d['identity']['task']
    assert d['search_complete'] and not any(e['event'] == 'config_switched' for e in d['events'])
    interventions = [e['attempt'] for e in d['events'] if e.get('purpose') == 'outer_stagnation_intervention']
    actual = interventions[0] if interventions else None
    history = d['history']
    cold = history[0]['attempt'] - 1
    replay = _ReadOnlyReplay(task, d, lookup)
    st = replay.state
    entries = d['archive']
    st['archive'] = [e for e in entries if e['generation_meta']['source'] == 'successive_halving']
    active = st['active_config']['config_id']
    by_id = {e['generation_meta']['attempt']: e for e in entries if e['generation_meta']['source'].startswith('inner')}
    seen = {e['program'] for e in st['archive'] if e['solver_config']['config_id'] == active}
    classes = {lookup[s] for s in seen}
    initial = best = first_only = replay._best()['dev_metrics']['score']
    first = old_first = None
    counters = Counter()
    rows = []
    for r in history:
        a = r['attempt']
        if actual is None or a < actual:
            if first is None and replay.trigger(a-1, cold, True):
                first = a
            if old_first is None and replay.trigger(a-1, cold, False):
                old_first = a
        # Full, historical path only. Never substitute later model responses into a changed path.
        ranked = sorted((e for e in st['archive'] if e['solver_config']['config_id']==active),
                        key=lambda e: base._rank(e['dev_metrics']))[:4]
        parents = replay.parent_rows()
        raw_classes = len({lookup[e['program']] for e in ranked})
        assert len(parents) >= raw_classes
        counters['old_parent_classes'] += raw_classes
        counters['new_parent_classes'] += len(parents)
        counters['changed_parent_sets'] += ranked != parents
        valid = r['status'] in ('ok', 'duplicate_source')
        novel = distinct = improved = False
        sig = ''
        before = best
        if valid:
            content = load(folder / f'{a:03d}-response.txt')['choices'][0]['message']['content']
            program = base._normalize_program(task, content)
            novel = program not in seen
            assert novel == (r['status']=='ok')
            sig = lookup[program]
            distinct = sig not in classes
            seen.add(program)
            classes.add(sig)
            if novel:
                entry = by_id[a]
                assert entry['program']==program and entry['solver_config']['config_id']==active
                st['archive'].append(entry)
                improved = r['score'] < best
                best = min(best, r['score'])
                if distinct:
                    first_only = min(first_only, r['score'])
        st['history'].append(r)
        st['inner_evaluations'] += int('eval_step' in r)
        assert best == replay._best()['dev_metrics']['score']
        counters.update(legal=int(valid),new_source=int(novel),new_behavior=int(distinct),
                        refreshes=int(improved),refresh_in_old_class=int(improved and not distinct))
        rows.append(dict(lane=folder.name, attempt=a, status=r['status'], legal=int(valid),
                         new_source=int(novel), new_behavior=int(distinct), refreshed=int(improved),
                         decrease=before-best, running_best=best, first_only_best=first_only, signature=sig,
                         old_parent_classes=raw_classes, new_parent_classes=len(parents)))
        if a+1==actual:
            if first is None and replay.trigger(a,cold,True):
                first = a+1
            if old_first is None and replay.trigger(a,cold,False):
                old_first = a+1
    assert old_first == actual and first is not None
    assert len(history)==d['budget']['inner_used']
    return rows, dict(lane=folder.name,total=d['budget']['total_used'],inner=len(history),**counters,
                      initial=initial,best=best,first_only_best=first_only,old_first=old_first,charged_first=first,
                      duplicates_before_first=sum(x['status']=='duplicate_source' and x['attempt'] < first for x in rows))


def write_csv(path, rows):
    with path.open('w',encoding='utf-8-sig',newline='') as f:
        w=csv.DictWriter(f,fieldnames=list(rows[0]))
        w.writeheader()
        w.writerows(rows)


def main():
    start=time.process_time()
    pool=load(OUT/'behavior-pool.json')
    rounds=[]; lanes=[]
    for p in sorted(OLD.glob('*-guided-*/checkpoint_state.json')):
        task=p.parent.name.split('-')[0]
        lookup={e['program']:e['signature'] for e in pool[task]}
        results, summary=replay(p.parent,lookup)
        rounds.extend(results)
        lanes.append(summary)
    assert len(lanes)==6 and len(rounds)==464
    write_csv(OUT/'loop-rounds.csv',rounds)
    write_csv(OUT/'loop-lanes.csv',lanes)
    print(json.dumps(dict(cpu_seconds=time.process_time()-start,model_requests=0,lanes=lanes)))


if __name__=='__main__':
    main()
