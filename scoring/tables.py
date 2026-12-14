"""Typeset development & prospective summaries from the saved statistics."""
from .heritage import read,Y
p=Y/'evidence'
names=dict(classic='经典',math='全程生成',early='前十八轮',reverse='十八轮后生成',cycle='六轮交替',fast='全程加速',anchor='仅换破坏',insert='仅换重插',probe='前五轮',fast18='前十八轮加速',time='前25毫秒',fraction='前15%',recent='近期停滞',structure='路线结构',tv='动作差异',rate='收益率',budget='短探后延续',history='历史冠军')
def table(cols,rows):
    line=lambda a:'|'+'|'.join(map(str,a))+'|'
    return '\n'.join([line(cols.split()),line(['---']*len(cols.split()))]+[line(a) for a in rows])
def ci(v):return ' 至 '.join('%.3f'%x for x in v)
def show(x):return '／'.join(map(str,x))
def timing(z):
    return table('策略 总长 按时数 总轮数 轮/秒 毫秒/轮 破坏/微秒 重插/微秒 评分/毫秒 控制/毫秒 首获/毫秒 刷新数 每秒缩短 非经典占比%',[
     [names[k],f"{v['length']:.2f}",v['strict'],v['iterations']]+[f"{v[t]:.3f}" for t in ['speed','round_ms','ruin_us','insert_us','score_ms','overhead_ms','found_ms']]+[v['improvements'],round(v['gain_per_s'],2),round(v['math_fraction']*100,2)] for k,v in z.items()])
def main():
    d=read(p/'mechanisms.json')
    s=read(p/'statistics.json')
    e=read(p/'extra.json')
    f=s['301252']
    out={}
    get=lambda field,sec:{k.split('_')[1]:v for k,v in d[field].items() if k.startswith(str(sec)+'_')}
    a=get('rounds',None)
    out['轮']=timing(a)
    out['时']=timing(get('timing',.25))
    out['主']=timing(f['summary'])
    out['阶段']=table('策略 初段 中段 末段',[[names[k]]+['%.1f／%d／%.1f'%(x[0],x[1],x[3]) for x in v['stage']] for k,v in a.items()])
    out['时限']=table('秒 例数 经典总长 全程生成% 前十八轮% 前十八轮加速%',[[t,z['classic']['n'],round(z['classic']['length'],2)]+[round(z[k]['improvement'],3) for k in ('math','early','fast18')] for t in (.1,.25,.5,1.,2.) for z in [get('timing',t)]])
    out['复评']=table('策略 十八例总损失',[[names[k],round(v['loss'],2)] for k,v in get('selection',.25).items()])
    out['干预']=table('起点 即时缩短 最终缩短 胜平负 平均总变差 绕行 壳层 余量 总变差 停滞',[[i,round(v['now'],2),round(v['end'],2),show(v['wtl']),round(v['tv'],4)]+[round(v['spearman'][k],2) if k in v['spearman'] else '—' for k in ['detour','shell','slack','tv','lag']] for i,v in d['pulse'].items()])
    out['对比']=table('策略 相对参照 总量改善% 区间% 等权改善% 区间% 胜平负 原始概率 校正概率 共同按时数 共同改善%',[
       [names[k],names[b],round(v['total'],4),ci(v['total_ci']),round(v['mean'],4),ci(v['mean_ci']),show(v['wtl']),f"{v['p']:.5g}",f"{v['holm']:.5g}",v['common'][0],round(100*(1-v['common'][2]/v['common'][1]),4)] for key,v in f['pairs'].items() for k,b in [key.split('-')]])
    out['分层']=table('策略 对照 60 90 120 150 180 210 均匀 聚类 偏心 紧容量',[[names[k],names[b]]+[round(v['strata'][t],3) for t in '60 90 120 150 180 210 uniform clustered eccentric tight_capacity'.split()] for key,v in f['pairs'].items() for k,b in [key.split('-')]])
    out['重复']=table('策略 第一次% 第二次% 第三次% 全胜例 全负例',[[names[k]]+[round(x,4) for x in v['block_total']]+[v['positive_all'],v['negative_all']] for k,v in e.items()])
    out['附检']=table('求解种子 策略 对照 总量区间% 胜平负 校正概率',[[i,names[k],names[b],ci(v['total_ci']),show(v['wtl']),round(v['holm'],5)] for i,q in enumerate(list(s.values())[1:],2) for key,v in q['pairs'].items() for k,b in [key.split('-')]])
    from .heritage import save
    save('tables.json',out)
if __name__=='__main__':main()
