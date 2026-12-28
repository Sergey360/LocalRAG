"""Model API tests with a loopback provider, temporary files and synthetic tokens only."""
import asyncio
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import importlib.util
import json
from pathlib import Path
import sys
import threading
from types import SimpleNamespace

from fastapi.testclient import TestClient
import pytest

import main
from localrag.adapters.model_api import AnswerAPI, EmbeddingAPI
from localrag.domain.errors import ServiceError
from localrag.runtime.settings import ModelAPI, ServerSettings


ANSWER = "team/Small-v2"
SEARCH = "team/search-v1"
QUESTION = "Where should I take the package?"
ANSWER_TEXT = "Take the package to loading bay 41."


@pytest.mark.parametrize("selected", [None, "gemma4:e4b-it-qat", "qwen4:35b-a3b", "qwen3.5:9b"])
def test_local_answer_model_and_implicit_allowlist(monkeypatch, selected):
    for key in ("LLM_MODEL", "MODEL_NAME", "OLLAMA_MODEL"):
        monkeypatch.delenv(key, raising=False)
    if selected:
        monkeypatch.setenv("LLM_MODEL", selected)
    settings = ServerSettings.from_env()
    assert settings.default_model == (selected or "gemma4:12b-it-qat")
    assert settings.allowed_models == (settings.default_model,)


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    for role in ("ANSWER", "EMBEDDING"):
        for suffix in ("BASE_URL", "KEY"):
            monkeypatch.delenv(f"LOCALRAG_{role}_API_{suffix}", raising=False)
    for name in ("LOCALRAG_ALLOWED_MODELS", "LOCALRAG_MODEL_CHANGES_ENABLED", "LOCALRAG_AUTH_ENABLED"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("LLM_MODEL", ANSWER)
    monkeypatch.setenv("EMBED_MODEL", SEARCH)


def test_api_is_explicit_and_credentials_are_role_specific(monkeypatch):
    settings = ServerSettings.from_env()
    assert settings.answer_api is settings.embedding_api is None and settings.model_changes_enabled
    monkeypatch.setenv("LOCALRAG_EMBEDDING_API_BASE_URL", "http://host.docker.internal:1234/v1/")
    search_only = ServerSettings.from_env()
    assert search_only.answer_api is None and search_only.model_changes_enabled
    assert search_only.embedding_api.host == "host.docker.internal:1234"
    assert search_only.embedding_api.base_url.endswith("/v1") and not search_only.embedding_api.key
    monkeypatch.setenv("LOCALRAG_ANSWER_API_BASE_URL", "https://answer.invalid/private/v1")
    monkeypatch.setenv("LOCALRAG_ANSWER_API_KEY", "fixture-chat-token")
    monkeypatch.setenv("LOCALRAG_EMBEDDING_API_KEY", "fixture-search-token")
    settings = ServerSettings.from_env()
    assert not settings.model_changes_enabled
    assert settings.answer_api.host == "answer.invalid" and settings.answer_api.key == "fixture-chat-token"
    assert settings.embedding_api.key == "fixture-search-token"
    diagnostic = repr((settings, settings.answer_api, settings.embedding_api))
    assert "token" not in diagnostic and "private" not in diagnostic


@pytest.mark.parametrize(("url", "token", "model"), [
    ("", "PRIVATE_KEY", ANSWER),
    ("ftp://invalid", "", ANSWER),
    ("https://user:PRIVATE_KEY@invalid/v1", "", ANSWER),
    ("https://example.test?token=PRIVATE_KEY", "", ANSWER),
    ("https://example.test:99999/v1", "", ANSWER),
    ("http://example.test/v1", "PRIVATE_KEY\nheader", ANSWER),
    ("http://example.test/v1", "PRIVATE_KEY", ""),
])
def test_bad_api_configuration_fails_safely(monkeypatch, url, token, model):
    monkeypatch.setenv("LOCALRAG_ANSWER_API_BASE_URL", url)
    monkeypatch.setenv("LOCALRAG_ANSWER_API_KEY", token)
    monkeypatch.setenv("LLM_MODEL", model)
    with pytest.raises(ValueError) as error:
        ServerSettings.from_env()
    assert "PRIVATE_KEY" not in str(error.value)


@pytest.fixture
def provider():
    """Behave like two separate service paths. Record only synthetic test data."""
    state = SimpleNamespace(calls=[], responses={})

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            raw = self.rfile.read(int(self.headers.get("Content-Length", 0)))
            body = json.loads(raw) if raw else {}
            state.calls.append((self.path, self.headers.get("Authorization"), body))
            if self.path in state.responses:
                status, result = state.responses[self.path]
            elif self.path == "/chat/v1/models":
                status, result = 200, {"data": [{"id": name} for name in
                                     (ANSWER, "other-team/model", "Unlisted", "invalid name", ANSWER)]}
            elif self.path == "/chat/v1/chat/completions":
                status, result = 200, {"choices": [{"finish_reason": "stop",
                                                    "message": {"role": "assistant", "content": ANSWER_TEXT}}]}
            elif self.path == "/search/v1/embeddings":
                status, result = 200, {"data": [
                    {"index": i, "embedding": [3.0, 4.0, float(i)]}
                    for i in reversed(range(len(body["input"])))
                ]}
            elif self.path == "/ollama/api/tags":
                status, result = 200, {"models": [{"name": ANSWER}]}
            elif self.path == "/ollama/api/generate":
                status, result = 200, {"model": ANSWER, "done": True, "response": ANSWER_TEXT}
            else:
                status, result = 404, {"error": "Unsupported path"}
            data = json.dumps(result).encode()
            self.send_response(status)
            if status == 307:
                self.send_header("Location", "/redirect-target")
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        do_POST = do_GET

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as http:
        state.base = f"http://127.0.0.1:{http.server_port}"
        worker = threading.Thread(target=http.serve_forever, kwargs={"poll_interval": 0.02})
        worker.start()
        try:
            yield state
        finally:
            http.shutdown()
            worker.join()


def test_catalogue_and_chat_protocol(provider):
    client = AnswerAPI(ModelAPI(provider.base + "/chat/v1", "fixture-chat-token"))
    assert [row["name"] for row in client.inventory()] == [ANSWER, "other-team/model", "Unlisted"]
    assert client.model_key(ANSWER) != client.model_key(ANSWER.lower())
    assert client.model_key(ANSWER) != client.model_key(ANSWER + ":latest")
    assert client.generate(ANSWER, "Question and context") == ANSWER_TEXT
    assert provider.calls == [
        ("/chat/v1/models", "Bearer fixture-chat-token", {}),
        ("/chat/v1/chat/completions", "Bearer fixture-chat-token", {
            "model": ANSWER, "stream": False, "messages": [{"role": "user", "content": "Question and context"}],
        }),
    ]


@pytest.mark.parametrize(("status", "data"), [
    (401, {"error": {"message": "PRIVATE_DETAILS"}}),
    (307, {"error": "PRIVATE_DETAILS"}),
    (200, {"choices": [{"finish_reason": "length", "message": {"content": "PRIVATE_DETAILS"}}]}),
    (200, {"choices": [{"finish_reason": "stop", "message": {"refusal": "PRIVATE_DETAILS"}}]}),
])
def test_failure_never_redirects_or_returns_provider_diagnostics(provider, status, data, caplog):
    client = AnswerAPI(ModelAPI(provider.base + "/chat/v1", "fixture-chat-token"))
    provider.responses["/chat/v1/chat/completions"] = status, data
    with pytest.raises(ServiceError) as failure:
        client.generate(ANSWER, "PRIVATE_QUESTION")
    assert failure.value.status == 503 and failure.value.code == "dependency_unavailable"
    assert len(provider.calls) == 1
    for secret in ("PRIVATE_", "fixture-chat-token"):
        assert secret not in str(failure.value) + caplog.text


def test_embeddings_keep_input_order_across_batches(provider):
    client = EmbeddingAPI(ModelAPI(provider.base + "/search/v1"), SEARCH)
    texts = [f"sample {i}" for i in range(33)]
    vectors = client.embed_documents(texts)
    assert len(vectors) == len(texts)
    assert vectors[0] == vectors[32] == client.embed_query("query") == [0.6, 0.8, 0.0]
    assert vectors[12] == pytest.approx([3/13, 4/13, 12/13])
    assert provider.calls == [
        ("/search/v1/embeddings", None, {"model": SEARCH, "encoding_format": "float", "input": values})
        for values in (texts[:32], texts[32:], ["query"])
    ]


@pytest.mark.parametrize("data", [
    [],
    [{"index": 0, "embedding": [1]}, {"index": 0, "embedding": [2]}],
    [{"index": 0, "embedding": [1]}, {"index": 1, "embedding": [2, 3]}],
    [{"index": 0, "embedding": [1]}, {"index": 1, "embedding": [0]}],
    [{"index": 0, "embedding": [1]}, {"index": 1, "embedding": [True]}],
    [{"index": 0, "embedding": [1]}, {"index": 1, "embedding": [float("inf")]}],
])
def test_incompatible_embeddings_are_rejected(provider, data):
    client = EmbeddingAPI(ModelAPI(provider.base + "/search/v1"), SEARCH)
    provider.responses["/search/v1/embeddings"] = 200, {"data": data}
    with pytest.raises(ServiceError):
        client.embed_documents(["one", "two"])
    assert client.dimension is None


@pytest.fixture
def application(tmp_path, monkeypatch, provider):
    """Load each configuration as a new process would, with isolated module state."""
    from contextlib import contextmanager
    from langchain_core.embeddings import Embeddings

    class LocalSearch(Embeddings):
        def embed_documents(self, texts):
            return [self.embed_query(text) for text in texts]

        def embed_query(self, text):
            return [0.6, 0.8, 0.0]

    docs = tmp_path / "documents"
    docs.mkdir()
    (docs / "dispatch.txt").write_text("Dispatch instructions\n" + ANSWER_TEXT, encoding="utf-8")
    index = tmp_path / "index"
    index.mkdir()
    tokens = {name: "localrag-fixture-" + name for name in ("query", "admin")}
    keyfile = tmp_path / "keys.json"
    keyfile.write_text(json.dumps({"keys": [
        {"id": role, "role": role, "sha256": hashlib.sha256(key.encode()).hexdigest()}
        for role, key in tokens.items()
    ]}), encoding="utf-8")
    keyfile.chmod(0o600)
    monkeypatch.setenv("LOCALRAG_API_KEYS_FILE", str(keyfile))
    monkeypatch.setenv("LOCALRAG_DOCS_ROOT", str(docs))
    monkeypatch.setenv("HOST_DOCS_PATH", str(docs))
    monkeypatch.setenv("HOST_FS_ROOT", "")
    monkeypatch.setenv("INDEX_PATH", str(index))
    monkeypatch.setenv("LOCALRAG_UI_ENABLED", "1")
    monkeypatch.setenv("SKIP_INDEX_BOOTSTRAP", "0")
    monkeypatch.setenv("OLLAMA_BASE_URL", provider.base + "/ollama")
    monkeypatch.setenv("LOCALRAG_ALLOWED_MODELS", ANSWER + ",other-team/model," + ANSWER.lower())

    @contextmanager
    def load(mode="server", *, answer=True, search=True, search_key="fixture-search-token",
             search_path="/search/v1", search_model=SEARCH, answer_model=ANSWER, answer_path="/chat/v1"):
        with monkeypatch.context() as patch:
            patch.setenv("LOCALRAG_MODE", mode)
            patch.setenv("LLM_MODEL", answer_model)
            patch.setenv("EMBED_MODEL", search_model)
            if answer:
                patch.setenv("LOCALRAG_ANSWER_API_BASE_URL", provider.base + answer_path)
                patch.setenv("LOCALRAG_ANSWER_API_KEY", "fixture-chat-token")
            if search:
                patch.setenv("LOCALRAG_EMBEDDING_API_BASE_URL", provider.base + search_path)
                patch.setenv("LOCALRAG_EMBEDDING_API_KEY", search_key)

            def module_at(name, path):
                spec = importlib.util.spec_from_file_location(name, path)
                module = importlib.util.module_from_spec(spec)
                patch.setitem(sys.modules, name, module)
                spec.loader.exec_module(module)
                return module

            core = module_at("app", Path(main.__file__).parent / "app" / "app.py")
            if not search:
                patch.setattr(core, "_build_embeddings_client", lambda model_name: LocalSearch())
            app = module_at("model_api_fixture", main.__file__)
            app.SERVER_PROFILE_FILE = tmp_path / "profile.json"
            app.server_runtime.startup_done = True
            client = TestClient(app.app)
            try:
                yield SimpleNamespace(client=client, core=core, app=app, index=index,
                                      query={"Authorization": "Bearer " + tokens["query"]},
                                      admin={"Authorization": "Bearer " + tokens["admin"]})
            finally:
                client.close()
                asyncio.run(app.server_runtime.close())

    return load


def test_server_model_permissions_and_readiness(application, provider):
    with application() as site:
        site.app.ensure_index_ready_on_startup()
        client = site.client
        response = client.get("/api/v1/models", headers=site.query)
        assert response.json() == {"default_model": ANSWER, "model_changes_enabled": False, "models": [
            {"name": ANSWER, "available": True}, {"name": "other-team/model", "available": True},
            {"name": ANSWER.lower(), "available": False},
        ]}
        assert client.get("/health/ready").status_code == 200
        assert client.post("/api/v1/admin/models/pull", headers=site.admin,
                           json={"model": ANSWER}).status_code == 403
        assert client.delete("/api/v1/admin/models/Unlisted", headers=site.admin).status_code == 403
        assert client.post("/api/v1/query", headers=site.query,
                           json={"question": QUESTION, "model": "Unlisted"}).status_code == 403
        assert client.post("/api/v1/query", headers=site.query,
                           json={"question": QUESTION, "model": ANSWER.lower()}).status_code == 503
        assert client.post("/api/v1/query", headers=site.query,
                           json={"question": QUESTION, "base_url": provider.base}).status_code == 422
        assert client.patch("/api/v1/admin/config", headers=site.admin,
                            json={"api_key": "do-not-use"}).status_code == 422
        assert {path for path, _, _ in provider.calls} == {"/chat/v1/models", "/search/v1/embeddings"}
        provider.responses["/chat/v1/models"] = 200, {"data": [{"id": "other-team/model"}]}
        reply = client.post("/api/v1/query", headers=site.query, json={"question": QUESTION})
        assert reply.status_code == 503 and reply.json()["error"]["code"] == "model_unavailable"
        assert client.get("/health/ready").status_code == 503
        assert client.patch("/api/v1/admin/config", headers=site.admin,
                            json={"default_model": "other-team/model"}).status_code == 200
        assert client.get("/health/ready").status_code == 200
        assert client.post("/api/v1/query", headers=site.query,
                           json={"question": QUESTION}).json()["model"] == "other-team/model"
        assert provider.calls[-1][2]["model"] == "other-team/model"


@pytest.mark.parametrize("role", ["chat", "search"])
def test_failed_api_query_does_not_fall_back(application, provider, role, caplog):
    with application() as site:
        site.app.ensure_index_ready_on_startup()
        provider.calls.clear()
        path = "/chat/v1/chat/completions" if role == "chat" else "/search/v1/embeddings"
        provider.responses[path] = 401, {"error": {"message": "PRIVATE_DETAILS"}}
        response = site.client.post("/api/v1/query", headers=site.query, json={"question": QUESTION})
        assert response.status_code == 503 and response.json()["error"]["code"] == "dependency_unavailable"
        assert [p for p, _, _ in provider.calls] == [
            "/chat/v1/models", "/search/v1/embeddings",
        ] + (["/chat/v1/chat/completions"] if role == "chat" else [])
        assert "PRIVATE_DETAILS" not in response.text + caplog.text
        assert "fixture-chat-token" not in response.text + caplog.text


@pytest.mark.parametrize(("path", "message"), [
    ("/ollama/api/tags", "server_model_error"),
    ("/ollama/api/generate", "server_model_error"),
    ("/search/v1/embeddings", "server_model_api_error"),
])
def test_server_form_identifies_failed_provider_with_api_search(application, provider, path, message):
    with application(answer=False, search=True) as site:
        site.app.ensure_index_ready_on_startup()
        provider.responses[path] = 503, {"error": "PRIVATE_DETAILS"}
        site.client.cookies.set("lang", "ru")
        response = site.client.post("/api/ask", headers=site.query,
                                    data={"question": QUESTION, "model": ANSWER})
        assert site.app.translate(message, "ru") in response.text
        assert "PRIVATE_DETAILS" not in response.text and "fixture-search-token" not in response.text


def test_web_api_settings_are_public_labels_only(application, provider):
    with application("web") as site:
        client = site.client
        meta = client.get("/api/meta").json()
        assert meta["model_apis"] == dict.fromkeys(("answer", "embedding"), provider.base.split("//")[1])
        assert meta["embedding_runtime"]["device"] == "api"
        assert "token" not in json.dumps(meta) and "/chat/v1" not in json.dumps(meta)
        models = client.get("/api/models/data").json()
        assert not models["recommended"]
        assert models["installed"] == [{"name": name, "source": "api"} for name in (ANSWER, "other-team/model")]
        search = client.get("/api/embedding-models/data").json()
        assert search["available"] == [{"name": SEARCH, "source": "api", "path": ""}] and not search["recommended"]
        for path in ("/api/models/pull", "/api/models/delete", "/api/embedding-models/pull"):
            assert client.post(path, json={"model": ANSWER}).status_code == 403
        assert client.post("/api/runtime-config", json={
            "docs_path": str(site.index / "other"), "embedding_model": "new",
        }).status_code == 400
        assert not (site.index / "other").exists()
        assert client.post("/api/embedding-model", json={"embedding_model": "new"}).status_code == 400
        assert [p for p, _, _ in provider.calls] == ["/chat/v1/models"]


@pytest.mark.parametrize("mode", ["server", "web"])
def test_restart_only_reuses_compatible_vectors(application, provider, mode):
    with application(mode) as initial:
        initial.app.ensure_index_ready_on_startup()
        original = initial.core.get_index_snapshot()
        assert original["ready"] and original["index_revision"]
        metadata = initial.core.INDEX_METADATA_FILE.read_text(encoding="utf-8")
        assert "fixture-search-token" not in metadata and provider.base not in metadata
    provider.calls.clear()
    with application(mode, search_key="rotated", answer_model="other-team/model") as changed:
        assert changed.core.load_persisted_index()
        assert changed.core.get_index_snapshot()["index_revision"] == original["index_revision"]
        assert provider.calls == []
        provider.responses["/search/v1/embeddings"] = 200, {"data": [{"index": 0, "embedding": [1]}]}
        with pytest.raises(ServiceError) as failure:
            changed.core.rag_query_result(QUESTION, "other-team/model", 1)
        assert failure.value.code == "dependency_unavailable"
        assert provider.calls[-1][1] == "Bearer rotated"
    with application(mode, search_model="team/search-v2") as renamed:
        assert not renamed.core.load_persisted_index()
    with application(mode, search=False) as local:
        assert not local.core.load_persisted_index()
    with application(mode, search_path="/another/v1") as moved:
        moved.app.ensure_index_ready_on_startup()
        assert moved.core.get_index_snapshot()["status"] == "build_failed"
        assert provider.calls[-1][0] == "/another/v1/embeddings"
    with application(mode) as restored:
        assert restored.core.load_persisted_index()
        assert restored.core.get_index_snapshot()["index_revision"] == original["index_revision"]


def test_web_api_rejects_unlisted_models_and_never_uses_an_arbitrary_default(application, provider, monkeypatch):
    monkeypatch.delenv("LOCALRAG_ALLOWED_MODELS")
    with application("web") as site:
        site.app.ensure_index_ready_on_startup()
        provider.calls.clear()
        models = site.client.get("/api/models/data").json()
        assert models["installed"] == [{"name": ANSWER, "source": "api"}]
        for model in ("Unlisted", "other-team/model", ANSWER.lower()):
            response = site.client.post("/api/ask", data={"question": QUESTION, "model": model})
            assert ANSWER_TEXT not in response.text and 'class="error"' in response.text
        assert {p for p, _, _ in provider.calls} == {"/chat/v1/models"}
    monkeypatch.setenv("LOCALRAG_ALLOWED_MODELS", ANSWER + ",other-team/model")
    provider.responses["/chat/v1/models"] = 200, {"data": [{"id": "other-team/model"}]}
    with application("web") as site:
        site.app.ensure_index_ready_on_startup()
        provider.calls.clear()
        assert "disabled selected" in site.client.get("/api/models").text
        reply = site.client.post("/api/ask", data={"question": QUESTION})
        assert 'class="error"' in reply.text
        assert [p for p, _, _ in provider.calls] == ["/chat/v1/models"] * 2
        selected = site.client.post("/api/ask", data={"question": QUESTION, "model": "other-team/model"})
        assert ANSWER_TEXT in selected.text
        assert provider.calls[-1][2]["model"] == "other-team/model"


def test_failed_optional_api_language_repair_keeps_completed_draft(application, provider):
    with application() as site:
        provider.responses["/chat/v1/chat/completions"] = 503, {"error": "private"}
        assert site.core.repair_answer_language("context", QUESTION, ANSWER_TEXT, ANSWER, "ru") == ANSWER_TEXT
        assert [p for p, _, _ in provider.calls] == ["/chat/v1/chat/completions"]


@pytest.mark.parametrize(("answer", "search"), [(True, False), (False, True), (True, True)])
def test_web_api_uses_configured_folder_instead_of_local_history(application, provider, tmp_path, answer, search):
    previous = tmp_path / "previous"
    previous.mkdir()
    (previous / "local-only.txt").write_text("Local notes PRIVATE_LOCAL_FOLDER", encoding="utf-8")
    with application("web", answer=False, search=False) as local:
        configured = local.core.get_docs_path()
        local.core.set_docs_path(str(previous))
    with application("web", answer=answer, search=search) as remote:
        remote.app.ensure_index_ready_on_startup()
        response = remote.client.post("/api/ask", data={"question": QUESTION, "model": ANSWER})
        sent = json.dumps([body for path, _, body in provider.calls if not path.startswith("/ollama/")])
        assert sent != "[]" and "PRIVATE_LOCAL_FOLDER" not in sent and "local-only.txt" not in sent
        assert remote.core.get_docs_path() == configured
        assert "dispatch.txt" in response.text
        chosen = tmp_path / "chosen"
        chosen.mkdir()
        remote.core.set_docs_path(str(chosen))
    with application("web", answer=False, search=False) as local:
        assert local.core.get_docs_path() == previous


def test_web_api_can_reuse_a_folder_only_for_the_same_destinations(application, provider, tmp_path, monkeypatch):
    chosen = tmp_path / "chosen"
    chosen.mkdir()
    (chosen / "selected.txt").write_text("Selected for the first provider only", encoding="utf-8")
    with application("web") as initial:
        configured = initial.core.get_docs_path()
        initial.core.set_docs_path(str(chosen))
        state = initial.core.APP_STATE_FILE.read_text(encoding="utf-8")
        assert "fixture-search-token" not in state and provider.base not in state
    with application("web", search_key="rotated") as same:
        assert same.core.get_docs_path() == chosen
    with application("web", search_path="/another/v1") as changed:
        assert changed.core.get_docs_path() == configured
    with application("web", answer_path="/other/v1") as changed:
        assert changed.core.get_docs_path() == configured
    with application("web", answer=False) as search_only:
        assert search_only.core.get_docs_path() == configured
    replacement = tmp_path / "replacement"
    replacement.mkdir()
    monkeypatch.setenv("HOST_DOCS_PATH", str(replacement))
    with application("web") as relocated:
        assert relocated.core.get_docs_path() == replacement


@pytest.mark.parametrize(("host", "selected"), [
    ("D:/Library", r"d:\Library\Reports"),
    ("/mnt/d/Library", "/mnt/d/Library/Reports"),
])
def test_web_host_subfolder_maps_to_the_mounted_directory(application, monkeypatch, tmp_path, host, selected):
    mount = tmp_path / "mount"
    reports = mount / "Reports"
    reports.mkdir(parents=True)
    (reports / "report.txt").write_text("Dispatch instructions", encoding="utf-8")
    monkeypatch.setenv("HOST_FS_ROOT", host)
    monkeypatch.setenv("HOST_FS_MOUNT", str(mount))
    # Start at the configured host root, then use the folder picker.
    monkeypatch.setenv("HOST_DOCS_PATH", host)
    with application("web") as web:
        assert web.core.get_docs_path() == mount
        assert web.core.resolve_docs_paths(selected)[0] == reports
        picker = web.core.list_browsable_directories()
        assert len(picker["directories"]) == 1
        choice = picker["directories"][0]
        assert choice["name"] == "Reports" and choice["path"] == selected.replace("d:", "D:")
        assert web.core.resolve_docs_paths(choice["path"])[0] == reports
        assert web.core.list_browsable_directories(choice["path"])["parent_path"] == picker["root_path"]
        web.core.set_docs_path(choice["path"])
        web.app.ensure_index_ready_on_startup()
        assert web.core.get_index_snapshot()["indexed_file_count"] == 1
        assert web.core.get_docs_path() == reports


@pytest.mark.parametrize("endpoint", ["/api/docs-path", "/api/runtime-config"])
def test_web_folder_error_keeps_the_current_corpus(application, provider, monkeypatch, tmp_path, endpoint):
    mount = tmp_path / "mount"
    mount.mkdir()
    host = tmp_path / "shared"
    selected = tmp_path / "other" / "notes"
    monkeypatch.setenv("HOST_FS_ROOT", str(host))
    monkeypatch.setenv("HOST_FS_MOUNT", str(mount))
    monkeypatch.setenv("HOST_DOCS_PATH", str(host))
    with application("web") as web:
        assert web.core.get_docs_path() == mount
        web.client.cookies.set("lang", "ru")
        response = web.client.post(endpoint, json={"docs_path": str(selected)})
        assert response.status_code == 400
        assert response.json()["code"] == "invalid_docs_path"
        assert "папк" in response.json()["message"].lower()
        assert web.core.get_docs_path() == mount and not selected.exists()
        assert not provider.calls
        assert not web.core.APP_STATE_FILE.exists()


@pytest.mark.parametrize("change", ["removed", "replaced"])
def test_web_answer_api_cannot_receive_an_outdated_file(application, provider, change):
    # The first index was created before the user enabled API answers.
    with application("web", answer=False, search=False) as local:
        local.app.ensure_index_ready_on_startup()
        revision = local.core.get_index_snapshot()["index_revision"]
        assert revision
    with application("web", answer=True, search=False) as web:
        assert web.core.load_persisted_index()
        assert web.core.get_index_snapshot()["index_revision"] == revision
        document = web.core.get_docs_path() / "dispatch.txt"
        if change == "removed":
            document.unlink()
        else:
            document.write_text("Dispatch instructions have been withdrawn.", encoding="utf-8")
        provider.calls.clear()
        reply = web.client.post("/api/ask", data={"question": QUESTION, "model": ANSWER})
        assert [p for p, _, _ in provider.calls] == ["/chat/v1/models"]
        assert ANSWER_TEXT not in reply.text and "dispatch.txt" not in reply.text
        assert "Update index" in reply.text and 'id="reindex-btn"' in reply.text
        assert web.core.get_index_snapshot()["needs_reindex"]
    with application("web", answer=True, search=False) as restarted:
        assert not restarted.core.load_persisted_index()
        document.write_text("New instructions for the package.", encoding="utf-8")
        restarted.app.ensure_index_ready_on_startup()
        assert restarted.core.get_index_snapshot()["index_revision"] != revision
        restarted.client.post("/api/ask", data={"question": QUESTION, "model": ANSWER})
        prompt = provider.calls[-1][2]["messages"][0]["content"]
        assert "New instructions" in prompt and ANSWER_TEXT not in prompt


def test_web_api_rebuilds_an_old_index_without_document_versions(application, provider):
    with application("web", answer=False, search=False) as local:
        local.app.ensure_index_ready_on_startup()
        store = local.core.vectordb
        for doc in store.docstore._dict.values():
            doc.metadata.pop("_source_version")
        store.save_local(str(local.index))
    with application("web", answer=True, search=False) as connected:
        assert not connected.core.load_persisted_index()
        assert not provider.calls
        connected.app.ensure_index_ready_on_startup()
        assert connected.core.get_index_snapshot()["ready"]


def test_typo_in_web_folder_keeps_the_existing_index(application, provider, monkeypatch, tmp_path):
    mount = tmp_path / "mount"
    documents = mount / "Reports"
    documents.mkdir(parents=True)
    (documents / "dispatch.txt").write_text("Dispatch instructions\n" + ANSWER_TEXT, encoding="utf-8")
    monkeypatch.setenv("HOST_FS_ROOT", "D:/Library")
    monkeypatch.setenv("HOST_FS_MOUNT", str(mount))
    monkeypatch.setenv("HOST_DOCS_PATH", "D:/Library/Reports")
    with application("web") as web:
        web.app.ensure_index_ready_on_startup()
        revision = web.core.get_index_snapshot()["index_revision"]
        assert revision
        provider.calls.clear()
        response = web.client.post("/api/runtime-config", json={"docs_path": "D:/Library/Reprots"})
        assert response.status_code == 400
        assert response.json()["code"] == "invalid_docs_path"
        assert not (mount / "Reprots").exists()
        assert web.core.get_docs_path() == documents and not provider.calls
        assert web.core.get_index_snapshot()["index_revision"] == revision
        (mount / "Empty").mkdir()
        response = web.client.post("/api/docs-path", json={"docs_path": "D:/Library/Empty"})
        assert response.status_code == 200 and web.core.get_docs_path() == mount / "Empty"


def test_web_different_host_root_must_not_serve_prior_folder_through_same_mount(
        application, provider, monkeypatch, tmp_path):
    mount = tmp_path / "mount"
    mount.mkdir()
    doc = mount / "report.txt"
    doc.write_text("Old workspace only", encoding="utf-8")
    monkeypatch.setenv("HOST_FS_ROOT", "/mnt/data/Library")
    monkeypatch.setenv("HOST_FS_MOUNT", str(mount))
    monkeypatch.setenv("HOST_DOCS_PATH", str(mount))
    with application("web") as first:
        first.app.ensure_index_ready_on_startup()
        old = first.core.get_index_snapshot()["index_revision"]
        assert old
    # A new Docker bind exposes another folder at the same container path.
    doc.write_text("New workspace only", encoding="utf-8")
    provider.calls.clear()
    monkeypatch.setenv("HOST_FS_ROOT", "/mnt/data/Updated")
    with application("web") as second:
        second.app.ensure_index_ready_on_startup()
        assert second.core.get_index_snapshot()["index_revision"] != old
        result = second.client.post("/api/ask", data={"question": QUESTION, "model": ANSWER})
        sent = json.dumps([body for _, _, body in provider.calls])
        assert "New workspace only" in sent and "Old workspace only" not in sent
        assert "report.txt" in result.text
    provider.calls.clear()
    with application("web", search_key="rotated") as third:
        assert third.core.load_persisted_index() and provider.calls == []


def test_web_can_return_to_previous_folder_after_embedding_failure(application, provider, tmp_path):
    with application("web") as site:
        site.app.ensure_index_ready_on_startup()
        previous = site.core.get_docs_path()
        revision = site.core.get_index_snapshot()["index_revision"]
        other = tmp_path / "other"
        other.mkdir()
        (other / "new.txt").write_text("New instructions", encoding="utf-8")
        site.core.set_docs_path(str(other))
        assert not site.core.load_persisted_index()
        provider.responses["/search/v1/embeddings"] = 503, {"error": "private"}
        site.core.rebuild_index()
        assert site.core.get_index_snapshot()["status"] == "build_failed"
        assert not site.core.load_persisted_index()
        site.core.set_docs_path(str(previous))
        assert site.core.load_persisted_index()
        assert site.core.get_index_snapshot()["index_revision"] == revision


def test_explicit_rebuild_can_adopt_new_vectors_behind_the_same_id(application, provider):
    with application() as site:
        site.app.ensure_index_ready_on_startup()
        store = site.core.vectordb
        original = site.core.get_index_snapshot()["index_revision"]
        assert store.index.d == 3
        provider.responses["/search/v1/embeddings"] = 200, {"data": [
            {"index": i, "embedding": [3.0, 4.0]} for i in range(store.index.ntotal)
        ]}
        site.core.rebuild_index()
        current = site.core.get_index_snapshot()
        assert current["ready"] and current["index_revision"] != original
        assert site.core.vectordb.index.d == 2
        assert store.embedding_function.dimension == 3
        provider.responses["/search/v1/embeddings"] = 200, {"data": [{"index": 0, "embedding": [3.0, 4.0]}]}
        assert site.core.rag_query_result(QUESTION, ANSWER, 1).answer == ANSWER_TEXT
        del provider.responses["/search/v1/embeddings"]
        # The previous 3-D search response must now be rejected by the new store.
        with pytest.raises(ServiceError) as failure:
            site.core.rag_query_result(QUESTION, ANSWER, 1)
        assert failure.value.code == "dependency_unavailable"


def test_local_web_embedding_choice_survives_api_mode(application):
    with application("web", search=False) as local:
        local.core.set_embedding_model("saved-local-model")
    with application("web") as remote:
        assert remote.core.get_embedding_model_name() == SEARCH
        remote.app.ensure_index_ready_on_startup()
        remote.core.save_runtime_state()
        state = json.loads(remote.core.APP_STATE_FILE.read_text(encoding="utf-8"))
        assert state["embedding_model"] == "saved-local-model"
        assert SEARCH not in state["prepared_embedding_models"]
    with application("web", search=False) as local:
        assert local.core.get_embedding_model_name() == "saved-local-model"


@pytest.mark.parametrize("mode", ["server", "web"])
@pytest.mark.parametrize("answer,search", [(True, True), (True, False), (False, True), (False, False)])
def test_answer_with_source_across_model_roles(application, provider, mode, answer, search):
    with application(mode, answer=answer, search=search) as site:
        site.app.ensure_index_ready_on_startup()
        snapshot = site.core.get_index_snapshot()
        assert snapshot["ready"] and snapshot["indexed_file_count"] == 1
        if mode == "web":
            response = site.client.post("/api/ask", data={
                "question": QUESTION, "model": ANSWER, "require_selected_model": "1", "topk": "2",
            })
            assert response.status_code == 200 and ANSWER_TEXT in response.text and "dispatch.txt" in response.text
        else:
            response = site.client.post("/api/v1/query", headers=site.query,
                                        json={"question": QUESTION, "model": ANSWER, "top_k": 2})
            assert response.status_code == 200
            result = response.json()
            assert result["answer"] == ANSWER_TEXT and result["model"] == ANSWER
            assert result["index_revision"] == snapshot["index_revision"]
            text = next(row for row in result["sources"] if not row["synthetic"])
            assert (text["file"], text["line_start"], text["line_end"]) == ("dispatch.txt", 1, 2)
        assert "fixture-chat-token" not in response.text and "fixture-search-token" not in response.text
        paths = [call[0] for call in provider.calls]
        inventory, generate = (("/chat/v1/models", "/chat/v1/chat/completions") if answer
                               else ("/ollama/api/tags", "/ollama/api/generate"))
        assert paths == (["/search/v1/embeddings", inventory, "/search/v1/embeddings", generate]
                         if search else [inventory, generate])
        for path, credential, payload in provider.calls:
            if path.startswith("/chat/"):
                assert credential == "Bearer fixture-chat-token"
            elif path.startswith("/search/"):
                assert credential == "Bearer fixture-search-token" and payload["model"] == SEARCH
            else:
                assert credential is None
        if search:
            assert ANSWER_TEXT in "\n".join(provider.calls[0][2]["input"])
            assert provider.calls[2][2]["input"] == [QUESTION]
        last = provider.calls[-1][2]
        prompt = last["messages"][0]["content"] if answer else last["prompt"]
        assert QUESTION in prompt and ANSWER_TEXT in prompt and "dispatch.txt" in prompt
        assert str(site.index.parent) not in prompt
