import hashlib
import hmac
import json
import zipfile
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import urlparse
from fastapi import FastAPI, Request, Query
from fastapi.responses import JSONResponse, FileResponse
from fastapi.staticfiles import StaticFiles
from .config import Settings
from .models import ProjectInput, ChecklistInput, CellEdit, MessageInput, VersionEdit, ModelChoice, DocumentVisibility
from .models import ProjectView, ChecklistView, CellView, TransitionView, RunView, SourcesView
from .service import Service, DomainError, PREFIX
from .extraction import tools_status, EXTRACTION_SCOPE
from .store import uid


def public_version(v):
    return {k: val for k, val in v.items() if k not in ('storage_path', 'view_path', 'fingerprint')}


def create_app(settings=None, provider=None):
    settings = settings or Settings()
    service = None

    @asynccontextmanager
    async def lifespan(app):
        nonlocal service
        service = Service(settings, provider)
        app.state.service = service
        try:
            yield
        finally:
            service.close()

    app = FastAPI(title='Помощник заполнения чек-листов ТО', version='1.0.0', lifespan=lifespan)

    @app.exception_handler(DomainError)
    async def domain_error(request, exc):
        return JSONResponse({'detail': exc.message}, status_code=exc.status)

    @app.middleware('http')
    async def boundaries(request, call_next):
        if request.url.path.startswith(PREFIX):
            if settings.api_key and not hmac.compare_digest(request.headers.get('X-API-Key', ''), settings.api_key):
                return JSONResponse({'detail': 'Нужен корректный X-API-Key.'}, status_code=401)
            if request.method not in ('GET', 'HEAD', 'OPTIONS'):
                origin = request.headers.get('origin')
                if origin and urlparse(origin).netloc != request.headers.get('host'):
                    return JSONResponse({'detail': 'Запрос с другого сайта запрещён.'}, status_code=403)
        response = await call_next(request)
        response.headers['X-Content-Type-Options'] = 'nosniff'
        response.headers['Referrer-Policy'] = 'same-origin'
        return response

    @app.get('/health')
    def health():
        return {'status': 'ok'}

    @app.get(PREFIX + '/settings')
    def connection_status():
        return {'provider': settings.provider, 'demo': service.provider.is_demo, 'model': settings.model,
                'credentials_configured': bool(settings.credentials), 'embeddings': settings.embeddings,
                'ocr': settings.ocr, 'extraction_scope': EXTRACTION_SCOPE,
                'tools': {k: bool(v) for k, v in tools_status().items()}, 'max_upload_mb': settings.max_upload_mb}

    @app.patch(PREFIX + '/settings/model')
    def change_model(data: ModelChoice):
        service.change_model(data.model)
        return connection_status()

    @app.get(PREFIX + '/projects', response_model=list[ProjectView])
    def projects():
        return service.store.list('project')

    @app.post(PREFIX + '/projects', status_code=201, response_model=ProjectView)
    def create_project(data: ProjectInput):
        return service.create_project(data.model_dump())

    @app.get(PREFIX + '/projects/{pid}', response_model=ProjectView)
    def project(pid: str):
        item = service.require('project', pid)
        item['checklists'] = [{'id': c['id'], 'title': c['title']} for c in service.store.list('checklist', pid)]
        item['coverage'] = service.coverage(pid)[1]
        item['jobs'] = service.store.list('job', pid)
        return item

    @app.post(PREFIX + '/projects/{pid}/documents', status_code=201)
    async def upload(pid: str, request: Request, filename: str = Query(min_length=1, max_length=255)):
        service.require('project', pid)
        filename = filename.replace('\\', '/').split('/')[-1]
        suffix = Path(filename).suffix.lower()
        if suffix not in ('.pdf', '.docx'):
            raise DomainError('Поддерживаются только PDF и DOCX.', 422)
        temp = settings.data_dir / 'files' / (uid() + '.upload')
        size, digest = 0, hashlib.sha256()
        try:
            with temp.open('wb') as out:
                async for chunk in request.stream():
                    size += len(chunk)
                    if size > settings.max_upload_mb * 1024 * 1024:
                        raise DomainError('Файл превышает настроенный лимит.', 413)
                    digest.update(chunk)
                    out.write(chunk)
            with temp.open('rb') as f:
                magic = f.read(1024)
            if suffix == '.pdf' and b'%PDF-' not in magic:
                raise DomainError('Файл не является PDF.', 422)
            if suffix == '.docx':
                try:
                    with zipfile.ZipFile(temp) as z:
                        if 'word/document.xml' not in z.namelist():
                            raise ValueError()
                        if sum(x.file_size for x in z.infolist()) > 512*1024*1024:
                            raise DomainError('Распакованный DOCX превышает 512 МБ.', 413)
                except (zipfile.BadZipFile, ValueError):
                    raise DomainError('Файл не является DOCX.', 422)
            return public_version(service.register_document(pid, filename, suffix, digest.hexdigest(), temp))
        finally:
            temp.unlink(missing_ok=True)

    @app.get(PREFIX + '/projects/{pid}/documents')
    def documents(pid: str):
        service.require('project', pid)
        return [public_version(v) for v in service.store.list('version', pid)]

    @app.patch(PREFIX + '/projects/{pid}/document-versions/{vid}/visibility')
    def visibility(pid: str, vid: str, data: DocumentVisibility):
        with service.lock:
            version = service.require('version', vid, pid)
            if any(x['status'] in ('queued', 'running') for kind in ('job', 'run') for x in service.store.list(kind, pid)):
                raise DomainError('Дождитесь завершения обработки и поиска в проекте.')
            version['hidden'] = data.hidden
            service.store.put('version', version)
            service.bump_index(pid)
            return public_version(version)

    @app.patch(PREFIX + '/projects/{pid}/documents/{did}/versions/{vid}')
    def edit_version(pid: str, did: str, vid: str, data: VersionEdit):
        return public_version(service.edit_version(pid, did, vid, data.model_dump(mode='json')))

    @app.post(PREFIX + '/projects/{pid}/document-versions/{vid}/cancel')
    def cancel_document(pid: str, vid: str):
        """Cancel a pending/queued/running document. In-flight work stops at its next checkpoint."""
        return public_version(service.cancel_document(pid, vid))

    @app.post(PREFIX + '/projects/{pid}/document-versions/{vid}/resume')
    def resume_document(pid: str, vid: str):
        """Return a cancelled document to pending; processing requires an explicit start."""
        return public_version(service.resume_document(pid, vid))

    @app.post(PREFIX + '/projects/{pid}/processing-jobs', status_code=202)
    def start_processing(pid: str, force: bool = False):
        return service.start_processing(pid, force)

    @app.get(PREFIX + '/projects/{pid}/processing-jobs/{jid}')
    def job(pid: str, jid: str):
        return service.require('job', jid, pid)

    @app.post(PREFIX + '/projects/{pid}/checklists', status_code=201, response_model=ChecklistView)
    def import_checklist(pid: str, data: ChecklistInput):
        return service.import_checklist(pid, data.model_dump())

    @app.get(PREFIX + '/projects/{pid}/checklists/{cid}', response_model=ChecklistView)
    def checklist(pid: str, cid: str):
        return service.checklist(pid, cid)

    @app.get(PREFIX + '/projects/{pid}/checklists/{cid}/export')
    def export(pid: str, cid: str):
        data = service.checklist(pid, cid)
        return JSONResponse(data, headers={'Content-Disposition': 'attachment; filename="checklist-state.json"'})

    @app.get(PREFIX + '/projects/{pid}/checklists/{cid}/next')
    def next_cell(pid: str, cid: str):
        service.require('checklist', cid, pid)
        return {'cell_id': service.next_cell(pid, cid)}

    @app.post(PREFIX + '/projects/{pid}/cells/{cid}/select', status_code=202, response_model=RunView)
    def select(pid: str, cid: str, refresh: bool = False):
        return service.select(pid, cid, refresh=refresh)

    @app.patch(PREFIX + '/projects/{pid}/cells/{cid}', response_model=CellView)
    def edit_cell(pid: str, cid: str, data: CellEdit):
        return service.edit_cell(pid, cid, data.value)

    @app.post(PREFIX + '/projects/{pid}/cells/{cid}/confirm', response_model=TransitionView)
    def confirm(pid: str, cid: str):
        return service.transition(pid, cid, 'confirmed')

    @app.post(PREFIX + '/projects/{pid}/cells/{cid}/skip', response_model=TransitionView)
    def skip(pid: str, cid: str):
        return service.transition(pid, cid, 'skipped')

    @app.post(PREFIX + '/projects/{pid}/cells/{cid}/messages', status_code=202, response_model=RunView)
    def message(pid: str, cid: str, data: MessageInput):
        return service.add_message(pid, cid, data.content, data.feedback)

    @app.get(PREFIX + '/projects/{pid}/search-runs/{rid}', response_model=RunView)
    def run(pid: str, rid: str):
        return service.require('run', rid, pid)

    @app.get(PREFIX + '/projects/{pid}/search-runs/{rid}/sources', response_model=SourcesView)
    def sources(pid: str, rid: str, offset: int = Query(0, ge=0), limit: int = Query(20, ge=1, le=100)):
        run = service.require('run', rid, pid)
        if run['status'] in ('queued', 'running'):
            return {'total': 0, 'items': [], 'next_offset': None}
        results = sorted([r for r in service.store.list('result', pid) if r['run_id'] == rid], key=lambda r: -r['score'])
        items = results[offset:offset+limit]
        for item in items:
            item['archived'] = not service.require('version', item['document_version_id'], pid)['is_active']
        return {'total': len(results), 'items': items, 'next_offset': offset+limit if offset+limit < len(results) else None}

    @app.get(PREFIX + '/projects/{pid}/document-versions/{vid}/overview')
    def overview(pid: str, vid: str, offset: int = Query(0, ge=0), limit: int = Query(50, ge=1, le=200)):
        v = service.require('version', vid, pid)
        records = sorted([p for p in service.store.list('page',pid) if p['version_id']==vid], key=lambda p:p['pdf_page'])
        for p in records:
            p['url'] = f'{PREFIX}/projects/{pid}/document-versions/{vid}/content#page={p["pdf_page"]}'
            p['description'] = p.get('sheet_title')
        successful = sum(p['status']!='error' for p in records)
        return dict(status=v['processing_status'], total_pages=v['page_count'], viewed=len(records), successful=successful,
                    failed=len(records)-successful, items=records[offset:offset+limit],
                    next_offset=offset+limit if offset+limit<len(records) else None,
                    summary=f'Просмотрено {len(records)}, успешно {successful}, ошибок {len(records)-successful}. Обзор только по штампам; технические параметры вне штампа не анализировались.')

    @app.post(PREFIX + '/projects/{pid}/document-versions/{vid}/retry-pages', status_code=202)
    def retry_pages(pid: str, vid: str):
        service.require('version',vid,pid)
        return service.start_processing(pid, version_id=vid)

    @app.get(PREFIX + '/projects/{pid}/cells/{cid}/page-candidates')
    def page_candidates(pid: str, cid: str):
        from .provider import tokens
        cell=service.require('cell',cid,pid)
        checklist=service.require('checklist',cell['checklist_id'],pid)
        work=next(w for w in checklist['works'] if w['id']==cell['work_item_id'])
        query=tokens(' '.join(str(work.get(k) or '') for k in ('original_work_name','engineering_system','equipment','parameter_label')))
        active={v['id'] for v in service.store.list('version',pid) if v['is_active'] and not v.get('hidden')}
        items=[]
        for p in service.store.list('page',pid):
            if p['version_id'] not in active or p.get('stamp_status')!='readable': continue
            matched=query & tokens((p.get('sheet_title') or '')+' '+(p.get('document_code') or ''))
            if matched:
                items.append(dict(pdf_page=p['pdf_page'],sheet_title=p.get('sheet_title'),document_code=p.get('document_code'),
                    explanation='Совпадение по названию штампа и обозначению документа',score=len(matched),
                    url=f'{PREFIX}/projects/{pid}/document-versions/{p["version_id"]}/content#page={p["pdf_page"]}'))
        return dict(items=sorted(items,key=lambda p:-p['score']), warning='Отсутствие кандидатов не означает отсутствия параметра в документе.')

    @app.get(PREFIX + '/projects/{pid}/history')
    def history(pid: str, cell_id: str | None = None, work_item_id: str | None = None):
        service.require('project', pid)
        if cell_id:
            service.require('cell', cell_id, pid)
        return [m for m in service.store.list('message', pid)
                if (not cell_id or m['cell_id'] == cell_id) and (not work_item_id or m['work_item_id'] == work_item_id)]

    @app.get(PREFIX + '/projects/{pid}/document-versions/{vid}/content')
    def content(pid: str, vid: str):
        v = service.require('version', vid, pid)
        if not v['view_path'] or not Path(v['view_path']).exists():
            raise DomainError('PDF для просмотра пока не готов.')
        return FileResponse(v['view_path'], media_type='application/pdf', headers={'Content-Disposition': 'inline'})

    static = Path(__file__).parent / 'static'
    app.mount('/static', StaticFiles(directory=static), name='static')

    @app.get('/', include_in_schema=False)
    def home():
        return FileResponse(static / 'index.html')

    return app


app = create_app()
