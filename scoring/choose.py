from .develop import *
def rank(data,names):
    z={k:sum(x['loss'] for x in data if x['name']==k) for k in names}
    return sorted(names,key=lambda k:z[k]),z
def main():
    warm()
    path=Y/'evidence'
    fit=[x for x in rows(path/'timing.jsonl') if x['sec']==.25]
    fixed=rank(fit,FIX+['reverse','cycle'])[0][:2]
    adapt=rank(fit,ADAPT)[0][:2]+['budget']
    ids=['classic','early']+fixed+adapt
    # Second seed and disjoint instances. Compare all finalists in a single pass.
    batch('selection.jsonl',[(i,.25,1000,0,ids,False,7114) for i in CHECK])
    test=rows(path/'selection.jsonl')
    r,z=rank(test,ids)
    cf,ca=rank(test,fixed)[0][0],rank(test,adapt)[0][0]
    cr=rows(path/'cross.jsonl')
    def table(group):
        return {k:sum(x['loss'] for x in group if x['name']==k) for k in ['classic','math','early','fast18','recent']}
    # Allow a new outer trial only if at least one common candidate improves on the primary structure.
    baseline,challenge=table(fit),table(cr)
    chosen=0 if min(baseline.values())<=min(challenge.values()) else 5
    if chosen==5:
        batch('challenge.jsonl',[(i,.25,1000,5,['classic','early',cf,ca],False,7114) for i in CHECK])
        cr=rows(path/'challenge.jsonl')
        best5,z5=rank(cr,['classic','early',cf,ca])
    else:z5={}
    pairs=[(0,k,v) for k,v in z.items() if k in ['classic','early',cf,ca]]+[(5,k,v) for k,v in z5.items()]
    record=dict(fixed=cf,adaptive=ca,shortlist=ids,selection=z,primary=baseline,challenger=challenge,
                selection5=z5,deploy=min(pairs,key=lambda p:p[-1]),calls=0)
    print(record)
    save('choice.json',record)
if __name__=='__main__':main()
