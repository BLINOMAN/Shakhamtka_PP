import json
import re
import ssl
import time
import threading
from pathlib import Path
from uuid import uuid4
import httpx
from .models import Evaluation, Metadata

PROMPTS = Path(__file__).parent / 'prompts'


class ProviderError(RuntimeError):
    pass


def prompt(name):
    return (PROMPTS / (name + '.txt')).read_text(encoding='utf-8')


def tokens(text):
    aliases = {'гвс': 'горяч', 'хвс': 'холод', 'отопление': 'отопл', 'температура': 'темпер'}
    return {aliases.get(t, t[:6]) for t in re.findall(r'[а-яёa-z0-9]+', text.lower()) if len(t) > 2}


class DemoProvider:
    """Deterministic lexical preview, never claims exact engineering values."""
    is_demo = True

    def close(self):
        pass

    def metadata(self, text):
        return Metadata().model_dump()

    def query(self, context):
        return ' '.join(str(context.get(k) or '') for k in ['engineering_system', 'equipment', 'zone', 'parameter_label', 'original_work_name', 'column_key'])

    def evaluate(self, context, fragments):
        query = tokens(self.query(context) + ' ' + context.get('clarifications', ''))
        matches = []
        for f in fragments:
            if query & tokens(f['text']):
                matches.append(dict(fragment_id=f['id'], quote=f['text'][:700], relation='manual_review',
                                    context_confirmed=False, value=None, unit=None,
                                    explanation='ТЕСТОВЫЙ РЕЖИМ: совпадение слов, применимость не проверена моделью.'))
        return Evaluation(matches=matches)

    def embed(self, texts):
        return [None for _ in texts]


class GigaChatProvider:
    is_demo = False

    def __init__(self, settings):
        self.s = settings
        self.client = httpx.Client(verify=ssl.create_default_context(cafile=settings.ca_bundle), timeout=settings.timeout)
        self.lock = threading.Lock()
        self.token = ''
        self.expires = 0

    def close(self):
        self.client.close()

    def access_token(self):
        with self.lock:
            if self.token and time.time() < self.expires - 60:
                return self.token
            if not self.s.credentials:
                raise ProviderError('Ключ GigaChat не настроен. Укажите GIGACHAT_CREDENTIALS в .env приложения.')
            try:
                response = self.client.post(self.s.auth_url, headers={
                    'Authorization': 'Basic ' + self.s.credentials, 'RqUID': str(uuid4())}, data={'scope': self.s.scope})
                response.raise_for_status()
                data = response.json()
                self.token = data['access_token']
                self.expires = float(data['expires_at']) / 1000
                return self.token
            except (httpx.HTTPError, KeyError, ValueError) as exc:
                raise ProviderError('Ошибка авторизации GigaChat. Проверьте ключ, scope и доверенные сертификаты.') from exc

    def post(self, endpoint, body):
        for attempt in range(self.s.retries + 1):
            try:
                r = self.client.post(self.s.base_url + '/' + endpoint, json=body,
                                     headers={'Authorization': 'Bearer ' + self.access_token()})
                if r.status_code == 401:
                    self.expires = 0
                if r.status_code in (401, 429, 502, 503, 504) and attempt < self.s.retries:
                    time.sleep(min(2 ** attempt, 4))
                    continue
                r.raise_for_status()
                return r.json()
            except httpx.HTTPStatusError as exc:
                raise ProviderError(f'GigaChat вернул HTTP {exc.response.status_code}; проверьте доступ к модели и квоты.') from exc
            except (httpx.HTTPError, ValueError) as exc:
                if attempt == self.s.retries:
                    raise ProviderError('Ошибка соединения или формата ответа GigaChat.') from exc
                time.sleep(min(2 ** attempt, 4))
        raise ProviderError('Не удалось выполнить запрос GigaChat.')

    def structured(self, instruction, payload, schema):
        for attempt in range(2):
            data = self.post('chat/completions', {'model': self.s.model, 'temperature': 0,
                'max_tokens': 6000, 'messages': [
                    {'role': 'system', 'content': instruction},
                    {'role': 'user', 'content': json.dumps({'data': payload, 'output_schema': schema,
                         'retry': 'Исправь формат JSON по схеме.' if attempt else ''}, ensure_ascii=False)}]})
            try:
                raw = data['choices'][0]['message']['content'].strip()
                if raw.startswith('```'):
                    raw = raw.split('\n', 1)[1].rsplit('```', 1)[0]
                obj = json.loads(raw)
                if not isinstance(obj, dict):
                    raise ValueError()
                return obj
            except (KeyError, IndexError, TypeError, ValueError):
                if attempt:
                    raise ProviderError('Модель вернула невалидный JSON.')

    def metadata(self, text):
        obj = self.structured(prompt('metadata'), {'text': text}, Metadata.model_json_schema())
        try:
            metadata = Metadata.model_validate(obj).model_dump()
        except ValueError as exc:
            raise ProviderError('Некорректная схема метаданных GigaChat.') from exc
        # Labels cannot create facts absent from the original fragment.
        for key, value in metadata.items():
            if isinstance(value, list):
                metadata[key] = [v for v in value if v in text]
            elif value and value not in text:
                metadata[key] = None
        return metadata

    def query(self, context):
        obj = self.structured(prompt('query'), context, {'type': 'object', 'required': ['query'], 'properties': {'query': {'type': 'string'}}})
        if not isinstance(obj.get('query'), str) or not obj['query'].strip():
            raise ProviderError('Некорректный поисковый запрос модели.')
        return obj['query'][:3000]

    def evaluate(self, context, fragments):
        obj = self.structured(prompt('system'), {'context': context, 'fragments': fragments}, Evaluation.model_json_schema())
        try:
            return Evaluation.model_validate(obj)
        except ValueError as exc:
            raise ProviderError('Невалидная схема результатов GigaChat.') from exc

    def embed(self, texts):
        if not self.s.embeddings:
            return [None for _ in texts]
        data = self.post('embeddings', {'model': self.s.embedding_model, 'input': texts})
        try:
            items = sorted(data['data'], key=lambda x: x['index'])
            if [x['index'] for x in items] != list(range(len(texts))):
                raise ValueError()
            vectors = [x['embedding'] for x in items]
            if not all(v and all(isinstance(n, (float, int)) for n in v) for v in vectors):
                raise ValueError()
            return vectors
        except (KeyError, TypeError, ValueError) as exc:
            raise ProviderError('Невалидные эмбеддинги GigaChat.') from exc
