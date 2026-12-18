from .policy import search,regret
from .develop import *
import sys

def supplement(root):
    bank=json.loads((root/'bank.json').read_bytes())
    cases=dev()
    solve(cases[0],0,program(0),2)
    with (root/'neutral.jsonl').open('x') as f:
        for m in [0,1,4,8]:
            for i in bank['cal']+bank['fit']+bank['audit']:
                a=Trace() if i in bank['cal'] else None
                dump(f,m=m,j=-1,i=i,method='base',**solve(cases[i],m,a or program(0),18),
                     n=a.n if a else None,flip=a.flip if a else None)
    with (root/'timedev.jsonl').open('x') as f:
        for i in (2,13,21,29):
            for sec in [.1,.25,.5,1.,2.]:
                dump(f,i=i,sec=sec,**solve(cases[i],0,historic()[0],1000,ms=sec*930))

def replay(root):
    bank=json.loads((root/'bank.json').read_bytes())
    read=lambda name:[json.loads(x) for x in (root/(name+'.jsonl')).read_bytes().splitlines()]
    cross=read('cross')
    mat=np.array([[sum(x['loss'] for x in cross if x['m']==m and x['j']==j)
                  for j in range(5 if c.evolvable else 1)]+[np.inf]*(0 if c.evolvable else 4)
                  for m,c in enumerate(CONFIGS)])
    D=mat[:,0]
    V=mat.min(1)
    for a in range(len(D)):
        assert np.isclose(V[a]-V.min(),max(D-V-(D[a]-V[a])-(D-D[a])))
    print('cross',regret(D,V))
    for i in D.argsort():print(i,round(D[i],1),round(V[i],1),mat[i].argmin())
    raw=read('bank')+read('neutral')
    pilots=[x for x in raw if x['n']] if False else [x for x in raw if x.get('n')]
    signal={m:sum(x['flip'] for x in pilots if x['m']==m)/sum(x['n'] for x in pilots if x['m']==m)
            for m in [0,1,4,8]}
    print('signal',signal)
    data={(x['method'],x['m'],x['j'],x['i']):x for x in raw}
    cost=sum(x['elapsed'] for x in pilots)
    eventcost=sum(x['base']['elapsed'] for x in read('trace') if x['i'] in bank['cal'])+bank['proposal_cpu']
    trials=[]
    for method in bank['cat']:
        def sample(m,j,ids):
            return [data[method if j>=0 else 'base',m,j,i] for i in ids]
        for rep in range(24):
            order=np.random.default_rng(SEED+rep).permutation(8).tolist()
            def reveal(m,j,remaining):
                r=sample(m,j,bank['fit'])
                return sum(x['loss'] for x in r),sum(x['elapsed'] for x in r)
            for mode in ('fixed','screen','restart','current','recent','shrink','math','guard'):
                overhead=(eventcost if method=='critical' else 0)+(cost if mode=='math' else 0)
                a=search(reveal,order,mode,signal,overhead=overhead)
                assert a['complete']
                r=sample(a['m'],a['j'],bank['audit'])
                trials.append(dict(**a,audit=sum(x['loss'] for x in r),rep=rep,method=method))
    with (root/'replay.json').open('x') as f:json.dump(dict(signal=signal,trials=trials),f)
    for method in bank['cat']:
        for mode in dict.fromkeys(x['mode'] for x in trials):
            rows=[x for x in trials if x['method']==method and x['mode']==mode]
            print(method,mode,*[round(np.mean([x[q] for x in rows]),3) for q in ('loss','audit','spent')],
                  sum(x['first']!=x['m'] for x in rows))
    traces=read('trace')
    print('traces',[(q,sum(x[q]['loss'] for x in traces),sum(x[q].get('first',-1)>=0 for x in traces)) for q in ('base','radial','shell')])
    print('timing',[(x['i'],x['sec'],round(x['elapsed'],3),x['it'],round(x['loss'])) for x in read('timedev')])

if __name__=='__main__':
    r=Path(sys.argv[1])
    if 'collect' in sys.argv:supplement(r)
    replay(r)
