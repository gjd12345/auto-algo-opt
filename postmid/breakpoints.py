"""Order-sensitive proposals for a fixed, filtered action set. No solver side effects."""
import math
import numpy as np
from agent_skill_loop.interface_design.cvrp_sisr import _stable_scores


def hull(b, u, lo=-1., hi=1.):
    """O(n log n) exact-real formula, float64 computation. Endpoint ties are returned."""
    if len(b) != len(u) or not len(b) or not lo < hi or not np.isfinite([b,u]).all():
        raise ValueError('invalid lines')
    stack = []
    for i in sorted(range(len(b)), key=lambda i:(u[i], -b[i], i)):
        if stack and u[stack[-1][1]] == u[i]:
            continue
        x = -math.inf
        while stack:
            start,j = stack[-1]
            x = (float(b[j])-float(b[i]))/(float(u[i])-float(u[j]))
            if x > start:
                break
            stack.pop()
        stack.append((x if stack else -math.inf, i))
    return [x for x,_ in stack if lo <= x <= hi]


def rank_law(scores):
    """Anchor marginal for floor(n U^3), uniform within each stabilized tie."""
    order=np.argsort(-scores,kind='stable')
    v=scores[order]
    edges=np.r_[0,np.flatnonzero(v[1:]!=v[:-1])+1,len(order)]
    prob=np.empty(len(order))
    prob[order]=np.repeat(np.diff(np.cbrt(edges/len(order)))/np.diff(edges),np.diff(edges))
    return prob


def representative_values(states, count, lo=-1., hi=1.):
    """Quantile-stratified crossing proposals, verified after normalization/rounding."""
    events=[]
    for b,u in states:
        roots=hull(b,u,lo,hi)
        def action(t):
            return int(np.argmax(_stable_scores(b+t*u)))
        for i,x in enumerate(roots):
            l=(x+(roots[i-1] if i else lo))/2
            r=(x+(roots[i+1] if i+1<len(roots) else hi))/2
            if action(l)!=action(r) or action(x)!=action(l):
                events.append(x)
    grid=np.linspace(lo,hi,count+2)[1:-1]
    if not events:
        return list(map(float,grid)),0
    # Use interiors of intervals, not a numerically fragile equality.
    events.sort()
    proposals=[]
    for q in (np.arange(count)+.5)/count:
        i=min(len(events)-1,int(q*len(events)))
        a=events[i]
        j=np.searchsorted(events,a,side='right')
        z=(a+(events[j] if j<len(events) else hi))/2
        if lo<z<hi and z not in proposals:
            proposals.append(float(z))
    for z in grid:
        if len(proposals)>=count:break
        if z not in proposals:proposals.append(float(z))
    return proposals,len(events)


class Trace:
    """Full ordered actions for a development solve and a bounded reservoir of states."""
    def __init__(self,theta=0.,anchor=0.,limit=96):
        self.theta=theta
        self.anchor=anchor
        self.events=[]
        self.states=[]
        self.limit=limit
        self.rng=np.random.default_rng(8976)
        self.n=0
        self.flip=0
        self.rank_diff=0
        self.tv=[]
        self.scale_errors=0

    def __call__(self,*f):
        if len(f)==10:
            return f[1]+self.anchor*f[4]
        return .7*f[1]-f[0]+self.theta*f[3]

    def observe_insertion(self,features,scores,selected,customers,dest):
        self.events.append(('insert',int(customers[selected]),int(dest[selected])))
        u=features[:,3].copy()
        b=scores-self.theta*u
        self.n+=1
        j=self.n-1 if self.n<=self.limit else int(self.rng.integers(self.n))
        if j<self.limit:
            if j==len(self.states):self.states.append((b,u))
            else:self.states[j]=(b,u)
        alt=_stable_scores(b+.6*u)
        v=_stable_scores(scores)
        self.flip+=int(selected!=np.argmax(alt))
        self.rank_diff+=int(not np.array_equal(np.argsort(-v,kind='stable'),np.argsort(-alt,kind='stable')))
        self.scale_errors+=int(selected!=np.argmax(_stable_scores(2*scores+1)))

    def observe_anchor(self,columns,scores,rank,anchor):
        self.events.append(('anchor',int(anchor)))
        alt=_stable_scores(columns[1]+.65*columns[4])
        self.tv.append(float(np.abs(rank_law(scores)-rank_law(alt)).sum()/2))

