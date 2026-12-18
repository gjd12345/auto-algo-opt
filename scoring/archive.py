"""Collect an overlay and hash manifest without modifying any input."""
import pathlib,hashlib,zipfile,subprocess
from .heritage import Y,ROOT,D,X,sha
def main():
    for root in (D,X):
        lines=(root/'SHA256SUMS.txt').read_text('utf8').splitlines()
        for s in lines:assert sha(root/s[66:])==s[:64],s
        print(root,len(lines))
    for name in ('auto-algo-opt','aao-potential','fudan-master-thesis'):
        before=(Y/'evidence'/(name+'.status')).read_text('utf-8-sig').splitlines()
        after=subprocess.check_output(['git','--no-optional-locks','-c','core.quotepath=false','status','-b','--porcelain=v2','-uall'],cwd=ROOT/name).decode().splitlines()
        print(name,len(before),len(after),before==after)
        if before!=after: print('status differences',len(set(before)^set(after)))
    b=Y/'base'
    files=[p.relative_to(b) for p in b.rglob('*') if p.is_file()]
    assert len(files)==37
    assert all(sha(b/x)==sha(ROOT/'aao-potential'/x) for x in files)
    files+=sorted(pathlib.Path('scoring').glob('*.py'))
    for p in files:compile(p.read_bytes(),str(p),'exec')
    for p in (Y/'reports').glob('*.md'):
        text=p.read_text(encoding='utf8')
        assert '{{' not in text and '\ufffd' not in text,p
        print(p.name,len(text))
    assert len(list((Y/'reports').glob('*.md')))==6
    with zipfile.ZipFile(Y/'source.zip','x',zipfile.ZIP_DEFLATED) as out:
        for p in files:out.write(p,p.as_posix())
    with zipfile.ZipFile(Y/'source.zip') as z:
        assert all(z.read(p.as_posix())==p.read_bytes() for p in files)
    sums=Y/'SHA256SUMS.txt'
    with sums.open('x',encoding='utf8') as f:
        for p in sorted(Y.rglob('*')):
            if p.is_file() and 'jit' not in p.parts and p!=sums:
                f.write(sha(p)+'  '+p.relative_to(Y).as_posix()+'\n')
    records=sums.read_text('utf8').splitlines()
    for line in records:assert sha(Y/line[66:])==line[:64]
    print(len(files),len(records),sha(sums))
if __name__=='__main__':main()
