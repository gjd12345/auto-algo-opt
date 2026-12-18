"""Recheck sealed solutions and report comparisons conditional on common timely validity."""
import csv
import math
import numpy as np
from .data import OUT, read, cases, valid


def signed_rank(diff):
    """Two-sided conditional sign randomization, Wilcox zero handling, doubled midranks."""
    values = [int(d) for d in diff if d]
    magnitudes = [abs(v) for v in values]
    weights = [1 + sum((b < a) + (b <= a) for b in magnitudes) for a in magnitudes]
    observed = sum(w for w, v in zip(weights, values) if v > 0)
    counts = [1]
    for w in weights:
        counts.extend([0] * w)
        for j in range(len(counts)-1, w-1, -1):
            counts[j] += counts[j-w]
    tail = min(observed, sum(weights)-observed)
    return min(1., 2*sum(counts[:tail+1]) / (1 << len(weights)))


def contrast(task, name, size, new, base):
    keep = [(x,y) for x,y in zip(new,base,strict=True) if x['ok'] and y['ok']]
    result = dict(task=task, baseline=name, size=size, n=len(keep))
    if not keep:
        return result
    a,b = np.asarray([(x['cost'],y['cost']) for x,y in keep]).T
    if np.any(b <= 0):
        raise ValueError('Undefined relative improvement')
    group = np.asarray([x['size'] for x,y in keep])
    rng = np.random.default_rng(681203)
    parts = []
    for g in np.unique(group):
        ix = np.flatnonzero(group == g)
        parts.append(rng.choice(ix, (10000,len(ix)), replace=True))
    draws = np.concatenate(parts,axis=1)
    equal = 100*(b-a)/b
    elo,ehi = np.percentile(equal[draws].mean(axis=1), [2.5,97.5])
    tlo,thi = np.percentile(100*(b-a)[draws].sum(axis=1)/b[draws].sum(axis=1), [2.5,97.5])
    result.update(w=sum(a<b), t=sum(a==b), l=sum(a>b), new_sum=sum(a), base_sum=sum(b),
                  new_mean_s=np.mean([x['elapsed'] for x,y in keep]),
                  base_mean_s=np.mean([y['elapsed'] for x,y in keep]),
                  equal_pct=equal.mean(), equal_lo=elo, equal_hi=ehi,
                  total_pct=100*(b-a).sum()/b.sum(), total_lo=tlo, total_hi=thi,
                  nonzero=np.count_nonzero(b-a))
    if size == 'all':
        result['p'] = signed_rank(b-a)
    return result


def checked(task,name,entry,panel):
    rows = read(OUT/f'{task}-{name}.json') if entry is not None else [None]*len(panel)
    if entry is not None:
        audit = [dict(solution=r.get('solution'),elapsed=r['elapsed']) for r in rows]
        valid(panel,audit)
        for i,(r,v) in enumerate(zip(rows,audit,strict=True)):
            if not math.isfinite(r['elapsed']) or r['elapsed'] < 0:
                raise ValueError((task,name,i,'elapsed'))
            for key in ('feasible','ontime','ok','cost'):
                if r.get(key) != v.get(key):
                    raise ValueError((task,name,i,key))
    for i,((xy,w,q,b),r) in enumerate(zip(panel,rows,strict=True),1):
        row = dict(task=task,name=name,size=len(xy)-int(w is not None),case=i,
                   available=int(r is not None),budget=b)
        if r is None:
            row.update(ok=0,error='no product')
        else:
            # Separate elapsed within budget from valid within budget.
            row.update(elapsed=r['elapsed'], feasible=int(r['feasible']),
                       ontime=int(r['elapsed'] <= b), ok=int(r['ok']),
                       cost=r.get('cost'),error=r.get('error',''))
        yield row


def save(name,header,rows):
    with (OUT/f'confirm-{name}.csv').open('w',encoding='utf8',newline='') as f:
        writer = csv.DictWriter(f,fieldnames=header.split())
        writer.writeheader()
        writer.writerows(rows)


def main():
    raw,coverage,pairs = [],[],[]
    for task,plans in read(OUT/'lock.json')['plans'].items():
        panel = cases(task,'confirm')
        groups = {name:list(checked(task,name,entry,panel)) for name,entry in plans.items()}
        for rows in groups.values():
            raw.extend(rows)
        for size in ['all'] + sorted(set(r['size'] for r in groups['new'])):
            blocks = {k:[r for r in rows if size=='all' or r['size']==size] for k,rows in groups.items()}
            for name,rows in blocks.items():
                times = [r['elapsed'] for r in rows if r['available']]
                coverage.append(dict(task=task,name=name,size=size,available=rows[0]['available'],
                                    planned=len(rows),runs=len(times),elapsed_n=len(times),
                                    mean_s=np.mean(times) if times else None,total_s=sum(times) if times else None,
                                    **{k:sum(r.get(k,0) for r in rows) for k in ('ok','feasible','ontime')}))
                if name != 'new':
                    pairs.append(contrast(task,name,size,blocks['new'],rows))
    overall = [r for r in pairs if r['size']=='all']
    floor = 0.
    for i,r in enumerate(sorted((r for r in overall if 'p' in r),key=lambda r:r['p'])):
        floor = max(floor,min(1.,(len(overall)-i)*r['p']))
        r['p_holm'] = floor
    save('raw','task name size case available budget elapsed feasible ontime ok cost error',raw)
    save('coverage','task name size available planned runs feasible ontime ok elapsed_n mean_s total_s',coverage)
    save('pairs','task baseline size n w t l new_sum base_sum new_mean_s base_mean_s equal_pct equal_lo equal_hi total_pct total_lo total_hi nonzero p p_holm',pairs)


if __name__ == '__main__':
    main()
