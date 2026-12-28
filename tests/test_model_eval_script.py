from pathlib import Path
import importlib.util
import subprocess
import sys

import pytest


ROOT_DIR = Path(__file__).resolve().parent.parent
SCRIPT_PATH = ROOT_DIR / "scripts" / "model_eval.py"
SPEC = importlib.util.spec_from_file_location("localrag_model_eval", SCRIPT_PATH)
assert SPEC is not None and SPEC.loader is not None
model_eval = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(model_eval)


class FakeResponse:
    def __init__(self, text: str):
        self.text = text

    def raise_for_status(self) -> None:
        return None


class FakeSession:
    def __init__(self, text: str):
        self._response = FakeResponse(text)

    def post(self, *_args, **kwargs):
        self.payload = kwargs["data"]
        return self._response


def test_normalize_text_collapses_initial_spacing():
    assert model_eval.normalize_text("А. И. Маркушевич") == model_eval.normalize_text(
        "А.И.Маркушевич"
    )


def test_evaluate_case_accepts_expected_sources_list():
    html = """
    <textarea id="answer">Правильное мышление необходимо в труде и в быту.</textarea>
    <pre>[source: Логика. Учебник для средней школы. (С.Н. Виноградов. 1954 год).pdf | page 3 | lines 1-12]</pre>
    """
    session = FakeSession(html)
    case = {
        "id": "RAG-011",
        "question": "Где, согласно учебнику логики, необходимо правильное мышление?",
        "expected_contains": ["в труде", "в быту"],
        "expected_sources": [
            "Логика С.Н. Виноградов. 1954 год) - crop.pdf",
            "Логика. Учебник для средней школы. (С.Н. Виноградов. 1954 год).pdf",
        ],
    }

    result = model_eval.evaluate_case(
        session,
        "http://127.0.0.1:7860",
        "qwen3.5:9b",
        case,
        topk=6,
        role="archivist",
        answer_language="ru",
        timeout=30,
    )

    assert session.payload.get("require_selected_model") == "1"
    assert result["source_hit"] is True
    assert result["pass_strict"] is True


def run_isolated_eval(code, tmp_path, *, block_web=True):
    blocked = {
        "app", "backend", "main", "localrag_backend", "torch", "tensorflow",
        "transformers", "sentence_transformers", "faiss", "ollama",
    }
    if block_web:
        blocked.update({"fastapi", "starlette"})
    bootstrap = f"""
import importlib.abc
import importlib.util
import sys
from pathlib import Path

blocked = {sorted(blocked)!r}
attempted = []
class BlockAppImports(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if fullname.split('.')[0] in blocked:
            attempted.append(fullname)
            raise ModuleNotFoundError('Blocked optional dependency: ' + fullname, name=fullname)

assert not any(name.split('.')[0] in blocked for name in sys.modules)
sys.meta_path.insert(0, BlockAppImports())
script = Path({str(SCRIPT_PATH)!r})
spec = importlib.util.spec_from_file_location('isolated_model_eval', script)
evaluator = importlib.util.module_from_spec(spec)
spec.loader.exec_module(evaluator)
assert attempted == [], attempted
"""
    result = subprocess.run(
        [sys.executable, "-B", "-c", bootstrap + code],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_import_and_help_without_app_dependencies(tmp_path):
    run_isolated_eval("""
import runpy
sys.argv = [str(script), '--help']
try:
    runpy.run_path(str(script), run_name='__main__')
except SystemExit as exc:
    assert exc.code == 0
else:
    raise AssertionError('help did not exit')
assert attempted == [], attempted
assert not any(name.split('.')[0] in blocked for name in sys.modules)
""", tmp_path)


def test_http_transport_without_app_dependencies(tmp_path):
    run_isolated_eval("""
import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import parse_qs

seen = []
class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass
    def do_GET(self):
        assert self.path == '/api/health'
        seen.append(('GET', self.path))
        body = json.dumps({'ok': True, 'index': {
            'ready': True, 'status': 'ready_loaded', 'documents': 1,
        }}).encode()
        self.send_response(200)
        self.end_headers()
        self.wfile.write(body)
    def do_POST(self):
        assert self.path == '/api/ask'
        form = parse_qs(self.rfile.read(int(self.headers['Content-Length'])).decode())
        assert form['model'] == ['fixture-model']
        assert form['question'] == ['fixture question']
        assert form['debug_mode'] == ['1']
        seen.append(('POST', self.path))
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b'<textarea id="answer">fixture answer</textarea><pre>fixture.txt</pre>')

seed = Path('seed.json')
output = Path('report.json')
seed.write_text(json.dumps([{'id': 'fixture', 'question': 'fixture question',
    'expected_contains': ['fixture answer'], 'expected_source': 'fixture.txt'}]), encoding='utf-8')
server = HTTPServer(('127.0.0.1', 0), Handler)
worker = threading.Thread(target=server.serve_forever, daemon=True)
worker.start()
try:
    sys.argv = [str(script), '--legacy-diagnostic', '--mode', 'http', '--base-url',
        'http://127.0.0.1:' + str(server.server_port), '--models', 'fixture-model',
        '--seed-file', str(seed), '--output', str(output), '--startup-wait-timeout', '2']
    assert evaluator.main() == 0
finally:
    server.shutdown()
    worker.join(timeout=5)
    server.server_close()
report = json.loads(output.read_text(encoding='utf-8'))
assert report['mode'] == 'http'
row = report['models']['fixture-model']['cases'][0]
assert row['answer'] == 'fixture answer'
assert row['pass_strict'] is True and row['source_hit'] is True
assert seen == [('GET', '/api/health'), ('POST', '/api/ask')], seen
assert attempted == [], attempted
assert not any(name.split('.')[0] in blocked for name in sys.modules)
""", tmp_path)


def test_missing_fastapi_only_fails_on_inprocess_selection(tmp_path):
    run_isolated_eval("""
from argparse import Namespace
import os
before_path = list(sys.path)
before_env = dict(os.environ)
try:
    evaluator.load_inprocess_session(Namespace())
except ModuleNotFoundError as exc:
    assert exc.name == 'fastapi', exc
else:
    raise AssertionError('missing inprocess dependency was ignored')
assert attempted == ['fastapi'], attempted
assert sys.path == before_path
assert dict(os.environ) == before_env
""", tmp_path)


@pytest.mark.skipif(
    any(importlib.util.find_spec(name) is None for name in ("fastapi", "starlette", "httpx")),
    reason="inprocess TestClient dependencies are not installed",
)
def test_inprocess_lazy_import_with_real_testclient_and_fixture_app(tmp_path):
    run_isolated_eval("""
from argparse import Namespace
from importlib.machinery import ModuleSpec
from fastapi import FastAPI
from fastapi.responses import HTMLResponse

fixture_app = FastAPI()
@fixture_app.get('/api/health')
def health():
    return {'ok': True}
@fixture_app.post('/api/ask', response_class=HTMLResponse)
def ask():
    return '<textarea id="answer">fixture answer</textarea><pre>fixture.txt</pre>'

class FixtureLoader:
    def create_module(self, spec):
        return None
    def exec_module(self, module):
        module.app = fixture_app
        module.load_persisted_index = lambda: True
        module.rebuild_index = lambda: (_ for _ in ()).throw(AssertionError('unexpected rebuild'))
        module.get_index_status_meta = lambda: ('ready_loaded', {})
        module.get_indexed_file_count = lambda: 1
        module.get_docs_path_display = lambda: 'fixture-docs'

original_spec = evaluator.importlib.util.spec_from_file_location
loaded = []
def fixture_spec(name, location, *args, **kwargs):
    if name == 'localrag_eval_main':
        assert Path(location) == script.parent.parent / 'main.py'
        loaded.append(name)
        return ModuleSpec(name, FixtureLoader())
    return original_spec(name, location, *args, **kwargs)
evaluator.importlib.util.spec_from_file_location = fixture_spec
args = Namespace(docs_path='', host_docs_path='', ollama_base_url='', min_documents=1)
session, health_payload = evaluator.load_inprocess_session(args)
try:
    assert loaded == ['localrag_eval_main']
    assert health_payload['mode'] == 'inprocess'
    assert health_payload['index']['ready'] is True
    assert session.get('http://fixture/api/health').json() == {'ok': True}
    row = evaluator.evaluate_case(session, 'http://fixture', 'fixture-model',
        {'id': 'fixture', 'question': 'fixture question',
         'expected_contains': ['fixture answer'], 'expected_source': 'fixture.txt'},
        topk=6, role='archivist', answer_language='ru', timeout=2)
    assert row['pass_strict'] is True and row['source_hit'] is True
finally:
    session._client.close()
assert attempted == [], attempted
assert not any(name.split('.')[0] in blocked for name in sys.modules)
""", tmp_path, block_web=False)
