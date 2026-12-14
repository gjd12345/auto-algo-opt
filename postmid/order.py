"""Same kernel, same generated hook, alternate order. Development diagnostic only."""
from .gate import *
def rule(h,name):
    early=cv.compile_program(h)
    classic=cv.compile_program(cv.CLASSIC_SISR_V2_PROGRAM)
    class Phase:
        step=0
        def __call__(self,*x):
            anchor=len(x)==10
            self.step+=int(anchor)
            a=early if (name=='all' or (name=='front' and self.step<=18) or
                  (name=='back' and self.step>18)) else classic
            return a[cv._RUIN.name if anchor else cv._RECREATE.name](*x)
    p=Phase()
    return {cv._RUIN.name:p,cv._RECREATE.name:p}
def run(root):
    frozen=json.loads((root/'frozen.json').read_bytes())
    plan=json.loads((root/'plan.json').read_bytes())
    h=plan['choices'][frozen['phase']][1]
    names=['classic','front','back','all']
    cases=dev()
    def probe(i,k):
        t=time.perf_counter()
        f=rule(h,k)
        return timed(cases[i],0,f,max(.001,.25-time.perf_counter()+t))
    for k in names:probe(0,k)
    rng=random.Random(966)
    with (root/'order.jsonl').open('x') as f:
        for i in range(30):
            if i in plan['calibration']:continue
            rng.shuffle(names)
            for k in names:dump(f,i=i,k=k,**probe(i,k))
if __name__=='__main__':run(Path(sys.argv[1]))
