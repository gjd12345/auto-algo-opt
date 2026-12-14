"""Terminal decomposition for extra branches, using the measured base time as a common clock."""
from pathlib import Path
import json,sys
from .search import write,key

def analyse(path):
    cfg=json.loads((path/'protocol.json').read_bytes())
    by={(r['i'],r['name']):r['r'] for r in map(json.loads,(path/'paired.jsonl').read_bytes().splitlines())}
    out={}
    for c in cfg['candidates'][1:]:
        records=[]
        for i in range(cfg['n']):
            a=by[i,key(cfg['candidates'][0])]
            b=by[i,key(c)]
            # Delay the incumbent sequence by recorded extra computation only.
            # The completion moment of the base run is the comparison horizon.
            extra=b['second']['elapsed']
            completion=a['elapsed']
            def best(t):
                events=[e[2] for e in a['events'] if e[1]<=t]
                return min(events) if events else None
            a0=a['length']
            cut=best(completion-extra)
            assert cut is not None
            # Earliest two iterations contain every extra branch. May include
            # improvements made by the main operation; generous surrogate.
            early=min(e[2] for e in b['events'] if e[0]<=2)
            linked=b['length']
            s0=min(cut,early)
            records.append(dict(i=i,base=a0,extra=extra,delay_loss=cut-a0,early_gain=cut-s0,
                   residual=s0-linked,net=a0-linked,early=early,cut=cut,
                   nominal_cut=best(cfg['seconds']-extra),wins=b['second']['wins']))
        tot=lambda k:sum(r[k] for r in records)
        s={k:tot(k) for k in ['base','extra','delay_loss','early_gain','residual','net']}
        s.update(delay_count=sum(r['delay_loss']>1.e-7 for r in records),
                 retained=sum(r['early_gain']>1.e-7 for r in records),
                 nominal_loss=tot('nominal_cut')-tot('base'),
                 nominal_gain=sum(max(0.,r['nominal_cut']-r['early']) for r in records))
        print(c['policy'],{k:round(x,3) for k,x in s.items()})
        out[c['policy']]=dict(total=s,records=records)
    return out
if __name__=='__main__':write(Path(sys.argv[2]),analyse(Path(sys.argv[1])))