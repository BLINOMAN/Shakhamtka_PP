"""Read-only source corpus check, uploads immutable copies to a separate test project."""
from pathlib import Path
import json
import time
import httpx
from pypdf import PdfReader

root=Path(__file__).resolve().parents[1]
source=root.parent/'Чертежи'
base='http://127.0.0.1:8091/v1/checklist-agent'
report={'source_count':0,'pages':0,'bytes':0,'documents':[]}
with httpx.Client(timeout=180) as client:
    p=client.post(base+'/projects',json={'name':'Проверка реальных чертежей','building_label':'ВИЗ СПОРТ · дом №1','engineering_system':'Диспетчеризация лифтов'}).json()
    pid=p['id']
    selected=None
    for file in source.glob('*.pdf'):
        count=len(PdfReader(file).pages)
        report['source_count']+=1;report['pages']+=count;report['bytes']+=file.stat().st_size
        report['documents'].append({'filename':file.name,'pages':count,'bytes':file.stat().st_size})
        # Process a real complete document in the application, rather than claiming a full OCR corpus run.
        if 'ДЛ1' in file.name:
            selected=file
    if not selected:
        raise RuntimeError('Expected real test document was not found')
    with selected.open('rb') as stream:
        response=client.post(base+f'/projects/{pid}/documents',params={'filename':selected.name},content=stream)
    response.raise_for_status();version=response.json()
    job=client.post(base+f'/projects/{pid}/processing-jobs').json()
    for attempt in range(600):
        status=client.get(base+f"/projects/{pid}/processing-jobs/{job['id']}").json()
        if status['status'] not in ('queued','running'):break
        if attempt%10==0:print('Processing real PDF...',flush=True)
        time.sleep(2)
    report['processed_document']=selected.name;report['job']=status
    docs=client.get(base+f'/projects/{pid}/documents').json();report['version']=docs[0]
    checklist={'title':'ТЕСТОВЫЙ запрос по реальному документу','works':[{'original_work_name':'Поиск сведений о диспетчеризации лифтов','engineering_system':'Диспетчеризация лифтов','parameter_label':'Диспетчеризация','cells':[{'column_key':'normative_parameters','value':None},{'column_key':'tolerance','value':None}]}]}
    response=client.post(base+f'/projects/{pid}/checklists',json=checklist);response.raise_for_status();cl=response.json()
    cid=cl['works'][0]['cells'][0]['id']
    response=client.post(base+f'/projects/{pid}/cells/{cid}/select');response.raise_for_status();run=response.json()
    for attempt in range(300):
        run=client.get(base+f"/projects/{pid}/search-runs/{run['id']}").json()
        if run['status'] not in ('queued','running'):break
        time.sleep(1)
    report['search']=run
    sources=client.get(base+f"/projects/{pid}/search-runs/{run['id']}/sources").json()
    report['source_results']=sources['total']
    if sources['items']:
        link=sources['items'][0]['url'].split('#')[0]
        opened=client.get('http://127.0.0.1:8091'+link)
        report['source_navigation_ok']=opened.status_code==200 and opened.content.startswith(b'%PDF')
    root.joinpath('validation').mkdir(exist_ok=True)
    root.joinpath('validation/real_documents.json').write_text(json.dumps(report,ensure_ascii=False,indent=2),encoding='utf-8')
    print(json.dumps({k:report[k] for k in ['source_count','pages','processed_document','source_results','source_navigation_ok']},ensure_ascii=False),flush=True)
