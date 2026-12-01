import io
import threading
import pytest
from reportlab.pdfgen import canvas
from PIL import Image, ImageDraw, ImageFont
from reportlab.lib.utils import ImageReader
from fastapi.testclient import TestClient
from checklist_agent.api import PREFIX, create_app
from checklist_agent.config import Settings
from checklist_agent.provider import DemoProvider
from checklist_agent.extraction import pages, EXTRACTION_SCOPE, tools_status
from checklist_agent.cancellation import ProcessingCancelled
from test_agent import project, wait, pdf_bytes, checklist, seed


@pytest.mark.parametrize('rotation',[0,90,180,270])
def test_only_displayed_bottom_right_quarter(tmp_path,rotation):
    from pypdf import PdfReader, PdfWriter
    # All four quadrants contain unique markers. /Rotate changes the displayed quadrant.
    path=tmp_path/'four.pdf';c=canvas.Canvas(str(path),pagesize=(600,800))
    for x,y,label in [(60,650,'TOPLEFT'),(360,650,'TOPRIGHT'),(60,150,'BOTTOMLEFT'),(360,150,'BOTTOMRIGHT')]:
        c.drawString(x,y,label)
    c.save()
    if rotation:
        reader=PdfReader(path);writer=PdfWriter();page=reader.pages[0];page.rotate(rotation);writer.add_page(page)
        with path.open('wb') as stream:writer.write(stream)
    text=' '.join(part['text'] for _,_,parts,_ in pages(path,use_ocr=False) for part in parts)
    expected={0:'BOTTOMRIGHT',90:'TOPRIGHT',180:'TOPLEFT',270:'BOTTOMLEFT'}[rotation]
    assert expected in text
    for other in {'TOPLEFT','TOPRIGHT','BOTTOMLEFT','BOTTOMRIGHT'}-{expected}:
        assert other not in text


def test_ocr_excludes_outside_quadrants(tmp_path):
    if not tools_status()['tesseract']:pytest.skip('Tesseract unavailable')
    path=tmp_path/'scan.pdf';img=Image.new('RGB',(1200,1600),'white');draw=ImageDraw.Draw(img)
    font=ImageFont.truetype('arial.ttf',36)
    draw.text((80,100),'FORBIDDEN999',font=font,fill='black')
    draw.text((700,1200),'STAMP123',font=font,fill='black')
    c=canvas.Canvas(str(path),pagesize=(600,800));c.drawImage(ImageReader(img),0,0,600,800);c.save()
    result=list(pages(path));text=' '.join(p['text'] for p in result[0][2])
    assert 'STAMP123' in text and 'FORBIDDEN' not in text
    assert all(p['bbox'][0]>=300 and p['bbox'][1]>=400 for p in result[0][2])


class PausingProvider(DemoProvider):
    def __init__(self):
        self.entered=threading.Event();self.release=threading.Event();self.calls=0;self.embeds=0

    def metadata(self,text):
        self.calls+=1
        if self.calls==1:
            self.entered.set()
            if not self.release.wait(10):raise RuntimeError('test timeout')
        return super().metadata(text)

    def embed(self,texts):
        self.embeds+=1
        return super().embed(texts)


def upload(c,pid,name):
    r=c.post(f'{PREFIX}/projects/{pid}/documents?filename={name}',content=pdf_bytes()+b'\n%'+name.encode())
    assert r.status_code==201
    return r.json()


def test_cancel_running_and_queued_then_resume(tmp_path):
    provider=PausingProvider();app=create_app(Settings(data_dir=tmp_path,provider='demo',ocr=False),provider)
    with TestClient(app) as c:
        pid=project(c);v1=upload(c,pid,'one.pdf');v2=upload(c,pid,'two.pdf')
        job=c.post(f'{PREFIX}/projects/{pid}/processing-jobs').json()
        try:
            assert provider.entered.wait(5)
            running=c.post(f"{PREFIX}/projects/{pid}/document-versions/{v1['id']}/cancel")
            assert running.json()['processing_status']=='cancelling'
            queued=c.post(f"{PREFIX}/projects/{pid}/document-versions/{v2['id']}/cancel")
            assert queued.json()['processing_status']=='cancelled'
            assert c.post(f"{PREFIX}/projects/{pid}/document-versions/{v2['id']}/resume").status_code==409
        finally:
            provider.release.set()
        done=wait(c,f"{PREFIX}/projects/{pid}/processing-jobs/{job['id']}")
        assert done['status']=='cancelled'
        assert provider.calls==1 and provider.embeds==0
        versions=c.get(f'{PREFIX}/projects/{pid}/documents').json()
        assert all(v['processing_status']=='cancelled' for v in versions)
        assert list(app.state.service.store.fragments(pid,[v1['id'],v2['id']]))==[]
        assert c.post(f'{PREFIX}/projects/{pid}/processing-jobs').status_code==409
        assert c.post(f"{PREFIX}/projects/{pid}/document-versions/{v1['id']}/resume").json()['processing_status']=='pending'
        next_job=c.post(f'{PREFIX}/projects/{pid}/processing-jobs').json()
        assert wait(c,f"{PREFIX}/projects/{pid}/processing-jobs/{next_job['id']}")['status']=='completed'
        assert provider.calls==2


def test_cancel_pending_scoped_and_persistent(tmp_path):
    settings=Settings(data_dir=tmp_path,provider='demo',ocr=False)
    with TestClient(create_app(settings,DemoProvider())) as c:
        pid=project(c);other=project(c,'Other');v=upload(c,pid,'pending.pdf')
        assert c.post(f"{PREFIX}/projects/{other}/document-versions/{v['id']}/cancel").status_code==404
        assert c.post(f"{PREFIX}/projects/{pid}/document-versions/{v['id']}/cancel").json()['processing_status']=='cancelled'
    with TestClient(create_app(settings,DemoProvider())) as c:
        assert c.get(f'{PREFIX}/projects/{pid}/documents').json()[0]['processing_status']=='cancelled'
        assert c.post(f'{PREFIX}/projects/{pid}/processing-jobs').status_code==409


def test_legacy_full_page_index_invalidated(tmp_path):
    settings=Settings(data_dir=tmp_path,provider='demo',ocr=False)
    with TestClient(create_app(settings,DemoProvider())) as c:
        s=c.app.state.service;pid=project(c);v,_=seed(s,pid)
        v['extraction_scope']='legacy-full-page';s.store.put('version',v)
    with TestClient(create_app(settings,DemoProvider())) as c:
        s=c.app.state.service;v=s.require('version',v['id'],pid)
        assert v['processing_status']=='pending' and v['completed_page']==0
        assert v['extraction_scope']==EXTRACTION_SCOPE
        assert list(s.store.fragments(pid,[v['id']]))==[]
        assert s.coverage(pid)[0]==[]


def test_extraction_stops_at_cancel_checkpoint(tmp_path):
    path=tmp_path/'x.pdf';path.write_bytes(pdf_bytes())
    def cancel():raise ProcessingCancelled()
    with pytest.raises(ProcessingCancelled):list(pages(path,check_cancel=cancel))


def test_cancel_one_document_does_not_cancel_others(tmp_path):
    provider=PausingProvider();app=create_app(Settings(data_dir=tmp_path,provider='demo',ocr=False),provider)
    with TestClient(app) as c:
        pid=project(c);first=upload(c,pid,'first.pdf');second=upload(c,pid,'second.pdf')
        job=c.post(f'{PREFIX}/projects/{pid}/processing-jobs').json()
        try:
            assert provider.entered.wait(5)
            assert c.post(f"{PREFIX}/projects/{pid}/document-versions/{first['id']}/cancel").status_code==200
        finally:provider.release.set()
        result=wait(c,f"{PREFIX}/projects/{pid}/processing-jobs/{job['id']}")
        assert result['status']=='completed_with_errors'
        states={v['id']:v['processing_status'] for v in c.get(f'{PREFIX}/projects/{pid}/documents').json()}
        assert states[first['id']]=='cancelled' and states[second['id']]=='completed'
        assert provider.calls==2 and provider.embeds==1


def test_gigachat_does_not_retry_after_cancellation(tmp_path):
    import time
    import httpx
    from checklist_agent.provider import GigaChatProvider
    provider=GigaChatProvider(Settings(data_dir=tmp_path,credentials='fake',retries=2))
    provider.token='test-token';provider.expires=time.time()+600
    cancelled=threading.Event();calls=[]
    def check():
        if cancelled.is_set():raise ProcessingCancelled()
    def handle(request):
        calls.append(request);cancelled.set()
        return httpx.Response(429,json={'error':'quota'})
    provider.cancel_check=check;provider.client.close()
    provider.client=httpx.Client(transport=httpx.MockTransport(handle))
    try:
        with pytest.raises(ProcessingCancelled):provider.post('chat/completions',{})
        assert len(calls)==1
    finally:provider.close()
