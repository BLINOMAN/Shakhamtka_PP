import hashlib
import json
import math
import re
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from .store import Store, uid, now
from .provider import DemoProvider, GigaChatProvider, ProviderError, tokens
from .extraction import pages, convert_docx, ExtractionError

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
            cell.update(value=value, status='in_progress', confirmed_at=None, revision=cell['revision']+1)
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
                     warnings=[], view_path=str(path) if extension == '.pdf' else None, created_at=now())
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

    def start_processing(self, pid, force=False):
        self.require('project', pid)
        with self.lock:
            if any(j['status'] in ('queued', 'running') for j in self.store.list('job', pid)):
                raise DomainError('Обработка проекта уже выполняется.')
            versions = [v for v in self.store.list('version', pid) if v['is_active']]
            if not versions:
                raise DomainError('Загрузите технические документы.')
            job = dict(id=uid(), project_id=pid, status='queued', error=None, documents=[], created_at=now(), updated_at=now())
            self.store.put('job', job)
            self.pool.submit(self.process, job['id'], force)
            return job

    def process(self, job_id, force):
        job = self.require('job', job_id)
        pid = job['project_id']
        job.update(status='running', updated_at=now())
        self.store.put('job', job)
        fingerprint = hashlib.sha256(json.dumps([self.s.provider, self.s.model, self.s.ocr, self.s.embeddings, self.s.embedding_model, 'pipeline-v1']).encode()).hexdigest()
        try:
            for initial in self.store.list('version', pid):
                if not initial['is_active']:
                    continue
                v = initial
                if not force and v.get('fingerprint') == fingerprint and v['processing_status'] == 'completed':
                    job['documents'].append({'version_id': v['id'], 'status': 'unchanged'})
                    self.store.put('job', job)
                    continue
                try:
                    source = Path(v['storage_path'])
                    if source.suffix.lower() == '.docx' and not v['view_path']:
                        v['view_path'] = str(convert_docx(source, self.s.data_dir / 'rendered' / v['id']))
                    restart = force or v.get('fingerprint') != fingerprint or v['processing_status'] == 'partial'
                    if restart:
                        v.update(completed_page=0, warnings=[])
                    v.update(processing_status='processing', processing_error=None, fingerprint=fingerprint)
                    self.store.put('version', v)
                    for page, total, parts, warnings in pages(Path(v['view_path']), v['completed_page'] + 1, self.s.ocr):
                        fragments = []
                        for part in parts:
                            metadata = self.provider.metadata(part['text'])
                            vector = self.provider.embed([part['text']])[0]
                            fragments.append(dict(part, **{k: val for k, val in metadata.items() if k not in part},
                                id=uid(), project_id=pid, document_version_id=v['id'], pdf_page=page,
                                embedding=vector, embedding_model=self.s.embedding_model if vector else None))
                        self.store.page_fragments(pid, v['id'], page, fragments)
                        # Refresh revision metadata in case it changed during extraction.
                        with self.lock:
                            current = self.require('version', v['id'], pid)
                            v.update(document_family_id=current['document_family_id'], revision_date=current['revision_date'],
                                     revision_date_source=current['revision_date_source'], revision_label=current['revision_label'], is_active=current['is_active'])
                            v.update(completed_page=page, page_count=total)
                            v['warnings'].extend({'page': page, 'message': w} for w in warnings)
                            self.store.put('version', v)
                    v['processing_status'] = 'partial' if v['warnings'] else 'completed'
                except Exception as exc:
                    v['processing_status'] = 'failed'
                    v['processing_error'] = str(exc) if isinstance(exc, (ProviderError, ExtractionError)) else 'Ошибка чтения документа. Проверьте формат и доступность файла.'
                self.store.put('version', v)
                self.bump_index(pid)
                job['documents'].append({'version_id': v['id'], 'status': v['processing_status'], 'error': v['processing_error']})
                job['updated_at'] = now()
                self.store.put('job', job)
            job['status'] = 'completed_with_errors' if any(d['status'] in ('failed', 'partial') for d in job['documents']) else 'completed'
        except Exception:
            job.update(status='failed', error='Внутренняя ошибка обработки. Повторите операцию.')
        finally:
            job['updated_at'] = now()
            self.store.put('job', job)

    def coverage(self, pid):
        versions = [v for v in self.store.list('version', pid) if v['is_active']]
        available = [v for v in versions if v['processing_status'] in ('completed', 'partial')]
        return available, {'documents_total': len(versions), 'documents_available': len(available),
                           'partial': not versions or any(v['processing_status'] != 'completed' for v in versions)}

    def select(self, pid, cid, repeat=False):
        with self.lock:
            cell = self.require('cell', cid, pid)
            project = self.require('project', pid)
            available, coverage = self.coverage(pid)
            if not available:
                raise DomainError('Нет обработанных документов. Запустите обработку и проверьте её результаты.')
            runs = [r for r in self.store.list('run', pid) if r['cell_id'] == cid]
            if not repeat:
                for r in reversed(runs):
                    if r.get('provider_signature') == self.provider_signature() and r['request_revision'] == cell['revision'] and r['index_version'] == project['index_version'] and r['status'] in ('queued', 'running', 'completed'):
                        return r
            if cell['status'] != 'confirmed':
                cell['status'] = 'in_progress'
                self.store.put('cell', cell)
            rejected = set()
            if repeat:
                for r in runs:
                    rejected.update(r.get('rejected_fragment_ids', []))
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
        return '|'.join([self.s.provider, self.s.model, str(self.s.embeddings), self.s.embedding_model, str(self.provider.is_demo)])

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
            batch, batch_size = [], 0
            for fragment in self.store.fragments(pid, run['versions']):
                if fragment['id'] in rejected:
                    continue
                if batch and batch_size + len(fragment['text']) > 12000:
                    self.evaluate_batch(run, context, batch, query_vector)
                    batch, batch_size = [], 0
                batch.append(fragment)
                batch_size += len(fragment['text'])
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
        run['processed_fragments'] += len(batch)
        run['source_count'] += len(validated)
        run['updated_at'] = now()
        self.store.put('run', run)
