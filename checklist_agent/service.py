import hashlib
import json
import math
import re
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from .store import Store, uid, now
from .provider import DemoProvider, GigaChatProvider, ProviderError, tokens, analyze_stamp
from .extraction import pages, convert_docx, ExtractionError, EXTRACTION_SCOPE, STAMP_WIDTH, STAMP_HEIGHT
from .cancellation import ProcessingCancelled

PREFIX = '/v1/checklist-agent'


class DomainError(Exception):
    def __init__(self, message, status=409):
        self.message, self.status = message, status


def empty(value):
    return value is None or (isinstance(value, str) and not value.strip())


def normalize(text):
    return re.sub(r'\s+', ' ', text).strip()


class Service:
    def __init__(self, settings, provider=None):
        self.s = settings
        settings.data_dir.mkdir(parents=True, exist_ok=True)
        (settings.data_dir / 'files').mkdir(exist_ok=True)
        self.store = Store(settings.data_dir / 'agent.sqlite3')
        saved_model = self.store.get('setting', 'generation-model')
        if saved_model:
            settings.model = saved_model['model']
        if settings.provider not in ('demo', 'gigachat'):
            raise ValueError('AGENT_PROVIDER must be demo or gigachat')
        self.provider = provider or (DemoProvider() if settings.provider == 'demo' else GigaChatProvider(settings))
        self.pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix='agent-worker')
        self.lock = threading.RLock()
        # Persistent jobs are resumable; a previous process cannot remain running.
        for kind in ('job', 'run'):
            for item in self.store.list(kind):
                if item['status'] in ('queued', 'running'):
                    item.update(status='interrupted', error='Приложение перезапущено. Повторите операцию.', updated_at=now())
                    self.store.put(kind, item)
        affected = set()
        for version in self.store.list('version'):
            if version.get('cancel_requested'):
                version.update(processing_status='cancelled', processing_error=None)
            elif version.get('extraction_scope') != EXTRACTION_SCOPE:
                version.update(processing_status='pending', completed_page=0, warnings=[],
                               processing_error='Нужна повторная обработка: теперь анализируется только правая нижняя четверть.',
                               extraction_scope=EXTRACTION_SCOPE, fingerprint=None)
                self.store.clear_fragments(version['project_id'], version['id'])
            elif version['processing_status'] in ('processing', 'queued', 'cancelling'):
                version.update(processing_status='interrupted', processing_error='Обработка прервана перезапуском.')
            else:
                continue
            self.store.put('version', version)
            affected.add(version['project_id'])
        for project_id in affected:
            self.bump_index(project_id)

    def change_model(self, model):
        with self.lock:
            if model == self.s.model:
                return
            if any(item['status'] in ('queued', 'running')
                   for kind in ('job', 'run') for item in self.store.list(kind)):
                raise DomainError('Дождитесь завершения обработки документов и поиска перед сменой модели.')
            self.store.put('setting', dict(id='generation-model', model=model, updated_at=now()))
            self.s.model = model

    def close(self):
        self.pool.shutdown(wait=True, cancel_futures=False)
        self.provider.close()

    def require(self, kind, item_id, project_id=None):
        item = self.store.get(kind, item_id, project_id)
        if not item:
            raise DomainError('Объект не найден в этом проекте.', 404)
        return item

    def bump_index(self, project_id):
        with self.lock:
            p = self.require('project', project_id)
            p['index_version'] += 1
            p['updated_at'] = now()
            self.store.put('project', p)

    def create_project(self, data):
        return self.store.put('project', dict(data, id=uid(), index_version=0, created_at=now(), updated_at=now()))

    def import_checklist(self, pid, data):
        self.require('project', pid)
        with self.lock:
            checklist = dict(id=uid(), project_id=pid, title=data['title'], created_at=now(), works=[])
            for order, work in enumerate(data['works']):
                work = dict(work, id=uid(), order=order, cells=sorted(work['cells'], key=lambda c: c['column_key'] == 'tolerance'))
                for column_order, cell in enumerate(work['cells']):
                    item = dict(cell, id=uid(), project_id=pid, checklist_id=checklist['id'], work_item_id=work['id'],
                                order=order*2+column_order, status='pending', confirmed_at=None, revision=0)
                    self.store.put('cell', item)
                    cell['id'] = item['id']
                checklist['works'].append(work)
            self.store.put('checklist', checklist)
            return self.checklist(pid, checklist['id'])

    def checklist(self, pid, cid):
        item = self.require('checklist', cid, pid)
        cells = []
        for work in item['works']:
            work['cells'] = [self.require('cell', c['id'], pid) for c in work['cells']]
            cells.extend(work['cells'])
        item['summary'] = {'empty': sum(empty(c['value']) for c in cells),
                           'unconfirmed': sum(c['status'] != 'confirmed' for c in cells),
                           'skipped': sum(c['status'] == 'skipped' for c in cells)}
        return item

    def next_cell(self, pid, checklist_id, current_id=None):
        cells = sorted([c for c in self.store.list('cell', pid) if c['checklist_id'] == checklist_id], key=lambda c: c['order'])
        candidates = [c for c in cells if empty(c['value']) and c['status'] not in ('skipped', 'confirmed') and c['id'] != current_id]
        if current_id:
            current = self.require('cell', current_id, pid)
            candidates = [c for c in candidates if c['order'] > current['order']] + [c for c in candidates if c['order'] < current['order']]
        return candidates[0]['id'] if candidates else None

    def edit_cell(self, pid, cid, value):
        with self.lock:
            cell = self.require('cell', cid, pid)
            cell.update(value=value, status='in_progress', confirmed_at=None)
            return self.store.put('cell', cell)

    def transition(self, pid, cid, action):
        with self.lock:
            cell = self.require('cell', cid, pid)
            if action == 'confirmed' and empty(cell['value']):
                raise DomainError('Пустую ячейку нельзя подтвердить. Используйте «Пропустить».')
            cell.update(status=action, confirmed_at=now() if action == 'confirmed' else None)
            self.store.put('cell', cell)
            return {'cell': cell, 'next_cell_id': self.next_cell(pid, cell['checklist_id'], cid)}

    def add_message(self, pid, cid, content, feedback):
        with self.lock:
            cell = self.require('cell', cid, pid)
            self.store.put('message', dict(id=uid(), project_id=pid, cell_id=cid, work_item_id=cell['work_item_id'],
                                          role='user', content=content, feedback=feedback, created_at=now()))
            cell['revision'] += 1
            self.store.put('cell', cell)
            return self.select(pid, cid, repeat=feedback == 'not_useful')

    def register_document(self, pid, filename, extension, checksum, temp_path):
        self.require('project', pid)
        with self.lock:
            for v in self.store.list('version', pid):
                if v['sha256'] == checksum:
                    temp_path.unlink(missing_ok=True)
                    return v
            doc = next((d for d in self.store.list('document', pid) if d['original_name'] == filename), None)
            if not doc:
                doc = dict(id=uid(), project_id=pid, original_name=filename, media_type=extension, document_family_id=uid())
                self.store.put('document', doc)
            vid = uid()
            path = self.s.data_dir / 'files' / (vid + extension)
            temp_path.replace(path)
            v = dict(id=vid, project_id=pid, document_id=doc['id'], original_name=filename,
                     document_family_id=doc['document_family_id'], sha256=checksum, storage_path=str(path),
                     revision_date=None, revision_date_source=None, revision_label=None, is_active=True,
                     processing_status='pending', processing_error=None, completed_page=0, page_count=0,
                     warnings=[], view_path=str(path) if extension == '.pdf' else None, created_at=now(),
                     extraction_scope=EXTRACTION_SCOPE, cancel_requested=False)
            self.store.put('version', v)
            self.bump_index(pid)
            return v

    def edit_version(self, pid, did, vid, data):
        with self.lock:
            self.require('document', did, pid)
            v = self.require('version', vid, pid)
            if v['document_id'] != did:
                raise DomainError('Версия не принадлежит документу.', 404)
            previous_family = v['document_family_id']
            v.update(data, revision_date_source='explicit_metadata' if data['revision_date'] else None)
            self.store.put('version', v)
            for family in {previous_family, v['document_family_id']}:
                family_versions = [x for x in self.store.list('version', pid) if x['document_family_id'] == family]
                dates = [x['revision_date'] for x in family_versions if x['revision_date']]
                latest = max(dates) if dates else None
                for x in family_versions:
                    x['is_active'] = not x['revision_date'] or x['revision_date'] == latest
                    self.store.put('version', x)
            self.bump_index(pid)
            return self.require('version', vid, pid)

    def start_processing(self, pid, force=False, version_id=None):
        self.require('project', pid)
        with self.lock:
            if any(j['status'] in ('queued', 'running') for j in self.store.list('job', pid)):
                raise DomainError('Обработка проекта уже выполняется.')
            versions = [v for v in self.store.list('version', pid) if v['is_active'] and not v.get('hidden') and not v.get('cancel_requested') and v['processing_status'] != 'cancelled']
            if version_id is not None:
                versions = [v for v in versions if v['id']==version_id]
            if not versions:
                raise DomainError('Нет документов для обработки. Загрузите файл или верните отменённый документ в очередь.')
            job = dict(id=uid(), project_id=pid, status='queued', error=None, documents=[], version_ids=[v['id'] for v in versions], created_at=now(), updated_at=now())
            self.store.put('job', job)
            for version in versions:
                if force or version.get('fingerprint') != self.processing_fingerprint() or version['processing_status'] != 'completed':
                    version['previous_processing_status'] = version['processing_status']
                    version['processing_status'] = 'queued'
                    self.store.put('version', version)
            self.pool.submit(self.process, job['id'], force)
            return job

    def processing_fingerprint(self):
        return hashlib.sha256(json.dumps([self.s.provider, self.s.model, self.s.ocr, self.s.embeddings,
                                         self.s.embedding_model, EXTRACTION_SCOPE, str(STAMP_WIDTH), str(STAMP_HEIGHT), 'overview-v1']).encode()).hexdigest()

    def cancel_document(self, pid, vid):
        with self.lock:
            v = self.require('version', vid, pid)
            if v['processing_status'] in ('cancelled', 'cancelling'):
                return v
            if v['processing_status'] not in ('pending', 'queued', 'processing', 'interrupted'):
                raise DomainError('Документ сейчас не обрабатывается и не ожидает обработки.')
            v['cancel_requested'] = True
            v['processing_status'] = 'cancelling' if v['processing_status'] == 'processing' else 'cancelled'
            v['processing_error'] = None
            self.store.put('version', v)
            if v['processing_status'] == 'cancelled':
                self.store.clear_fragments(pid, vid)
            self.bump_index(pid)
            return v

    def resume_document(self, pid, vid):
        with self.lock:
            v = self.require('version', vid, pid)
            if v['processing_status'] != 'cancelled':
                raise DomainError('Вернуть в очередь можно только отменённый документ.')
            if any(j['status'] in ('queued', 'running') and vid in j.get('version_ids', []) for j in self.store.list('job', pid)):
                raise DomainError('Дождитесь завершения текущего задания, затем верните документ в очередь.')
            v.update(cancel_requested=False, processing_status='pending', completed_page=0, fingerprint=None, warnings=[])
            self.store.put('version', v)
            return v

    def process(self, job_id, force):
        job = self.require('job', job_id)
        pid = job['project_id']
        job.update(status='running', updated_at=now())
        self.store.put('job', job)
        fingerprint = self.processing_fingerprint()
        try:
            for vid in job['version_ids']:
                v = self.require('version', vid, pid)
                if not v['is_active']:
                    continue
                if v.get('cancel_requested'):
                    job['documents'].append({'version_id': vid, 'status': 'cancelled', 'error': None})
                    self.store.put('job', job)
                    continue
                if not force and v.get('fingerprint') == fingerprint and v['processing_status'] == 'completed':
                    job['documents'].append({'version_id': v['id'], 'status': 'unchanged'})
                    self.store.put('job', job)
                    continue
                try:
                    def check_cancel():
                        if self.require('version', vid, pid).get('cancel_requested'):
                            raise ProcessingCancelled()
                    self.provider.cancel_check = check_cancel
                    check_cancel()
                    source = Path(v['storage_path'])
                    if source.suffix.lower() == '.docx' and not v['view_path']:
                        v['view_path'] = str(convert_docx(source, self.s.data_dir / 'rendered' / v['id']))
                    restart = force or v.get('fingerprint') != fingerprint
                    if restart:
                        v.update(completed_page=0, warnings=[])
                        self.store.clear_fragments(pid, vid)
                        with self.store.connection() as db:
                            db.execute("DELETE FROM entities WHERE kind='page' AND project_id=? AND json_extract(payload,'$.version_id')=?", (pid,vid))
                    with self.lock:
                        check_cancel()
                        v.update(processing_status='processing', processing_error=None, fingerprint=fingerprint, extraction_scope=EXTRACTION_SCOPE)
                        self.store.put('version', v)
                    for page, total, parts, warnings in pages(Path(v['view_path']), 1, self.s.ocr, check_cancel):
                        check_cancel()
                        prior = self.store.get('page', f'{vid}:{page}')
                        if not restart and prior and prior['status'] != 'error':
                            continue
                        fragments = []
                        from .models import Stamp
                        stamp = Stamp(stamp_status='failed').model_dump()
                        stage = 'GigaChat'
                        page_error = None
                        try:
                            stamp = analyze_stamp(self.provider, '\n'.join(p['text'] for p in parts))
                        except ProviderError:
                            warnings.append('Ошибка GigaChat: штамп не определён')
                            page_error = 'Некорректный результат анализа штампа'
                        for part in parts:
                            from .diagnostics import log
                            self.provider.diagnostic_context = f'job={job_id} document={vid} page={page}'
                            check_cancel()
                            try:
                                metadata = self.provider.metadata(part['text'])
                            except ProviderError:
                                metadata = {}
                                warnings.append('Метаданные не определены')
                            check_cancel()
                            try:
                                vector = self.provider.embed([part['text']])[0]
                            except ProviderError:
                                vector = None
                                warnings.append('Эмбеддинг не определён')
                            check_cancel()
                            fragments.append(dict(part, **{k: val for k, val in metadata.items() if k not in part},
                                id=uid(), project_id=pid, document_version_id=v['id'], pdf_page=page,
                                embedding=vector, embedding_model=self.s.embedding_model if vector else None))
                        # Refresh revision metadata in case it changed during extraction.
                        with self.lock:
                            check_cancel()
                            if not parts and any('Ошибка' in w or 'OCR' in w for w in warnings):
                                page_error = 'Не удалось прочитать область штампа'
                                stage = 'извлечение/OCR'
                            overview = dict(id=f'{vid}:{page}', project_id=pid, version_id=vid, pdf_page=page,
                                **stamp, status='error' if page_error else ('warning' if warnings or stamp['stamp_status'] != 'readable' else 'success'),
                                error=page_error, error_stage=stage if page_error else None, warnings=list(warnings),
                                evidence=[dict(bbox=p.get('bbox'), page_size=p.get('page_size'), rotation=p.get('rotation'), words=p.get('words',[]), lines=p['text'].splitlines(), method=p['extraction_method']) for p in parts])
                            if page_error:
                                from .diagnostics import log
                                log.warning('job=%s document=%s page=%s stage=%s reason=%s', job_id, vid, page, stage, page_error)
                                fragments = []
                            try:
                                self.store.page_fragments(pid, v['id'], page, fragments, overview)
                            except Exception:
                                overview.update(status='error', error_stage='сохранение', error='Ошибка сохранения страницы')
                                self.store.page_fragments(pid, v['id'], page, [], overview)
                            current = self.require('version', v['id'], pid)
                            v.update(document_family_id=current['document_family_id'], revision_date=current['revision_date'],
                                     revision_date_source=current['revision_date_source'], revision_label=current['revision_label'], is_active=current['is_active'])
                            v.update(completed_page=page, page_count=total)
                            v['warnings'] = [w for w in v['warnings'] if w['page'] != page]
                            v['warnings'].extend({'page': page, 'message': w} for w in warnings)
                            self.store.put('version', v)
                    page_records = [p for p in self.store.list('page', pid) if p['version_id'] == vid]
                    v['processing_status'] = 'partial' if v['warnings'] or any(p['status']=='error' for p in page_records) else 'completed'
                except ProcessingCancelled:
                    v.update(processing_status='cancelled', processing_error=None, cancel_requested=True)
                except Exception as exc:
                    v['processing_status'] = 'failed'
                    v['processing_error'] = str(exc) if isinstance(exc, (ProviderError, ExtractionError)) else 'Ошибка чтения документа. Проверьте формат и доступность файла.'
                finally:
                    self.provider.cancel_check = lambda: None
                with self.lock:
                    current = self.require('version', vid, pid)
                    if current.get('cancel_requested'):
                        v.update(processing_status='cancelled', processing_error=None, cancel_requested=True)
                        self.store.clear_fragments(pid, vid)
                    self.store.put('version', v)
                self.bump_index(pid)
                job['documents'].append({'version_id': v['id'], 'status': v['processing_status'], 'error': v['processing_error']})
                job['updated_at'] = now()
                self.store.put('job', job)
            states = [d['status'] for d in job['documents']]
            job['status'] = 'cancelled' if states and all(s == 'cancelled' for s in states) else ('completed_with_errors' if any(s in ('failed', 'partial', 'cancelled') for s in states) else 'completed')
        except Exception:
            job.update(status='failed', error='Внутренняя ошибка обработки. Повторите операцию.')
        finally:
            job['updated_at'] = now()
            self.store.put('job', job)

    def coverage(self, pid):
        versions = [v for v in self.store.list('version', pid) if v['is_active'] and not v.get('hidden')]
        available = [v for v in versions if v['processing_status'] in ('completed', 'partial') and v.get('extraction_scope') == EXTRACTION_SCOPE and not v.get('cancel_requested')]
        return available, {'documents_total': len(versions), 'documents_available': len(available),
                           'partial': not versions or any(v['processing_status'] != 'completed' for v in versions)}

    def select(self, pid, cid, repeat=False, refresh=False):
        with self.lock:
            cell = self.require('cell', cid, pid)
            project = self.require('project', pid)
            available, coverage = self.coverage(pid)
            if not available:
                raise DomainError('Нет обработанных документов. Запустите обработку и проверьте её результаты.')
            runs = [r for r in self.store.list('run', pid) if r['cell_id'] == cid]
            if not repeat:
                for r in reversed(runs):
                    if r.get('provider_signature') == self.provider_signature() and r['request_revision'] == cell['revision'] and r['index_version'] == project['index_version']:
                        if not refresh or r['status'] in ('queued', 'running'):
                            return dict(r, cached=r['status'] not in ('queued', 'running'))
            if cell['status'] != 'confirmed':
                cell['status'] = 'in_progress'
                self.store.put('cell', cell)
            rejected = set()
            if repeat:
                for r in runs:
                    rejected.update(r.get('rejected_fragment_ids', []))
                    rejected.update(r.get('checked_fragment_ids', []))
                    rejected.update(s['fragment_id'] for s in self.store.list('result', pid) if s['run_id'] == r['id'])
            elif runs:
                rejected.update(runs[-1].get('rejected_fragment_ids', []))
            run = dict(id=uid(), project_id=pid, cell_id=cid, request_revision=cell['revision'],
                       index_version=project['index_version'], rejected_fragment_ids=list(rejected), repeat=repeat,
                       status='queued', error=None, coverage=coverage, versions=[v['id'] for v in available],
                       processed_fragments=0, source_count=0, kind=None, clarifications_needed=[], provider_signature=self.provider_signature(), created_at=now(), updated_at=now(), demo=self.provider.is_demo)
            self.store.put('run', run)
            self.pool.submit(self.search, run['id'])
            return run

    def provider_signature(self):
        return '|'.join([self.s.provider, self.s.model, str(self.s.embeddings), self.s.embedding_model, str(self.provider.is_demo), EXTRACTION_SCOPE])

    def search(self, run_id):
        run = self.require('run', run_id)
        pid = run['project_id']
        try:
            run['status'] = 'running'
            self.store.put('run', run)
            cell = self.require('cell', run['cell_id'], pid)
            checklist = self.require('checklist', cell['checklist_id'], pid)
            work = next(w for w in checklist['works'] if w['id'] == cell['work_item_id'])
            context = {k: v for k, v in work.items() if k != 'cells'}
            history = [m for m in self.store.list('message', pid) if m['role'] == 'user' and m['cell_id'] == cell['id']]
            context.update(project_id=pid, column_key=cell['column_key'], clarifications='\n'.join(m['content'] for m in history)[-12000:])
            run['query'] = self.provider.query(context)
            query_vector = self.provider.embed([run['query']])[0]
            rejected = set(run['rejected_fragment_ids'])
            candidates = []
            query_tokens = tokens(run['query'])
            for fragment in self.store.fragments(pid, run['versions']):
                if fragment['id'] in rejected:
                    continue
                score = len(query_tokens & tokens(fragment['text']))
                for key in ('engineering_system','equipment','zone','room'):
                    if context.get(key):
                        score += 2 * len(tokens(str(context[key])) & tokens(fragment['text']))
                vector = fragment.get('embedding')
                if query_vector and vector and fragment.get('embedding_model')==self.s.embedding_model and len(vector)==len(query_vector):
                    denominator=math.sqrt(sum(x*x for x in vector)*sum(x*x for x in query_vector))
                    if denominator:
                        score += sum(x*y for x,y in zip(vector,query_vector))/denominator
                candidates.append((score,fragment))
            candidates.sort(key=lambda pair:pair[0], reverse=True)
            batch, size = [], 0
            import os
            max_count=max(1,int(os.getenv('AGENT_SEARCH_FRAGMENTS','12')))
            max_chars=max(2200,int(os.getenv('AGENT_SEARCH_CONTEXT_CHARS','12000')))
            for _,fragment in candidates:
                if batch and (len(batch)>=max_count or size+len(fragment['text'])>max_chars):
                    self.evaluate_batch(run, context, batch, query_vector)
                    if run['source_count']:
                        break
                    batch,size=[],0
                batch.append(fragment);size+=len(fragment['text'])
            else:
                if batch:
                    self.evaluate_batch(run, context, batch, query_vector)
            # Archive changes during a run invalidate its result for a new search.
            if self.require('project', pid)['index_version'] != run['index_version']:
                raise ProviderError('Документы изменились во время поиска. Выберите ячейку повторно.')
            results = [s for s in self.store.list('result', pid) if s['run_id'] == run_id]
            run['kind'] = ('exact_value' if any(s['value'] is not None for s in results) else 'sources_only') if results else ('no_new_sources' if run['repeat'] else ('needs_clarification' if run['clarifications_needed'] else 'not_found'))
            run['status'] = 'completed'
            messages = {'exact_value': 'Найдены явно указанные значения. Проверьте цитаты и применимость источников.',
                        'sources_only': 'Найдены источники для ручной проверки; подтверждённого значения нет.',
                        'no_new_sources': 'Новых подходящих источников не найдено.', 'not_found': 'Подходящих источников в обработанных документах не найдено.',
                        'needs_clarification': 'Уточните контекст: ' + ' '.join(run['clarifications_needed'][:3])}
            run['explanation'] = messages[run['kind']]
            if run['coverage']['partial']:
                run['explanation'] += ' Охват неполный: часть документов или страниц не обработана.'
            if run['demo']:
                run['explanation'] = 'ТЕСТОВЫЙ РЕЖИМ, без анализа GigaChat. ' + run['explanation']
            self.store.put('message', dict(id=uid(), project_id=pid, cell_id=cell['id'], work_item_id=work['id'],
                role='assistant', content=run['explanation'], run_id=run_id, created_at=now()))
        except Exception as exc:
            run.update(status='failed', kind=None, error=str(exc) if isinstance(exc, ProviderError) else 'Внутренняя ошибка поиска. Повторите поиск.')
        finally:
            run['updated_at'] = now()
            self.store.put('run', run)

    def evaluate_batch(self, run, context, batch, query_vector):
        # Lexical + optional semantic scores rank every batch, not a top-k cutoff.
        query_tokens = tokens(run['query'])
        def score(f):
            value = len(query_tokens & tokens(f['text'])) / max(1, len(query_tokens))
            vector = f.get('embedding')
            if query_vector and vector and f.get('embedding_model') == self.s.embedding_model and len(vector) == len(query_vector):
                denominator = math.sqrt(sum(x*x for x in vector) * sum(x*x for x in query_vector))
                if denominator:
                    value += sum(x*y for x, y in zip(vector, query_vector)) / denominator
            return value
        batch.sort(key=score, reverse=True)
        safe_batch = [{k: v for k, v in f.items() if k not in ('embedding', 'embedding_model')} for f in batch]
        allowed = {f['id']: f for f in batch}
        last_error = None
        validated = []
        for attempt in range(2):
            try:
                evaluation = self.provider.evaluate(dict(context, validation_feedback=last_error), safe_batch)
                validated = []
                seen = set()
                for match in evaluation.matches:
                    f = allowed.get(match.fragment_id)
                    if not f or match.fragment_id in seen:
                        raise ProviderError('Модель вернула неизвестную или повторную ссылку.')
                    seen.add(match.fragment_id)
                    quote = normalize(match.quote)
                    if quote not in normalize(f['text']):
                        raise ProviderError('Цитата модели не найдена в исходном фрагменте.')
                    if match.value is not None:
                        if not match.context_confirmed or match.relation != 'direct' or not match.value.strip() or normalize(match.value) not in quote:
                            raise ProviderError('Значение не подтверждено цитатой и контекстом.')
                        if match.unit and normalize(match.unit) not in quote:
                            raise ProviderError('Единица измерения не подтверждена цитатой.')
                    v = self.require('version', f['document_version_id'], run['project_id'])
                    if not v['is_active'] or not 1 <= f['pdf_page'] <= v['page_count']:
                        raise ProviderError('Источник изменился или содержит некорректную страницу.')
                    validated.append(dict(match.model_dump(), id=uid(), project_id=run['project_id'], run_id=run['id'],
                        document_version_id=v['id'], document_id=v['document_id'], filename=v['original_name'],
                        page=f['pdf_page'], sheet_number=f.get('sheet_number'), section=f.get('section'), table_label=f.get('table_label'),
                        extraction_method=f['extraction_method'], revision_unknown=v['revision_date'] is None,
                        url=f"{PREFIX}/projects/{run['project_id']}/document-versions/{v['id']}/content#page={f['pdf_page']}", score=score(f)))
                break
            except ProviderError as exc:
                last_error = str(exc)
                if attempt:
                    raise
        if evaluation.clarification and evaluation.clarification not in run['clarifications_needed']:
            run['clarifications_needed'].append(evaluation.clarification)
        for result in validated:
            self.store.put('result', result)
        run.setdefault('checked_fragment_ids', []).extend(f['id'] for f in batch)
        run['processed_fragments'] += len(batch)
        run['source_count'] += len(validated)
        run['updated_at'] = now()
        self.store.put('run', run)
