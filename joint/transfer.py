"""Leave one archived generation batch out. Fit only differences, never geometry labels."""
import sys,json
from pathlib import Path
import numpy as np
from .sample import sample

def features(c):
    p=np.array(c['customer_coordinates'])-c['depot']
    n=len(p)
    r=np.linalg.norm(p,axis=1)
    unit=max(float(r.mean()),1.e-15)
    d=np.linalg.norm(p[:,None]-p[None,:],axis=2)
    nn=np.partition(d,min(4,n-1),axis=1)[:,min(4,n-1)]
    w=np.array(c['demands'])/c['capacity']
    return np.array([n/120,float(n>120),np.linalg.norm(p.mean(0))/unit,
                     r.std()/unit,nn.mean()*np.sqrt(n)/unit,w.mean(),w.std(),w.sum()%1])

def load(parent):
    b=parent/'joint-value/data'
    sources=[
     (9350701,312,parent/'scoring-study/evidence/formal.jsonl'),
     (9350702,48,parent/'joint-study/evaluation.jsonl'),
     (9350711,24,b/'probe/timed.jsonl'),(9350712,24,b/'geometry/timed.jsonl'),
     (9350713,24,b/'race/pilot.jsonl'),(9350714,48,b/'race/select.jsonl'),
     (9350715,96,b/'interaction.jsonl')]
    groups=[]
    for seed,n,path in sources:
        costs={}
        for line in path.read_bytes().splitlines():
            x=json.loads(line)
            if seed==9350701 and x['seed']!=301252:continue
            name=x.get('candidate',x.get('name'))
            if name not in ('classic','recent','strong/plain','strong/classic','strong/recent'):continue
            i=x.get('i',x.get('index'))
            j=int(name.endswith('recent'))
            z=x.get('r',x.get('result',x))
            assert (i,j) not in costs and z['ok']
            costs[i,j]=z['loss']
        assert len(costs)==n*2
        values=np.array([[costs[i,j] for j in (0,1)] for i in range(n)])
        groups.append((seed,np.stack([features(c) for c in sample(seed,n)]),values))
    return groups

def learn(x,y,model):
    if model in ('all','by_size'):
        return dict(model=model,coef=[float(y[x[:,1]==i].mean()) for i in (0,1)] if model=='by_size' else [float(y.mean())])
    width={'scale':2,'geometry':5,'joint':8}[model]
    x=x[:,:width]
    center=x.mean(0)
    std=np.maximum(x.std(0),1e-6)
    design=(x-center)/std
    coeff=np.linalg.solve(design.T@design+len(y)*.25*np.eye(width),design.T@(y-y.mean()))/std
    return dict(model=model,coef=[float(y.mean()-center@coeff),*map(float,coeff)])

def prediction(x,p):
    c=p['coef']
    if p['model']=='by_size':return np.take(c,x[:,1].astype(int))
    return c[0]+x[:,:len(c)-1]@np.asarray(c[1:])

def analyse(root):
    groups=load(root.parent)
    candidates=['all','by_size','scale','geometry','joint']
    log=[]
    for g,x,z in groups:
        train=np.concatenate([u for i,u,v in groups if i!=g])
        gains=np.concatenate([v[:,0]-v[:,1] for i,u,v in groups if i!=g])
        row=dict(g=g,n=len(x),small=float(100*(1-z[x[:,1]==0,1].sum()/z[x[:,1]==0,0].sum())),
                 large=float(100*(1-z[x[:,1]>0,1].sum()/z[x[:,1]>0,0].sum())))
        losses=dict(classic=z[:,0].sum(),recent=z[:,1].sum(),
             original_split=np.where(x[:,1]==0,z[:,1],z[:,0]).sum(),
             hindsight=z.min(1).sum())
        for k in candidates:
            fitted=learn(train,gains,k)
            use=prediction(x,fitted)>0
            losses[k]=np.where(use,z[:,1],z[:,0]).sum()
        row['loss']=losses
        log.append(row)
    totals={k:sum(v['loss'][k] for v in log) for k in losses}
    x=np.concatenate([x for g,x,z in groups])
    y=np.concatenate([z[:,0]-z[:,1] for g,x,z in groups])
    params={k:learn(x,y,k) for k in candidates}
    return dict(by_batch=log,totals=totals,params=params)
if __name__=='__main__':
    root=Path(sys.argv[1])
    out=analyse(root)
    for v in out['by_batch']:print(v['g'],round(v['small'],3),round(v['large'],3),{k:round(x,2) for k,x in v['loss'].items()})
    print(out['totals'],out['params'])
    with (root/'data/transfer.json').open('x') as f:json.dump(out,f,indent=2)
