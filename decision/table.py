from .data import OUT,ROOT
import csv
rows=list(csv.DictReader(open(OUT/'confirm-pairs.csv')))
def interval(r,k):
    return '%.3f [%.3f, %.3f]'%tuple(float(r[k+'_'+s]) for s in ['pct','lo','hi'])
def table():
    for task,title in [('cvrp','车辆路径'),('tsp','旅行商')]:
        yield '### '+title+'\n'
        yield '|参照|例数|新方法与参照总长|胜平负|等权改善及区间（%）|总量改善及区间（%）|校正后概率|'
        yield '|---|---:|---|---|---|---|---:|'
        for r in rows:
            if r['task']!=task or r['size']!='all':continue
            k=r['baseline']
            name='经典' if k=='classic' else ('原双层' if k.startswith('guided') else '直接生成')+'一二三'[int(k[-1])-1]
            if not int(r['n']):
                yield f'|{name}|0|未形成成品|—|—|—|—|'
                continue
            yield '|%s|%s|%s / %s|%s / %s / %s|%s|%s|%.4g|'%(name,r['n'],r['new_sum'],r['base_sum'],r['w'],r['t'],r['l'],interval(r,'equal'),interval(r,'total'),float(r['p_holm']))
        yield ''
if __name__=='__main__':
    import sys
    p=ROOT/'decision/03.md'
    s=p.read_text(encoding='utf8')
    assert s.count('{TABLE}')==1
    p.write_text(s.replace('{TABLE}','\n'.join(table())),encoding='utf8')