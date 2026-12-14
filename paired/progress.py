import sqlite3,collections
from .protocol import *
def progress():
    counts=collections.Counter()
    for p in sorted(BASE.glob('*/budget.sqlite3')):
        folder=p.parent
        with sqlite3.connect(p) as db:
            rows=db.execute('select state,details from attempts').fetchall()
        counts.update(x[0] for x in rows)
        guided='guided' in folder.name
        f=folder/('checkpoint_state.json' if guided else 'direct.json')
        d=read(f) if f.exists() else {}
        entries=d.get('archive' if guided else 'entries',[])
        full=[e['dev_metrics']['score'] for e in entries if e['dev_metrics']['completed']==4]
        print(folder.name,len(rows),len(entries),len(full),round(min(full),5) if full else '-',[x.get('status') for x in d.get('history',[])[-2:]])
    print(counts,'STOP',(BASE/'STOP').exists())
if __name__=='__main__':progress()