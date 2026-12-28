from fastapi.testclient import TestClient
import json
import pytest

import main


client = TestClient(main.app)


@pytest.fixture(autouse=True)
def reset_model_state():
    main.reset_model_pull_state()
    main.reset_embedding_model_pull_state()
    yield
    main.reset_model_pull_state()
    main.reset_embedding_model_pull_state()


def test_gemma_recommendations_have_labels_in_every_locale():
    for lang in main.LANGS:
        labels = json.loads((main.LOCALES_DIR / f"{lang}.json").read_text(encoding="utf-8"))
        for item in main.RECOMMENDED_MODEL_CATALOG[:2]:
            assert labels[item["summary_key"]].strip(), lang
            assert labels[item["profile_key"]].strip(), lang


def test_models_data_returns_installed_and_recommended(monkeypatch):
    monkeypatch.setattr(
        main,
        'fetch_ollama_model_inventory',
        lambda: [
            {
                'name': 'phi3:mini',
                'size': 123456789,
                'modified_at': '2026-03-08T09:00:00Z',
                'digest': 'sha256:abc',
                'details': {
                    'family': 'phi3',
                    'families': ['phi3'],
                    'parameter_size': '3.8B',
                    'quantization_level': 'Q4_K_M',
                    'format': 'gguf',
                },
            }
        ],
    )

    resp = client.get('/api/models/data')

    assert resp.status_code == 200
    payload = resp.json()
    assert payload['ok'] is True
    assert payload['installed'][0]['name'] == 'phi3:mini'
    recommended = {item['name']: item for item in payload['recommended']}
    assert list(recommended)[:2] == ['gemma4:12b-it-qat', 'gemma4:e4b-it-qat']
    assert set(recommended) == {
        'gemma4:12b-it-qat',
        'gemma4:e4b-it-qat',
        'qwen3.5:4b',
        'qwen3.5:9b',
        'gemma4:12b',
        'granite4.2:8b',
        'qwen3.8:27b',
        'qwen4:35b-a3b',
    }
    assert recommended['gemma4:12b-it-qat']['download_size'] == '7.2 GB'
    assert recommended['gemma4:e4b-it-qat']['download_size'] == '6.1 GB'
    assert recommended['qwen3.5:9b']['status'] == 'stable'
    assert recommended['qwen3.5:9b']['download_size'] == '6.6–7.6 GB'
    assert recommended['qwen3.8:27b']['status'] == 'experimental'
    assert recommended['qwen4:35b-a3b']['download_size'] == '37 GB'
    assert recommended['qwen4:35b-a3b']['status'] == 'experimental'
    assert recommended['granite4.2:8b']['language_note']
    assert payload['pull']['status'] == 'idle'


@pytest.mark.parametrize("requested,installed,selected", [
    ("fixture/model:1", False, "other:default"),
    ("fixture/model:1", True, "fixture/model:1"),
    ("fixture bad tag", True, "other:default"),
])
def test_web_model_preflight_matches_form_selection(monkeypatch, requested, installed, selected):
    from types import SimpleNamespace
    from scripts.web_response import WebResponseError, require_installed_model

    names = ["other:default"] + ([requested] if installed else [])
    monkeypatch.setattr(main, "fetch_ollama_model_inventory", lambda: [{"name": name} for name in names])
    response = client.get("/api/models/data", headers={"X-Request-ID": "web-eval-models-test"})
    assert response.status_code == 200 and response.headers["X-Request-ID"] == "web-eval-models-test"
    catalog = response.json()
    assert catalog["ok"] is True and catalog["default_model"] == "other:default"
    available = [row["name"] for row in catalog["installed"]]
    assert available == names
    assert main.server_runtime.service.model(requested, available, SimpleNamespace(custom_role=None)) == selected
    if selected == requested:
        require_installed_model(response.content, requested)
        with pytest.raises(WebResponseError, match="default model mismatch"):
            require_installed_model(response.content, requested, require_default=True)
    else:
        with pytest.raises(WebResponseError):
            require_installed_model(response.content, requested)


def test_embedding_catalog_includes_modern_candidates(monkeypatch):
    monkeypatch.setattr(main, 'is_embedding_model_available_locally', lambda _: False)

    recommended = {
        item['name']: item
        for item in main.get_recommended_embedding_models(lambda key: key)
    }

    assert 'Qwen/Qwen3-Embedding-0.6B' in recommended
    assert recommended['Qwen/Qwen3-Embedding-0.6B']['context_window'] == '32K'
    assert recommended['Qwen/Qwen3-Embedding-0.6B']['status'] == 'experimental'
    assert recommended['google/embeddinggemma-300m']['license_ack_required'] is True


def test_models_pull_endpoint_starts_job(monkeypatch):
    monkeypatch.setattr(
        main,
        'start_model_pull',
        lambda model_name: {'ok': True, 'message': 'pull_started', 'model': model_name},
    )
    monkeypatch.setattr(
        main,
        'build_model_manager_payload',
        lambda t_local: {
            'ok': True,
            'installed': [],
            'default_model': '',
            'recommended': [],
            'pull': {'active': True, 'model': 'qwen3:8b', 'status': 'starting', 'label': 'Preparing model download...'},
        },
    )

    resp = client.post('/api/models/pull', json={'model': 'qwen3:8b'})

    assert resp.status_code == 200
    payload = resp.json()
    assert payload['ok'] is True
    assert 'qwen3:8b' in payload['message']
    assert payload['pull']['active'] is True


def test_models_delete_endpoint_returns_success(monkeypatch):
    monkeypatch.setattr(
        main,
        'delete_ollama_model',
        lambda model_name: {'ok': True, 'message': 'model_deleted', 'model': model_name},
    )
    monkeypatch.setattr(
        main,
        'build_model_manager_payload',
        lambda t_local: {
            'ok': True,
            'installed': [],
            'default_model': '',
            'recommended': [],
            'pull': {'active': False, 'model': '', 'status': 'idle', 'label': 'No active download.'},
        },
    )

    resp = client.post('/api/models/delete', json={'model': 'phi3:mini'})

    assert resp.status_code == 200
    payload = resp.json()
    assert payload['ok'] is True
    assert 'phi3:mini' in payload['message']


def test_models_pull_endpoint_rejects_invalid_name(monkeypatch):
    monkeypatch.setattr(
        main,
        'build_model_manager_payload',
        lambda t_local: {
            'ok': True,
            'installed': [],
            'default_model': '',
            'recommended': [],
            'pull': {'active': False, 'model': '', 'status': 'idle', 'label': 'No active download.'},
        },
    )

    resp = client.post('/api/models/pull', json={'model': 'bad model name'})

    assert resp.status_code == 400
    payload = resp.json()
    assert payload['ok'] is False
    assert 'valid model name' in payload['message']


def test_models_pull_endpoint_translates_not_found_error(monkeypatch):
    monkeypatch.setattr(
        main,
        'start_model_pull',
        lambda model_name: {
            'ok': False,
            'message': 'pull model manifest: file does not exist',
            'model': model_name,
        },
    )
    monkeypatch.setattr(
        main,
        'build_model_manager_payload',
        lambda t_local: {
            'ok': True,
            'installed': [],
            'default_model': '',
            'recommended': [],
            'pull': {'active': False, 'model': 'google/translategemma-12b-it', 'status': 'error', 'label': 'Model download failed.'},
        },
    )

    resp = client.post('/api/models/pull', json={'model': 'google/translategemma-12b-it'})

    assert resp.status_code == 400
    payload = resp.json()
    assert payload['ok'] is False
    assert 'not found in the Ollama library' in payload['message']


def test_models_pull_status_translates_not_found_error():
    main.reset_model_pull_state()
    main.update_model_pull_state(
        active=False,
        model='google/translategemma-12b-it',
        status='error',
        error='pull model manifest: file does not exist',
    )

    resp = client.get('/api/models/pull_status')

    assert resp.status_code == 200
    payload = resp.json()
    assert payload['pull']['status'] == 'error'
    assert 'not found in the Ollama library' in payload['pull']['label']


def test_embedding_models_data_returns_available_and_recommended(monkeypatch):
    monkeypatch.setattr(
        main,
        'list_available_embedding_models',
        lambda: [{'name': 'BAAI/bge-m3', 'source': 'cache', 'path': ''}],
    )
    monkeypatch.setattr(
        main,
        'get_recommended_embedding_models',
        lambda t_local: [
            {'name': 'intfloat/multilingual-e5-large', 'summary': 'Baseline', 'available': True},
            {'name': 'Alibaba-NLP/gte-multilingual-base', 'summary': 'Alt', 'available': False},
        ],
    )

    resp = client.get('/api/embedding-models/data')

    assert resp.status_code == 200
    payload = resp.json()
    assert payload['ok'] is True
    assert payload['available'][0]['name'] == 'BAAI/bge-m3'
    assert payload['recommended'][0]['name'] == 'intfloat/multilingual-e5-large'
    assert payload['pull']['status'] == 'idle'


def test_embedding_models_pull_endpoint_starts_job(monkeypatch):
    monkeypatch.setattr(
        main,
        'start_embedding_model_pull',
        lambda model_name: {'ok': True, 'message': 'prepare_started', 'model': model_name},
    )
    monkeypatch.setattr(
        main,
        'build_embedding_model_manager_payload',
        lambda t_local: {
            'ok': True,
            'available': [],
            'current_model': 'intfloat/multilingual-e5-large',
            'default_model': 'intfloat/multilingual-e5-large',
            'recommended': [],
            'runtime': {'device': 'cuda'},
            'pull': {'active': True, 'model': 'Alibaba-NLP/gte-multilingual-base', 'status': 'starting', 'label': 'Preparing embedding model...'},
        },
    )

    resp = client.post('/api/embedding-models/pull', json={'embedding_model': 'Alibaba-NLP/gte-multilingual-base'})

    assert resp.status_code == 200
    payload = resp.json()
    assert payload['ok'] is True
    assert 'Alibaba-NLP/gte-multilingual-base' in payload['message']
    assert payload['pull']['active'] is True


def test_embedding_models_pull_endpoint_rejects_invalid_name(monkeypatch):
    monkeypatch.setattr(
        main,
        'build_embedding_model_manager_payload',
        lambda t_local: {
            'ok': True,
            'available': [],
            'current_model': 'intfloat/multilingual-e5-large',
            'default_model': 'intfloat/multilingual-e5-large',
            'recommended': [],
            'runtime': {'device': 'cpu'},
            'pull': {'active': False, 'model': '', 'status': 'idle', 'label': 'No active embedding model preparation.'},
        },
    )

    resp = client.post('/api/embedding-models/pull', json={'embedding_model': '   '})

    assert resp.status_code == 400
    payload = resp.json()
    assert payload['ok'] is False


def test_ollama_pull_worker_marks_error_from_stream_event(monkeypatch):
    class FakeResponse:
        status_code = 200

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

        def raise_for_status(self):
            return None

        def iter_lines(self):
            yield b'{"status":"pulling manifest"}'
            yield b'{"error":"pull model manifest: file does not exist"}'

    monkeypatch.setattr(main.model_backend.http, 'post', lambda *args, **kwargs: FakeResponse())

    main.reset_model_pull_state()
    main._pull_model_worker('google/translategemma-12b-it')

    state = main.get_model_pull_state()
    assert state['status'] == 'error'
    assert 'file does not exist' in state['error']
