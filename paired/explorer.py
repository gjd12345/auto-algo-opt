"""Local viewer. Display untrusted responses solely as text, never render or execute them."""
from .rounds import *
from html import escape
from pathlib import Path
def build():
    rows=[]
    for p in sorted(BASE.glob('*/budget.sqlite3')):
        for r in lane(p.parent):
            def content(k):
                return (BASE/r[k]).read_text(encoding='utf8',errors='replace') if r[k] else ''
            try:prompt=json.loads(content('request'))['messages'][0]['content']
            except Exception:prompt=''
            try:reply=json.loads(content('response'))['choices'][0]['message']['content']
            except Exception:reply=content('response')
            rows.append(dict(r,prompt=prompt,reply=reply))
    template=(Path(__file__).with_name('viewer.html')).read_text(encoding='utf8')
    text=json.dumps(rows,ensure_ascii=False,allow_nan=False).replace('<','\\u003c')
    (BASE/'逐轮回放.html').write_text(template.replace('/*RECORDS*/[]',text),encoding='utf8')
if __name__=='__main__':build()