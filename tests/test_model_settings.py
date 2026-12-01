import pytest
from fastapi.testclient import TestClient
from checklist_agent.api import create_app, PREFIX
from checklist_agent.config import Settings
from checklist_agent.provider import GigaChatProvider


def settings(path):
    return Settings(data_dir=path, provider='demo', model='GigaChat-3-Ultra', api_key='')


def test_model_persisted_and_cache_invalidated(tmp_path):
    app = create_app(settings(tmp_path))
    with TestClient(app) as client:
        service = app.state.service
        old_signature = service.provider_signature()
        old_fingerprint = service.processing_fingerprint()
        response = client.patch(PREFIX+'/settings/model', json={'model': 'GigaChat-2'})
        assert response.status_code == 200
        assert response.json()['model'] == 'GigaChat-2'
        assert service.provider_signature() != old_signature
        assert service.processing_fingerprint() != old_fingerprint
        assert 'credentials' not in response.json()
    with TestClient(create_app(settings(tmp_path))) as client:
        assert client.get(PREFIX+'/settings').json()['model'] == 'GigaChat-2'


@pytest.mark.parametrize('kind,status', [('job','queued'),('job','running'),('run','queued'),('run','running')])
def test_busy_model_change_rejected(tmp_path, kind, status):
    app = create_app(settings(tmp_path))
    with TestClient(app) as client:
        app.state.service.store.put(kind, dict(id='busy', status=status))
        assert client.patch(PREFIX+'/settings/model', json={'model':'GigaChat-2-Pro'}).status_code == 409
        assert app.state.service.s.model == 'GigaChat-3-Ultra'
        app.state.service.store.put(kind, dict(id='busy', status='completed'))
        assert client.patch(PREFIX+'/settings/model', json={'model':'GigaChat-2-Pro'}).status_code == 200


@pytest.mark.parametrize('model', ['', 'https://example.com', 'Embeddings', 'GigaChat\nsecret', 'GigaChat'+ 'a'*128])
def test_invalid_model(tmp_path, model):
    with TestClient(create_app(settings(tmp_path))) as client:
        assert client.patch(PREFIX+'/settings/model', json={'model':model}).status_code == 422


def test_provider_uses_changed_model(tmp_path):
    from checklist_agent.models import Evaluation
    config = settings(tmp_path)
    provider = GigaChatProvider(config)
    bodies = []
    def post(endpoint, body):
        bodies.append(body)
        return {'choices':[{'message':{'content':'{"matches":[]}'}}]}
    provider.post = post
    try:
        provider.structured('test', {}, Evaluation.model_json_schema())
        config.model = 'GigaChat-2-Pro'
        provider.structured('test', {}, Evaluation.model_json_schema())
        assert [body['model'] for body in bodies] == ['GigaChat-3-Ultra', 'GigaChat-2-Pro']
    finally:
        provider.close()
