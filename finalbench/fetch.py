from pathlib import Path
import requests, concurrent.futures, time
root=Path('../final-bench-evidence')
names={'X-n502-k39':226,'X-n524-k153':228,'X-n979-k58':256,'X-n1001-k43':257,'XL-n1048-k237':280,'XL-n1934-k46':299,'XL-n2028-k617':301,'XL-n2121-k186':303,'Leuven1':266,'XL-n4951-k203':347,'XL-n5061-k184':348,'Antwerp1':258}
opt={'pr1002':259045,'u1060':224094,'vm1748':336556,'pcb3038':137694,'rl5915':565530}
urls={n+'.'+ext:f'https://galgos.inf.puc-rio.br/cvrplib/en/download/{kind}/{i}' for n,i in names.items() for kind,ext in [('instance','vrp'),('bks','sol')]}
urls.update({n+'.tsp':f'https://raw.githubusercontent.com/mastqe/tsplib/master/{n}.tsp' for n in opt})
def get(name):
    p=root/name
    if p.exists():return
    for _ in range(3):
        try:
            r=requests.get(urls[name],timeout=20)
            r.raise_for_status()
            assert b'SECTION' in r.content or b'Route' in r.content
            p.write_bytes(r.content)
            return
        except Exception as e:print(name,e);time.sleep(1)
if __name__=='__main__':
    root.mkdir(exist_ok=True)
    with concurrent.futures.ThreadPoolExecutor(5) as ex:list(ex.map(get,urls))