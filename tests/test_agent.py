import io
import json
import time
import zipfile
from pathlib import Path
import pytest
from fastapi.testclient import TestClient
from reportlab.pdfgen import canvas
from checklist_agent.api import create_app, PREFIX
from checklist_agent.config import Settings
from checklist_agent.models import Evaluation
from checklist_agent.provider import DemoProvider, ProviderError
from checklist_agent.service import empty
from checklist_agent.store import uid
from checklist_agent.extraction import pages, convert_docx


class ExactProvider(DemoProvider):
    is_demo = False

    def evaluate(self, context, fragments):
        matches = []
        for f in fragments:
            if 'ГВС' in f['text'] and context['engineering_system'] == 'ГВС':
                value = '60' if '60' in f['text'] and context['column_key'] == 'normative_parameters' else None
                matches.append(dict(fragment_id=f['id'], quote=f['text'], value=value, unit=None,
                                    relation='direct' if value else 'manual_review', context_confirmed=bool(value), explanation='Контролируемая тестовая фикстура.'))
        return Evaluation(matches=matches)


@pytest.fixture
def setup(tmp_path):
    settings = Settings(data_dir=tmp_path, provider='demo', ocr=False)
    app = create_app(settings, ExactProvider())
    with TestClient(app) as client:
        yield client, app.state.service, settings


def project(client, name='Тест'):
    r = client.post(PREFIX+'/projects', json={'name':name,'building_label':'Тестовое здание','engineering_system':'ГВС'})
    assert r.status_code == 201, r.text
    return r.json()['id']


def checklist(client, pid, value=None):
    data = {'title':'Тестовый чек-лист','works':[{'original_work_name':'Контроль температуры ГВС','engineering_system':'ГВС','parameter_label':'Температура',
             'cells':[{'column_key':'normative_parameters','value':value},{'column_key':'tolerance','value':None}]}]}
    r=client.post(f'{PREFIX}/projects/{pid}/checklists',json=data)
    assert r.status_code==201,r.text
    return r.json()


def seed(service, pid, texts=('ГВС температура 60 градусов.',), filename='test.pdf'):
    file=service.s.data_dir/(uid()+'.pdf')
    pdf=canvas.Canvas(str(file));pdf.drawString(30,750,'Controlled fixture');pdf.save()
    v=service.register_document(pid,filename,'.pdf',uid(),file)
    v.update(processing_status='completed',page_count=len(texts),completed_page=len(texts))
    service.store.put('version',v)
    ids=[]
    for n,text in enumerate(texts,1):
        f=dict(id=uid(),project_id=pid,document_version_id=v['id'],pdf_page=n,text=text,extraction_method='text',embedding=None)
        service.store.page_fragments(pid,v['id'],n,[f]);ids.append(f['id'])
    service.bump_index(pid)
    return v,ids


def wait(client, path):
    for _ in range(500):
        r=client.get(path);assert r.status_code==200,r.text
        obj=r.json()
        if obj['status'] not in ('queued','running'):return obj
        time.sleep(.01)
    pytest.fail('Task did not finish')


def search(client,pid,cid):
    r=client.post(f'{PREFIX}/projects/{pid}/cells/{cid}/select')
    assert r.status_code==202,r.text
    return wait(client,f"{PREFIX}/projects/{pid}/search-runs/{r.json()['id']}")


def test_manual_workflow_and_no_autofill(setup):
    c,s,_=setup;pid=project(c);cl=checklist(c,pid);cells=cl['works'][0]['cells'];cid=cells[0]['id'];seed(s,pid)
    run=search(c,pid,cid);assert run['kind']=='exact_value'
    assert s.require('cell',cid,pid)['value'] is None
    assert c.post(f'{PREFIX}/projects/{pid}/cells/{cid}/confirm').status_code==409
    r=c.patch(f'{PREFIX}/projects/{pid}/cells/{cid}',json={'value':0});assert r.json()['status']=='in_progress'
    r=c.post(f'{PREFIX}/projects/{pid}/cells/{cid}/confirm');assert r.json()['next_cell_id']==cells[1]['id']
    assert r.json()['cell']['status']=='confirmed'
    c.post(f"{PREFIX}/projects/{pid}/cells/{cells[1]['id']}/skip")
    summary=c.get(f"{PREFIX}/projects/{pid}/checklists/{cl['id']}").json()['summary']
    assert summary=={'empty':1,'unconfirmed':1,'skipped':1}


def test_zero_is_not_empty_and_column_uniqueness(setup):
    c,s,_=setup;pid=project(c);cl=checklist(c,pid,0)
    assert not empty(0) and empty('   ')
    assert c.get(f"{PREFIX}/projects/{pid}/checklists/{cl['id']}/next").json()['cell_id']==cl['works'][0]['cells'][1]['id']
    data={'title':'bad','works':[{'original_work_name':'A','engineering_system':'B','parameter_label':'C','cells':[{'column_key':'tolerance'},{'column_key':'tolerance'}]}]}
    assert c.post(f'{PREFIX}/projects/{pid}/checklists',json=data).status_code==422


def test_project_isolation(setup):
    c,s,_=setup;p1=project(c);p2=project(c,'Другой');cl=checklist(c,p1);cid=cl['works'][0]['cells'][0]['id'];v,_=seed(s,p1)
    for method,path,body in [('get',f'/document-versions/{v["id"]}/content',None),('post',f'/cells/{cid}/select',None),('patch',f'/cells/{cid}',{'value':'stolen'}),('get',f'/checklists/{cl["id"]}',None)]:
        r=c.request(method,f'{PREFIX}/projects/{p2}'+path,json=body);assert r.status_code==404


def test_repeat_search_and_all_sources_paginated(setup, monkeypatch):
    monkeypatch.setenv("AGENT_SEARCH_FRAGMENTS", "100")
    c,s,_=setup;pid=project(c);cl=checklist(c,pid);cid=cl['works'][0]['cells'][0]['id'];seed(s,pid,tuple('ГВС температура '+str(n) for n in range(25)))
    run=search(c,pid,cid);assert run['source_count']==25
    path=f"{PREFIX}/projects/{pid}/search-runs/{run['id']}/sources"
    first=c.get(path+'?limit=20').json();second=c.get(path+'?offset=20').json()
    assert first['next_offset']==20 and len(second['items'])==5
    r=c.post(f'{PREFIX}/projects/{pid}/cells/{cid}/messages',json={'content':'Значения нет','feedback':'not_useful'})
    repeated=wait(c,f"{PREFIX}/projects/{pid}/search-runs/{r.json()['id']}")
    assert repeated['kind']=='no_new_sources'
    seed(s,pid,('ГВС температура 60 новая страница',),'new.pdf')
    run=search(c,pid,cid);assert run['source_count']==1


def test_archive_and_old_link(setup):
    c,s,_=setup;pid=project(c);cl=checklist(c,pid);cid=cl['works'][0]['cells'][0]['id'];old,_=seed(s,pid,filename='one.pdf');new,_=seed(s,pid,filename='two.pdf')
    for v,date in [(old,'2025-01-01'),(new,'2026-01-01')]:
        r=c.patch(f"{PREFIX}/projects/{pid}/documents/{v['document_id']}/versions/{v['id']}",json={'document_family_id':'family','revision_date':date})
        assert r.status_code==200
    run=search(c,pid,cid);assert run['source_count']==1
    source=c.get(f"{PREFIX}/projects/{pid}/search-runs/{run['id']}/sources").json()['items'][0]
    assert source['document_version_id']==new['id']
    assert c.get(f"{PREFIX}/projects/{pid}/document-versions/{old['id']}/content").status_code==200


@pytest.mark.parametrize('bad_kind',['quote','id','value','context','unit'])
def test_fabrications_rejected(setup,bad_kind):
    c,s,_=setup;pid=project(c);cl=checklist(c,pid);cid=cl['works'][0]['cells'][0]['id'];seed(s,pid)
    class Invalid(ExactProvider):
        def evaluate(self,context,fragments):
            result=super().evaluate(context,fragments)
            match=result.matches[0]
            if bad_kind=='quote':match.quote='Invented quote'
            if bad_kind=='id':match.fragment_id='unknown'
            if bad_kind=='value':match.value='9999'
            if bad_kind=='context':match.context_confirmed=False
            if bad_kind=='unit':match.unit='bar'
            return result
    s.provider=Invalid();run=search(c,pid,cid)
    assert run['status']=='failed' and run['kind'] is None
    assert s.require('cell',cid,pid)['value'] is None


def test_provider_failure_is_not_not_found(setup):
    c,s,_=setup;pid=project(c);cl=checklist(c,pid);seed(s,pid)
    class Broken(ExactProvider):
        def query(self,context):raise ProviderError('Нет подключения')
    s.provider=Broken();run=search(c,pid,cl['works'][0]['cells'][0]['id'])
    assert run['status']=='failed' and run['error']=='Нет подключения'


def test_wrong_system_sources_only_and_empty(setup):
    c,s,_=setup;pid=project(c);cl=checklist(c,pid);cid=cl['works'][0]['cells'][0]['id'];seed(s,pid,('ХВС температура 60',))
    assert search(c,pid,cid)['kind']=='not_found'
    seed(s,pid,('ГВС: см. схему оборудования',),'two.pdf')
    assert search(c,pid,cid)['kind']=='sources_only'


def test_restart_persistence_and_interrupted_job(setup):
    c,s,settings=setup;pid=project(c);cl=checklist(c,pid);cid=cl['works'][0]['cells'][0]['id']
    c.patch(f'{PREFIX}/projects/{pid}/cells/{cid}',json={'value':'ручное значение'})
    s.store.put('job',{'id':'interrupted','project_id':pid,'status':'running'})
    other=create_app(settings,ExactProvider())
    with TestClient(other) as reloaded:
        assert reloaded.get(f"{PREFIX}/projects/{pid}/checklists/{cl['id']}").json()['works'][0]['cells'][0]['value']=='ручное значение'
        assert reloaded.get(f'{PREFIX}/projects/{pid}/processing-jobs/interrupted').json()['status']=='interrupted'


def pdf_bytes():
    out=io.BytesIO();pdf=canvas.Canvas(out);pdf.drawString(320,100,'GVS temperature 60 C');pdf.save();return out.getvalue()


def test_pdf_upload_processing_and_dedup(setup):
    c,s,_=setup;pid=project(c);data=pdf_bytes()
    r=c.post(f'{PREFIX}/projects/{pid}/documents?filename=sample.pdf',content=data);assert r.status_code==201
    assert 'storage_path' not in r.json()
    twice=c.post(f'{PREFIX}/projects/{pid}/documents?filename=sample.pdf',content=data);assert twice.json()['id']==r.json()['id']
    job=c.post(f'{PREFIX}/projects/{pid}/processing-jobs').json();done=wait(c,f"{PREFIX}/projects/{pid}/processing-jobs/{job['id']}")
    assert done['status']=='completed'
    documents=c.get(f'{PREFIX}/projects/{pid}/documents').json();assert documents[0]['revision_date'] is None
    assert documents[0]['page_count']==1
    assert c.post(f'{PREFIX}/projects/{pid}/documents?filename=bad.pdf',content=b'not pdf').status_code==422
    assert c.post(f'{PREFIX}/projects/{pid}/documents?filename=bad.docx',content=b'not docx').status_code==422


def test_partial_coverage_and_demo_no_exact_values(setup):
    c,s,_=setup;s.provider=DemoProvider();pid=project(c);cl=checklist(c,pid);seed(s,pid)
    extra,_=seed(s,pid,filename='missing.pdf');extra['processing_status']='failed';s.store.put('version',extra)
    run=search(c,pid,cl['works'][0]['cells'][0]['id'])
    assert run['kind']=='sources_only' and run['coverage']['partial'] and run['demo']


def test_duplicate_selection_reuses_run(setup):
    c,s,_=setup;pid=project(c);cl=checklist(c,pid);seed(s,pid);cid=cl['works'][0]['cells'][0]['id']
    first=search(c,pid,cid);second=search(c,pid,cid);assert first['id']==second['id']


def test_auth_origin_and_openapi(tmp_path):
    app=create_app(Settings(data_dir=tmp_path,provider='demo',api_key='test-secret'),DemoProvider())
    with TestClient(app) as c:
        assert c.get(PREFIX+'/projects').status_code==401
        assert c.get(PREFIX+'/projects',headers={'X-API-Key':'test-secret'}).status_code==200
        r=c.post(PREFIX+'/projects',headers={'X-API-Key':'test-secret','Origin':'https://other.example'},json={'name':'x','engineering_system':'x'})
        assert r.status_code==403
        assert c.get('/openapi.json').status_code==200
        assert c.get('/').status_code==200


def test_table_extraction(tmp_path):
    from reportlab.platypus import SimpleDocTemplate, Table
    path=tmp_path/'table.pdf'
    table=Table([['System','Temperature','Tolerance'],['GVS','60 C','2 C']]);table.setStyle([('GRID',(0,0),(-1,-1),1,'black')])
    pdf=canvas.Canvas(str(path));table.wrap(260,200);table.drawOn(pdf,310,100);pdf.save()
    extracted=list(pages(path,use_ocr=False))
    assert any(p['extraction_method']=='table' and 'Tolerance' in p['text'] and '2 C' in p['text'] for p in extracted[0][2])


def test_clarification_preserved(setup):
    c,s,_=setup;pid=project(c);cl=checklist(c,pid);seed(s,pid)
    class Clarify(ExactProvider):
        def evaluate(self,context,fragments):
            return Evaluation(matches=[],clarification='Уточните обозначение установки.')
    s.provider=Clarify();run=search(c,pid,cl['works'][0]['cells'][0]['id'])
    assert run['kind']=='needs_clarification'
    assert run['clarifications_needed']==['Уточните обозначение установки.']


def test_selection_does_not_move_late_result_to_another_cell(setup):
    c,s,_=setup;pid=project(c);cl=checklist(c,pid);seed(s,pid)
    first,second=cl['works'][0]['cells']
    r1=c.post(f"{PREFIX}/projects/{pid}/cells/{first['id']}/select").json()
    r2=c.post(f"{PREFIX}/projects/{pid}/cells/{second['id']}/select").json()
    result1=wait(c,f"{PREFIX}/projects/{pid}/search-runs/{r1['id']}")
    result2=wait(c,f"{PREFIX}/projects/{pid}/search-runs/{r2['id']}")
    assert result1['cell_id']==first['id'] and result2['cell_id']==second['id']
    assert result1['kind']=='exact_value' and result2['kind']=='sources_only'
    history=c.get(f"{PREFIX}/projects/{pid}/history?cell_id={second['id']}").json()
    assert all(m['cell_id']==second['id'] for m in history)


@pytest.mark.parametrize('status', ['failed', 'interrupted'])
def test_partial_sources_remain_visible(setup, status):
    c,s,_=setup
    pid=project(c); cl=checklist(c,pid); cid=cl['works'][0]['cells'][0]['id']
    seed(s,pid,('ГВС температура 60', 'ГВС температура 65'))
    run=search(c,pid,cid)
    run.update(status=status,error='Цитата модели не найдена в исходном фрагменте.')
    s.store.put('run',run)
    path=f"{PREFIX}/projects/{pid}/search-runs/{run['id']}/sources"
    response=c.get(path+'?limit=1')
    assert response.status_code == 200
    assert response.json()['total']==2
    assert response.json()['next_offset']==1
    assert len(c.get(path+'?offset=1').json()['items'])==1


def test_hide_restore_document(setup):
    c,s,_=setup; pid=project(c); v,_=seed(s,pid)
    path=f"{PREFIX}/projects/{pid}/document-versions/{v['id']}/visibility"
    assert c.patch(path,json={'hidden':True}).status_code==200
    assert s.coverage(pid)[0]==[]
    assert c.patch(path,json={'hidden':False}).status_code==200
    assert len(s.coverage(pid)[0])==1
    other=project(c,'Другой')
    assert c.patch(path.replace(pid,other),json={'hidden':True}).status_code==404


@pytest.mark.parametrize('status', ['completed','failed','interrupted'])
def test_saved_search_reused_after_value_edit(setup, status):
    c,s,_=setup; pid=project(c); cl=checklist(c,pid); cid=cl['works'][0]['cells'][0]['id']; seed(s,pid)
    run=search(c,pid,cid); run=s.require('run',run['id']); run['status']=status; s.store.put('run',run)
    c.patch(f'{PREFIX}/projects/{pid}/cells/{cid}',json={'value':'60'})
    path=f'{PREFIX}/projects/{pid}/cells/{cid}/select'
    result=c.post(path).json()
    assert result['id']==run['id'] and result['cached'] is True
    assert len(s.store.list('run',pid))==1
    fresh=c.post(path+'?refresh=true').json()
    assert fresh['id']!=run['id']
    wait(c,f"{PREFIX}/projects/{pid}/search-runs/{fresh['id']}")
