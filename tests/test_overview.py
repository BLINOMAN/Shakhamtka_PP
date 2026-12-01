import json
from pathlib import Path
from fastapi.testclient import TestClient
from checklist_agent.api import create_app, PREFIX
from checklist_agent.config import Settings
from checklist_agent.provider import DemoProvider, ProviderError
from test_agent import project, pdf_bytes, wait


def test_contract_preserved():
    before=json.loads(Path('openapi.before-overview.json').read_text(encoding='utf-8'))
    after=create_app().openapi()
    for path, methods in before['paths'].items():
        for method, operation in methods.items():
            assert path in after['paths'] and method in after['paths'][path]
            current=after['paths'][path][method]
            assert operation.get('requestBody')==current.get('requestBody')
            assert operation['responses']==current['responses']
    for name,schema in before['components']['schemas'].items():
        current=after['components']['schemas'][name]
        assert schema.get('required')==current.get('required')
        for field,value in schema.get('properties',{}).items():
            assert current['properties'][field]==value


class BrokenMetadata(DemoProvider):
    def metadata(self,text): raise ProviderError('bad metadata')


def test_overview_background_fallback_and_pagination(tmp_path):
    app=create_app(Settings(data_dir=tmp_path,provider='demo',ocr=False,api_key=''),BrokenMetadata())
    with TestClient(app) as c:
        pid=project(c)
        v=c.post(f'{PREFIX}/projects/{pid}/documents?filename=test.pdf',content=pdf_bytes()).json()
        base=f"{PREFIX}/projects/{pid}/document-versions/{v['id']}"
        assert c.get(base+'/overview').json()['viewed']==0
        job=c.post(f'{PREFIX}/projects/{pid}/processing-jobs').json()
        wait(c,f"{PREFIX}/projects/{pid}/processing-jobs/{job['id']}")
        overview=c.get(base+'/overview?limit=1').json()
        assert overview['viewed']==1 and overview['failed']==0
        page=overview['items'][0]
        assert page['sheet_title'] is None and page['stamp_status']=='uncertain'
        assert 'Метаданные не определены' in page['warnings']
        assert page['evidence'] and page['url'].endswith('#page=1')
        assert list(app.state.service.store.fragments(pid,[v['id']]))
        assert c.get(base+'/overview').json()==c.get(base+'/overview').json()


def test_failed_page_isolated_and_retry_preserves_success(tmp_path, monkeypatch):
    import checklist_agent.service as module
    calls=[]
    def source(*args):
        yield 1,2,[dict(text='stamp one',bbox=[1,2,3,4],extraction_method='text')],[]
        yield 2,2,[dict(text='stamp two',bbox=[1,2,3,4],extraction_method='text')],[]
    def stamp(provider,text):
        calls.append(text)
        if text=='stamp one' and calls.count(text)==1: raise ProviderError('bad')
        return dict(stamp_status='uncertain')
    monkeypatch.setattr(module,'pages',source);monkeypatch.setattr(module,'analyze_stamp',stamp)
    app=create_app(Settings(data_dir=tmp_path,provider='demo',ocr=False,api_key=''))
    with TestClient(app) as c:
        pid=project(c);v=c.post(f'{PREFIX}/projects/{pid}/documents?filename=test.pdf',content=pdf_bytes()).json()
        base=f"{PREFIX}/projects/{pid}/document-versions/{v['id']}"
        job=c.post(f'{PREFIX}/projects/{pid}/processing-jobs').json();wait(c,f"{PREFIX}/projects/{pid}/processing-jobs/{job['id']}")
        overview=c.get(base+'/overview').json();assert overview['failed']==1 and overview['successful']==1
        job=c.post(base+'/retry-pages').json();wait(c,f"{PREFIX}/projects/{pid}/processing-jobs/{job['id']}")
        assert c.get(base+'/overview').json()['failed']==0
        assert calls.count('stamp two')==1


def test_ranked_context_expands_without_duplicates(tmp_path, monkeypatch):
    from test_agent import checklist, seed, search
    from checklist_agent.models import Evaluation
    class Recorder(DemoProvider):
        def __init__(self): self.batches=[]
        def evaluate(self, context, fragments):
            self.batches.append([f['id'] for f in fragments])
            return Evaluation(matches=[])
    provider=Recorder()
    monkeypatch.setenv('AGENT_SEARCH_FRAGMENTS','2')
    app=create_app(Settings(data_dir=tmp_path,provider='demo',ocr=False,api_key=''),provider)
    with TestClient(app) as c:
        pid=project(c);cl=checklist(c,pid);cid=cl['works'][0]['cells'][0]['id']
        seed(app.state.service,pid,tuple('ГВС температура '+str(i) for i in range(7)))
        result=search(c,pid,cid)
        assert result['kind']=='not_found'
        assert [len(b) for b in provider.batches]==[2,2,2,1]
        ids=[f for b in provider.batches for f in b]
        assert len(set(ids))==7
