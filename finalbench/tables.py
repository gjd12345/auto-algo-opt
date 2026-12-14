from .stats import P,csv
def read(f):
    return list(csv.DictReader((P/f).open()))
def fmt(x):
    return f'{float(x):.3f}' if x else '—'
def table(header,rows):
    return '|'+header+'|\n|'+'---|'*(1+header.count('|'))+'\n'+'\n'.join('|'+'|'.join(map(str,row))+'|' for row in rows)
def render():
    names={'classic':'经典','guided':'本文','direct3':'直接生成'}
    rows=read('cases.csv')
    sums=read('summary.csv')
    pairs=read('pairs.csv')
    yield table('问题|方法|可行／按时／总数|平均参考差距 %|平均秒|最高采样内存 MiB',[
        [r['family'],names[r['method']],'/'.join(r[k] for k in ['valid','ontime','attempts']),fmt(r['meanGap']),fmt(r['avgTime']),r['maxMiB']] for r in sums])
    yield table('问题|方法相对参照|对数|方法总长|参照总长|等权改善 % [95%区间]|总量改善 % [95%区间]|胜／平／负',[
        [r['family'],names[r['A']]+'比'+names[r['B']],r['N'],r['sumA'],r['sumB'],*[fmt(r[v])+' ['+fmt(r[l])+', '+fmt(r[h])+']' for v,l,h in [('mean','lo','hi'),('total','totalLo','totalHi')]],'/'.join(r[k] for k in 'WTL')] for r in pairs])
    blocks=[rows[i:i+3] for i in range(0,len(rows),3)]
    def cost(v):
        return (v['cost'] or '—')+('/'+v['fleet'] if v['family']=='CVRP' else '')+('' if v['eligible']=='True' else '*')
    yield table('实例|规模|秒|参考|经典|本文|直接生成|本文比经典 %|本文比直接生成 %',[
        [a['name'],a['n'],a['seconds'],a['ref']+('/'+a['refFleet'] if a['family']=='CVRP' else ''),cost(a),cost(b),cost(c),fmt(b['vsClassic']),fmt(b['vsDirect'])] for a,b,c in blocks])
    yield table('实例|秒|采样内存 MiB|参考差距 %|经典与本文轮数|本文引导轮次选择数',[
        [a['name'],*[' / '.join(fmt(r[k]) for r in (a,b,c)) for k in ['time','MiB','gap']],a['rounds']+' / '+b['rounds'],b['guidedRuin'] or '全程'] for a,b,c in blocks])
if __name__=='__main__':
    print('\n\n'.join(render()))