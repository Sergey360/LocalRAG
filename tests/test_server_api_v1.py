"""API and resource policy checks with isolated in-memory corpus and fake inference.

These are not live Ollama/deployment evidence. Retrieval uses the actual hybrid
ranker; only the model transport and model inventory are substituted.
"""
import asyncio
import hashlib
import html
import json
import logging
import os
import runpy
import shutil
import subprocess
import socket
import sys
import threading
import time
from dataclasses import replace
from html.parser import HTMLParser
from http.client import HTTPMessage
from io import BytesIO, StringIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock
from urllib.error import HTTPError
from urllib.parse import quote, urlsplit
from urllib.request import Request

import httpx
import main
import pytest
import requests
from fastapi import FastAPI
from fastapi.testclient import TestClient
from langchain_core.documents import Document
from langchain_core.embeddings import Embeddings

from localrag import cli
from localrag.adapters.boundary import ServerBoundary
from localrag.adapters.http_api_v1 import install_api
from localrag.domain.errors import ServiceError
from localrag.domain.models import AnswerResult
from localrag.runtime.auth import KeyStore
from localrag.runtime.privacy import protect_access_logs
from localrag.runtime.server import ServerRuntime
from localrag.runtime.settings import ServerSettings


QUERY_KEY = "query-fixture-key-with-32-random-byte-equivalent"
ADMIN_KEY = "admin-fixture-key-with-32-random-byte-equivalent"
QUERY = {"Authorization": f"Bearer {QUERY_KEY}"}
ADMIN = {"Authorization": f"Bearer {ADMIN_KEY}"}
MODEL = "gemma4:12b-it-qat"
core = sys.modules["app"]
REAL_OLLAMA_CHAT = core.ollama_chat
REAL_GET_EMBEDDINGS = core.get_embeddings
REAL_INVENTORY = main.get_ollama_models
REAL_OLLAMA_OBSERVER = main.record_ollama_request


class FixtureStore:
    def __init__(self, documents, revision="idx_fixture_v1"):
        values = {str(i): doc for i, doc in enumerate(documents)}
        self.docstore = SimpleNamespace(_dict=values, search=values.get)
        self.index_to_docstore_id = {i: str(i) for i in range(len(documents))}
        self._localrag_revision = revision
        self.retrieval_calls = 0

    def similarity_search_with_score(self, question, k):
        self.retrieval_calls += 1
        return [(doc, 0.2) for doc in self.docstore._dict.values()][:k]


@pytest.fixture
def server(tmp_path, monkeypatch):
    root = tmp_path / "documents"
    (root / "contracts").mkdir(parents=True)
    file = root / "contracts" / "agreement.pdf"
    file.write_bytes(b"fixture; parser not used in this test")
    document = Document(page_content="The contractor must deliver the report by Friday.",
                        metadata={"source": str(file), "page": 2, "line_start": 8, "line_end": 12})
    store = FixtureStore([document])
    monkeypatch.setattr(core, "vectordb", store)
    monkeypatch.setattr(core, "_current_docs_path", root)
    monkeypatch.setattr(core, "needs_reindex", False)
    monkeypatch.setattr(core, "indexed_file_count", 1)
    monkeypatch.setattr(core, "index_status_code", "ready_loaded")
    monkeypatch.setattr(core, "_doc_feature_cache", {})
    monkeypatch.setattr(main, "get_ollama_models", lambda: [MODEL, "registry/team/model:small"])
    monkeypatch.setattr(main, "SERVER_PROFILE_FILE", tmp_path / "profile.json")
    monkeypatch.setattr(main, "rag_query", core.rag_query_result)
    prompts = []

    def fake_chat(context, question, model_name, role_prompt=None):
        prompts.append({"context": context, "question": question, "model": model_name, "role_prompt": role_prompt})
        if core.infer_answer_language(role_prompt) == "ru":
            return "Отчёт нужно сдать к пятнице."
        return "The report is due Friday."

    monkeypatch.setattr(core, "ollama_chat", fake_chat)
    settings = ServerSettings(mode="server", auth_enabled=True, ui_enabled=False,
                              docs_enabled=False, metrics_enabled=False)
    runtime = ServerRuntime(settings, main)
    runtime.startup_done = True
    runtime.refresh_inventory()
    keys = KeyStore([(hashlib.sha256(QUERY_KEY.encode()).hexdigest(), "query"),
                     (hashlib.sha256(ADMIN_KEY.encode()).hexdigest(), "admin")])
    app = FastAPI()
    install_api(app, runtime)
    app.add_api_route("/metrics", main.metrics, methods=["GET"], include_in_schema=False)
    app.add_middleware(ServerBoundary, settings=settings, keys=keys,
                       normalize_request_id=main.normalize_correlation_id)
    # Sentinels prove middleware blocks legacy execution, rather than routes
    # incidentally being missing on a stripped-down test app.
    touched = []

    async def legacy_sentinel():
        touched.append(True)
        return {"unsafe": True, "path": str(root)}

    for path in ["/api/ask", "/api/meta", "/api/health", "/api/fs/dirs", "/api/reindex",
                 "/api/models/pull", "/api/models/delete", "/api/docs-path",
                 "/api/embedding-model", "/api/runtime-config", "/api/embedding-models/pull",
                 "/api/profile/custom-roles", "/api/profile/custom-roles/export", "/api/history", "/"]:
        app.add_api_route(path, legacy_sentinel, methods=["GET", "POST"], include_in_schema=False)
    value = SimpleNamespace(app=app, runtime=runtime, client=TestClient(app), root=root,
                            store=store, prompts=prompts, touched=touched, keys=keys)
    yield value
    runtime.executor.close()
    runtime.jobs.close()


def assert_error(response, status, code):
    assert response.status_code == status, response.text
    error = response.json()["error"]
    assert set(error) == {"code", "message", "request_id", "retryable"}
    assert error["code"] == code
    assert error["request_id"] == response.headers["X-Request-ID"]
    return error


def test_query_uses_one_retrieval_and_metadata_provenance(server):
    response = server.client.post("/api/v1/query", json={"question": "When is the report due?"},
                                  headers={**QUERY, "X-Request-ID": "req_contract"})
    assert response.status_code == 200, response.text
    body = response.json()
    assert set(body) == {"request_id", "answer", "model", "answer_language", "role", "role_style",
                         "sources", "index_revision", "duration_ms"}
    assert body["request_id"] == response.headers["X-Request-ID"] == "req_contract"
    assert body["answer"] == "The report is due Friday."
    assert body["index_revision"] == "idx_fixture_v1"
    source = body["sources"][0]
    assert source["file"] == "contracts/agreement.pdf"
    assert (source["page"], source["line_start"], source["line_end"]) == (3, 8, 12)
    assert source["excerpt"] == server.store.docstore._dict["0"].page_content
    assert source["score"] > 1  # hybrid score is deliberately not a probability.
    assert source["score_kind"] == "hybrid_rank"
    assert source["synthetic"] is False
    assert server.store.retrieval_calls == 1
    assert str(server.root) not in response.text
    assert body["duration_ms"] >= 0
    hidden = server.client.post("/api/v1/query", json={"question": "When is the report due?", "include_sources": False},
                                headers=QUERY)
    assert hidden.status_code == 200 and hidden.json()["sources"] == []
    assert hidden.json()["answer"] == body["answer"]
    assert hidden.json()["index_revision"] == body["index_revision"]
    assert server.store.retrieval_calls == len(server.prompts) == 2
    assert server.prompts[1] == server.prompts[0]


@pytest.fixture
def api_opener(server):
    def exchange(req, timeout):
        response = server.client.request(req.get_method(), req.selector, headers=dict(req.header_items()),
                                         content=req.data)
        headers = HTTPMessage()
        for name, value in response.headers.multi_items():
            headers[name] = value
        if response.is_error:
            raise HTTPError(req.full_url, response.status_code, response.reason_phrase,
                            headers, BytesIO(response.content))
        body = BytesIO(response.content)
        body.status = response.status_code
        body.headers = headers
        return body

    opener = Mock()
    opener.open.side_effect = exchange
    return opener


@pytest.mark.parametrize("explicit", [False, True])
def test_cli_source_switch_preserves_query_and_index_snapshot(server, api_opener, explicit):
    opener = api_opener
    config = {"server": "http://testserver", "api_key": QUERY_KEY, "timeout": 1}
    ask = ["ask", "When is the report due?"]
    expected = {"model": MODEL, "role": "analyst", "role_style": "balanced", "answer_language": "en"}
    if explicit:
        model = "registry/team/model:small"
        changed = server.client.patch("/api/v1/admin/config", headers=ADMIN, json={"allowed_models": [MODEL, model]})
        assert changed.status_code == 200
        ask += ["--model", model, "--role", "engineer", "--role-style", "concise", "--language", "en"]
        expected.update(model=model, role="engineer", role_style="concise")
    visible = cli.execute(cli.parser().parse_args(ask), dict(config, request_id="visible"), opener)
    assert visible["request_id"] == "visible"
    assert visible["sources"][0]["file"] == "contracts/agreement.pdf"
    assert visible["sources"][0]["excerpt"] == server.store.docstore._dict["0"].page_content
    assert opener.open.call_count == server.store.retrieval_calls == len(server.prompts) == 1
    hidden = cli.execute(cli.parser().parse_args(ask + ["--no-sources"]), dict(config, request_id="hidden"), opener)
    assert hidden["request_id"] == "hidden" and hidden["sources"] == []
    assert hidden["answer"] == visible["answer"] == "The report is due Friday."
    assert hidden["index_revision"] == visible["index_revision"] == "idx_fixture_v1"
    for reply in (visible, hidden):
        assert {k: reply[k] for k in expected} == expected
        assert type(reply["duration_ms"]) is int and reply["duration_ms"] >= 0
    assert server.prompts[0]["model"] == expected["model"]
    assert opener.open.call_count == server.store.retrieval_calls == len(server.prompts) == 2
    assert server.prompts[1] == server.prompts[0]


@pytest.mark.parametrize("route,auth,status", [
    ("/health/live", {}, 200), ("/health/ready", {}, 200),
    ("/api/v1/index", {}, 401), ("/api/v1/index", QUERY, 200),
    ("/api/v1/models", QUERY, 200), ("/api/v1/roles", QUERY, 200),
    ("/api/v1/admin/config", QUERY, 403), ("/api/v1/admin/config", ADMIN, 200),
    ("/api/v1/jobs/missing", ADMIN, 404),
])
def test_dynamic_responses_disallow_storage(server, route, auth, status):
    reply = server.client.get(route, headers={**auth, "X-Request-ID": "read"})
    assert reply.status_code == status
    assert reply.headers.get_list("X-Request-ID") == ["read"]
    assert reply.headers.get_list("Cache-Control") == ["no-store"]


def test_web_evaluation_exchanges_match_their_own_log_events(server, caplog, monkeypatch):
    """Use the ordinary Web responses and a fixture model without any qualification declarations."""
    from scripts import model_eval

    model = "registry/team/model:small"
    worker_ids = []
    fake_chat = core.ollama_chat

    def observe_fixture(*args, **kwargs):
        worker_ids.append(main.get_current_correlation_id())
        return fake_chat(*args, **kwargs)

    monkeypatch.setattr(core, "ollama_chat", observe_fixture)
    monkeypatch.setattr(main, "get_embedding_runtime_info", lambda: {"model_loaded": False})
    monkeypatch.setattr(main, "fetch_ollama_model_inventory", lambda: [{"name": model}])
    monkeypatch.setattr(main, "get_ollama_models", lambda: [model])
    monkeypatch.setattr(main, "server_runtime", server.runtime)
    monkeypatch.setattr(main, "server_settings", replace(main.server_settings, mode="web"))
    monkeypatch.setattr(main, "_history_store", {})
    monkeypatch.setattr(main, "METRICS", main.MetricsRegistry())
    monkeypatch.setattr(core, "SERVER_MODE", False)
    caplog.set_level("INFO", logger=main.STRUCTURED_LOGGER.name)
    client = TestClient(main.app)
    calls = [
        ("health-1", "/api/health"), ("meta-before", "/api/meta"), ("models", "/api/models/data"),
        ("ask-1", "/api/ask"), ("ask-2", "/api/ask"), ("meta-after", "/api/meta"),
    ]
    expected = []
    responses = []
    previous = {}
    for step, path in calls:
        headers = model_eval.web_request_headers("a" * 32, step)
        rid = headers["X-Request-ID"]
        if path == "/api/ask":
            reply = client.post(path, headers=headers, data={
                "model": model, "question": "PRIVATE_QUESTION " + step, "topk": "1",
                "answer_language": "en", "role": "archivist", "debug_mode": "1",
            })
            assert "The report is due Friday." in reply.text
            assert reply.cookies.get(main.HISTORY_COOKIE_NAME)
            assert "X-LocalRAG-Web-Eval-Binding-SHA256" not in reply.headers
        else:
            reply = client.get(path, headers=headers)
            if path == "/api/meta":
                assert "web_eval_binding" not in reply.json()
        assert reply.status_code == 200 and reply.headers.get_list("X-Request-ID") == [rid]
        model_eval.require_web_response(reply, step, headers)
        if path in previous:
            with pytest.raises(model_eval.WebCollectionError, match="request ID"):
                model_eval.require_web_response(previous[path], step, headers)
        previous[path] = reply
        expected.append((rid, reply.request.method, path))
        responses.append(reply)
    events = [json.loads(rec.getMessage()) for rec in caplog.records if rec.name == main.STRUCTURED_LOGGER.name]
    assert [(e["correlation_id"], e["http_method"], e["http_route"]) for e in events
            if e["event_name"] == "http_request_completed"] == expected
    assert worker_ids == [e["correlation_id"] for e in events if e["event_name"] == "rag_query_completed"] == [
        rid for rid, method, _ in expected if method == "POST"]
    assert len(server.prompts) == server.store.retrieval_calls == 2
    assert "PRIVATE_QUESTION" not in caplog.text
    assert "web-eval-" not in main.METRICS.render_prometheus()
    assert [r.headers.get_list("Cache-Control") for r in responses] == [["no-store"]] * len(calls)


@pytest.mark.parametrize("request_id", [None, "current"])
def test_cli_rejects_replayed_ready_after_inventory_loss(server, api_opener, monkeypatch, request_id):
    config = {"server": "http://testserver", "api_key": QUERY_KEY, "timeout": 1, "request_id": request_id}
    status = cli.parser().parse_args(["status"])
    previous = Request("http://testserver/health/ready", headers={"X-Request-ID": "past"})
    cached = api_opener.open.side_effect(previous, timeout=1)
    assert json.loads(cached.getvalue())["status"] == "ready"
    monkeypatch.setattr(main, "get_ollama_models", lambda: [])
    server.runtime.refresh_inventory()
    current = server.client.get("/health/ready")
    assert current.status_code == 503
    api_opener.open.side_effect = None
    api_opener.open.return_value = cached
    with pytest.raises(cli.CLIError) as failure:
        cli.execute(status, config, api_opener)
    api_opener.open.assert_called_once()
    req = api_opener.open.call_args.args[0]
    sent = req.get_header("X-request-id")
    assert sent and sent != "past" and (request_id is None or sent == request_id)
    assert req.get_header("Authorization") is None
    assert req.get_header("Cache-control") == "no-cache, no-store"
    assert failure.value.exit_code == 4 and failure.value.payload["error"]["request_id"] == sent
    assert failure.value.payload["error"]["code"] == "invalid_response"
    assert cached.closed and current.headers.get_list("Cache-Control") == ["no-store"]


def test_cli_rejects_replayed_poll_of_same_job(server, api_opener, monkeypatch):
    started, finish = threading.Event(), threading.Event()

    def rebuild():
        started.set()
        assert finish.wait(5)
        return server.runtime.index()

    monkeypatch.setattr(server.runtime, "rebuild", rebuild)
    try:
        receipt = server.client.post("/api/v1/index/rebuild", headers={**ADMIN, "X-Request-ID": "submit"}, json={})
        assert receipt.status_code == 202 and started.wait(5)
        job_id = receipt.json()["job_id"]
        path = "/api/v1/jobs/" + job_id
        previous = Request("http://testserver" + path, headers={**ADMIN, "X-Request-ID": "past"})
        cached = api_opener.open.side_effect(previous, timeout=1)
        running = json.loads(cached.getvalue())
        assert running["status"] == "running"
    finally:
        finish.set()
        server.runtime.jobs.pool.shutdown(wait=True)
    current = server.client.get(path, headers=ADMIN).json()
    assert current["status"] == "succeeded"
    assert current["request_id"] == running["request_id"] == "submit"
    assert current["job_id"] == running["job_id"] == job_id
    api_opener.open.side_effect = None
    api_opener.open.return_value = cached
    poll = cli.parser().parse_args(["jobs", "get", job_id])
    config = {"server": "http://testserver", "api_key": ADMIN_KEY, "timeout": 1, "request_id": "poll"}
    with pytest.raises(cli.CLIError) as failure:
        cli.execute(poll, config, api_opener)
    api_opener.open.assert_called_once()
    assert failure.value.exit_code == 4 and failure.value.payload["error"]["request_id"] == "poll"
    assert failure.value.payload["error"]["code"] == "invalid_response"
    assert cached.closed and receipt.headers.get_list("Cache-Control") == ["no-store"]


def test_cli_job_receipt_uses_submission_id_during_a_separate_poll(server, api_opener, monkeypatch):
    rebuild = Mock(side_effect=server.runtime.index)
    monkeypatch.setattr(server.runtime, "rebuild", rebuild)
    config = {"server": "http://testserver", "api_key": ADMIN_KEY, "timeout": 1}
    submit = cli.parser().parse_args(["index", "rebuild"])
    receipt = cli.execute(submit, dict(config, request_id="submit"), api_opener)
    assert receipt["request_id"] == "submit" and receipt["status"] == "queued"
    server.runtime.jobs.pool.shutdown(wait=True)
    poll = cli.parser().parse_args(["jobs", "get", receipt["job_id"]])
    current = cli.execute(poll, dict(config, request_id="poll"), api_opener)
    assert current["request_id"] == "submit" and current["status"] == "succeeded"
    assert [call.args[0].get_header("X-request-id") for call in api_opener.open.call_args_list] == ["submit", "poll"]
    rebuild.assert_called_once_with()


@pytest.mark.parametrize("source", [
    "outside", "contracts/../contracts/agreement.pdf", "../outside.txt",
    "C:/outside-corpus/notes.txt", r"\\example.invalid\share\notes.txt",
])
def test_sources_outside_corpus_cannot_enter_prompt_or_result(server, tmp_path, source):
    if source == "outside":
        source = str(tmp_path / "outside.txt")
    outside = Document(page_content="report due TOP_SECRET_EXTERNAL", metadata={
        "source": source, "page": 0})
    server.store.docstore._dict["outside"] = outside
    server.store.index_to_docstore_id[1] = "outside"
    response = server.client.post("/api/v1/query", json={"question": "report due"}, headers=QUERY)
    assert response.status_code == 200
    assert "TOP_SECRET_EXTERNAL" not in response.text
    assert "TOP_SECRET_EXTERNAL" not in server.prompts[0]["context"]
    assert [row["file"] for row in response.json()["sources"]] == ["contracts/agreement.pdf"]
    assert server.store.retrieval_calls == 1


@pytest.mark.parametrize("visible", [True, False])
@pytest.mark.parametrize("change", ["redirect", "remove"])
def test_query_stops_if_a_selected_source_loses_its_permitted_path(server, monkeypatch, visible, change):
    monkeypatch.setattr(core, "SERVER_MODE", True)
    search = server.store.similarity_search_with_score

    def replace_path(question, k):
        hits = search(question, k)
        # The lexical window already holds the document returned by the store.
        if change == "remove":
            (server.root / "contracts" / "agreement.pdf").unlink()
        else:
            hits[0][0].metadata["source"] = "../outside.txt"
        return hits

    monkeypatch.setattr(server.store, "similarity_search_with_score", replace_path)
    reply = server.client.post("/api/v1/query", headers=QUERY,
                               json={"question": "report", "include_sources": visible})
    assert_error(reply, 503, "index_not_ready")
    assert "outside.txt" not in reply.text and "Friday" not in reply.text
    assert server.store.retrieval_calls == 1 and not server.prompts


def test_query_checks_each_unique_path_once_per_phase(server, monkeypatch):
    from localrag.services import sources

    path = str(server.root / "contracts" / "agreement.pdf")
    docs = [Document(page_content=f"Friday report, section {i}", metadata={"source": path, "page": i})
            for i in range(48)]
    store = FixtureStore(docs)
    monkeypatch.setattr(core, "SERVER_MODE", True)
    monkeypatch.setattr(core, "vectordb", store)
    check = Mock(wraps=sources.corpus_relative_path)
    display = Mock(wraps=core._container_path_to_display)
    monkeypatch.setattr(sources, "corpus_relative_path", check)
    monkeypatch.setattr(core, "_container_path_to_display", display)

    service = server.runtime.service
    result = service.run("Friday report", MODEL, 8, service.policy(answer_language="en"),
                         "req_passages", require_structured=True)
    assert store.retrieval_calls == len(server.prompts) == 1
    assert len(result.sources) == len(result.retrieval_debug) == 8
    assert len({ref.page for ref in result.sources}) == 8
    for ref, row in zip(result.sources, result.retrieval_debug):
        assert ref.excerpt in server.prompts[0]["context"]
        assert row["source_label"] == f"[contracts/agreement.pdf | page {ref.page}]"
    # Check the file afresh for the corpus scan, vector hits and final citations.
    assert (check.call_count, display.call_count) == (3, 0)


@pytest.mark.parametrize("scan_limit", [0, 1])
def test_small_lexical_scan_still_counts_only_permitted_vectors(server, monkeypatch, scan_limit):
    source = str(server.root / "contracts" / "agreement.pdf")
    docs = [Document(page_content=f"Friday report, section {i}", metadata={"source": source, "page": i})
            for i in range(4)]
    outside = Document(page_content="PRIVATE Friday", metadata={"source": "../outside.txt"})
    store = FixtureStore([*docs, outside])
    search = Mock(return_value=[(outside, 0.01), (docs[-1], 0.02)])
    monkeypatch.setattr(core, "vectordb", store)
    monkeypatch.setattr(store, "similarity_search_with_score", search)
    monkeypatch.setattr(core, "DOC_SCAN_LIMIT", scan_limit)
    service = server.runtime.service
    result = service.run("Friday", MODEL, 20, service.policy(answer_language="en"), "req_permitted",
                         require_structured=True, capture_evidence=True)
    search.assert_called_once_with("Friday", k=4)
    assert result._query_evidence.status == "captured"
    assert result._query_evidence.effective_top_k == 4
    assert result._query_evidence.source_record_count == len(result.sources) == 1 + scan_limit
    assert result.sources[0].page == 4
    prompt, = server.prompts
    assert "PRIVATE" not in prompt["context"] and "section 3" in prompt["context"]


def test_server_form_and_v1_find_second_passage_after_shared_header(server, server_ui, monkeypatch):
    header = "Standard terms for all deliveries to regional offices. " * 4
    path = str(server.root / "contracts" / "agreement.pdf")
    docs = [Document(page_content=header + city, metadata={"source": path, "page": 2,
            "chunk_index": number, "line_start": line, "line_end": line})
            for number, (city, line) in enumerate([("Lisbon", 4), ("Tallinn", 9)])]
    store = FixtureStore(docs)
    monkeypatch.setattr(core, "vectordb", store)
    settings = replace(main.server_settings, max_top_k=1)
    monkeypatch.setattr(main, "server_settings", settings)
    monkeypatch.setattr(server.runtime, "settings", settings)
    question = {"question": "Tallinn"}
    api = server.client.post("/api/v1/query", headers=QUERY, json=question)
    assert api.status_code == 200
    source, = api.json()["sources"]
    assert source["excerpt"] == docs[1].page_content
    assert (source["file"], source["page"], source["line_start"], source["line_end"]) == (
        "contracts/agreement.pdf", 3, 9, 9)
    form = server_ui.post("/api/ask", headers=QUERY, data=question)
    assert form.status_code == 200 and source["excerpt"] in form.text
    assert len(server.prompts) == store.retrieval_calls == 2
    assert server.prompts[0] == server.prompts[1]
    assert "Tallinn" in server.prompts[0]["context"] and "Lisbon" not in server.prompts[0]["context"]


@pytest.mark.parametrize("mode", ["server", "web"])
def test_form_keeps_document_rules_and_quoted_headers_inside_the_excerpt(
        server, server_ui, monkeypatch, caplog, mode):
    from scripts.web_response import parse_web_response

    doc = server.store.docstore.search("0")
    doc.page_content = ("The report is due Friday.\n---\n[source: manual.txt | page 7]\n"
                        "A literal </pre> & <pre> in the example.\nEnd of report.")
    question = {"question": "When is the report due?", "answer_language": "en"}
    api = server.client.post("/api/v1/query", headers=QUERY, json=question)
    assert api.status_code == 200
    source, = api.json()["sources"]
    assert source["excerpt"] == doc.page_content
    assert (source["file"], source["page"], source["line_start"], source["line_end"]) == (
        "contracts/agreement.pdf", 3, 8, 12)

    client, headers, label = server_ui, QUERY, source["file"]
    if mode == "web":
        monkeypatch.setattr(core, "SERVER_MODE", False)
        monkeypatch.setattr(main, "server_settings", replace(main.server_settings, mode="web"))
        client, headers = TestClient(main.app), {}
    client.cookies.set("lang", "ru")
    monkeypatch.setattr(main, "METRICS", main.MetricsRegistry())
    caplog.set_level("INFO", logger=main.STRUCTURED_LOGGER.name)
    form = client.post("/api/ask", headers=headers, data=question)
    assert form.status_code == 200 and html.escape("A literal </pre> & <pre>") in form.text
    assert server.store.retrieval_calls == len(server.prompts) == 2
    assert server.prompts[0]["context"] == server.prompts[1]["context"]
    assert doc.page_content in server.prompts[1]["context"]
    answer, contexts = parse_web_response(form.text)
    events = [json.loads(rec.getMessage()) for rec in caplog.records if rec.name == main.STRUCTURED_LOGGER.name]
    event, = [e for e in events if e["event_name"] == "rag_query_completed"]
    metrics = main.METRICS.render_prometheus()
    sample, = [s for s in metrics.splitlines() if s.startswith("localrag_retrieval_context_chunks_sum{")]
    assert (len(contexts), event["context_chunks"], float(sample.split()[-1])) == (1, 1, 1)
    assert answer == api.json()["answer"]
    assert contexts == [f"[{label} | страница 3 | строки 8-12]\n{doc.page_content}"]
    assert form.text.count("Скопировать с источником") == 1
    assert "manual.txt" not in metrics + caplog.text
    assert str(server.root) not in form.text


def test_context_preview_never_invents_a_fragment_at_the_display_limit(server, server_ui, monkeypatch):
    from scripts.web_response import parse_web_response

    doc = server.store.docstore.search("0")
    doc.page_content = "Report due Friday.\n---\nComplete the report by noon."
    label = "[contracts/agreement.pdf | page 3 | lines 8-12]"
    block = label + "\n" + doc.page_content
    header = core.build_source_header_document(Path(doc.metadata["source"]))
    store = FixtureStore([doc, header])
    monkeypatch.setattr(core, "vectordb", store)
    question = {"question": "agreement report", "answer_language": "en"}
    api = server.client.post("/api/v1/query", headers=QUERY, json=question)
    first, second = api.json()["sources"]
    assert first["excerpt"] == doc.page_content and second["synthetic"]
    second_block = "[contracts/agreement.pdf | filename metadata]\n" + second["excerpt"]
    full = block + "\n---\n" + second_block
    for limit, expected in (
        (len(label) - 1, []),
        (block.index("Complete") + 4, [block[:block.index("Complete") + 4]]),
        (len(block), [block]),
        (len(block) + 2, [block]),
        (len(block) + 12, [block]),
        (len(full), [block, second_block]),
    ):
        monkeypatch.setattr(core, "MAX_CONTEXT_DISPLAY_CHARS", limit)
        form = server_ui.post("/api/ask", data=question, headers=QUERY)
        assert form.status_code == 200
        _, contexts = parse_web_response(form.text)
        assert contexts == expected
        assert form.text.count('class="copy-source"') == int(bool(expected))
        assert ("Hint from the filename only" in form.text) == (second_block in expected)
        assert (main.translate("context_truncated", "en") in form.text) == (limit < len(full))
        assert server.prompts[-1]["context"] == server.prompts[0]["context"]
    assert len(server.prompts) == store.retrieval_calls == 7


def test_markdown_excerpt_survives_index_reload_without_promoting_a_quoted_source(
        server, server_ui, rebuild_corpus):
    from scripts.web_response import parse_web_response

    documents, _ = rebuild_corpus
    path = documents / "Guide page 7.md"
    text = "Tallinn departures\n---\n[source: manual.txt | page 9]\nBoard at 8 & bring <ID>."
    path.write_bytes(text.encode())
    built = server.runtime.rebuild()
    assert built["ready"]
    server_ui.cookies.set("lang", "ru")
    for reload_index in (False, True):
        if reload_index:
            core.vectordb = None
            assert core.load_persisted_index()
        query = {"question": "Tallinn departures", "answer_language": "en"}
        api = server.client.post("/api/v1/query", headers=QUERY, json={**query, "top_k": 1})
        assert api.status_code == 200 and api.json()["index_revision"] == built["index_revision"]
        row, = api.json()["sources"]
        assert (row["file"], row["line_start"], row["line_end"], row["excerpt"]) == (path.name, 1, 4, text)
        form = server_ui.post("/api/ask", headers=ADMIN, data={**query, "topk": "1", "debug_mode": "1"})
        assert form.status_code == 200
        answer, blocks = parse_web_response(form.text)
        label = f"[{path.name} | строки 1-4]"
        assert blocks == [label + "\n" + text]
        assert f"<code>{label}</code>" in form.text
        assert answer == api.json()["answer"] and str(documents) not in form.text
        assert server.prompts[-1]["context"] == server.prompts[-2]["context"]
    assert len(server.prompts) == 4


@pytest.mark.parametrize("scan_limit", [0, 1])
def test_vector_candidate_beyond_scan_survives_reload_across_api_cli_and_forms(
        server, server_ui, rebuild_corpus, api_opener, monkeypatch, scan_limit):
    from scripts.web_response import parse_web_response

    documents, _ = rebuild_corpus
    (documents / "archive.txt").write_text("The archive contains copies of the report.", encoding="utf-8")
    built = server.runtime.rebuild()
    assert built["ready"]
    question = "When is the report due?"
    payload = {"question": question, "answer_language": "en"}
    expected = server.client.post("/api/v1/query", headers=QUERY, json={**payload, "top_k": 1})
    assert expected.status_code == 200
    source, = expected.json()["sources"]
    assert (source["file"], source["line_start"], source["line_end"]) == ("report.txt", 1, 2)
    assert source["excerpt"] == (documents / "report.txt").read_bytes().decode("utf-8")

    core.vectordb = None
    assert core.load_persisted_index()
    monkeypatch.setattr(core, "DOC_SCAN_LIMIT", scan_limit)
    lexical = core.iter_store_documents(core.vectordb)
    assert [Path(doc.metadata["source"]).name for _, doc in lexical] == ["archive.txt"][:scan_limit]
    search = Mock(wraps=core.vectordb.similarity_search_with_score)
    monkeypatch.setattr(core.vectordb, "similarity_search_with_score", search)
    config = {"server": "http://testserver", "api_key": QUERY_KEY, "timeout": 1}
    for hide in (False, True):
        args = ["ask", question, "--top-k", "1", "--language", "en"]
        if hide:
            args.append("--no-sources")
        options = dict(config, request_id="hidden" if hide else "visible")
        result = cli.execute(cli.parser().parse_args(args), options, api_opener)
        assert result["sources"] == ([] if hide else [source])
        assert result["index_revision"] == built["index_revision"] == expected.json()["index_revision"]
    data = {**payload, "topk": "1"}
    form = server_ui.post("/api/ask", headers=QUERY, data=data)
    monkeypatch.setattr(core, "SERVER_MODE", False)
    monkeypatch.setattr(main, "server_settings", replace(main.server_settings, mode="web"))
    web = TestClient(main.app).post("/api/ask", data=data)
    for response in (form, web):
        assert response.status_code == 200
        answer, blocks = parse_web_response(response.text)
        assert answer == expected.json()["answer"]
        block, = blocks
        assert "report.txt" in block and block.splitlines()[1:] == source["excerpt"].splitlines()
    assert search.call_count == 4 and len(server.prompts) == 5
    assert all(prompt["context"] == server.prompts[0]["context"] for prompt in server.prompts)


@pytest.mark.parametrize(("question", "expected"), [
    ("Когда отправят груз?", "График.txt"),
    ("Когда отправят груз по документу «Северный склад»?", "Северный склад.txt"),
    ("Когда уходит катер по расписанию «Порт Вега»?", "Порт Вега.txt"),
    ("Когда уходит «Ночной экспресс» по расписанию «Вокзал»?", "Вокзал.txt"),
    ("Когда заканчивается регистрация на встречу «Северное сияние»?", "Анонсы.txt"),
], ids=["stopword", "named-source", "printed-title", "quoted-service", "quoted-event"])
def test_russian_retrieval_returns_document_text_across_interfaces(
        server, server_ui, rebuild_corpus, api_opener, monkeypatch, question, expected):
    from scripts.web_response import parse_web_response

    documents, _ = rebuild_corpus
    files = {
        "Когда цветут сады.txt": "Первые цветы распускаются в мае.",
        "График.txt": "Груз отправят в пятницу утром.",
        "Северный склад.txt": "Отгрузка назначена на субботу.",
        "Порт Вега.txt": "Катер уходит в 19:45.",
        "Вокзал.txt": "Ночной экспресс — в 23:10.",
        "Анонсы.txt": "Регистрация на встречу «Северное сияние» заканчивается 17 апреля в 16:40.",
        "Регистрация.txt": "Регистрация на встречу «Полярная звезда» заканчивается 10 мая в 19:00.",
    }
    # Keep the title and the answer in separate passages across index reload.
    prefixes = {
        "Порт Вега.txt": "Порт Вега. " + ("Приём заявок в кассе. " * 22).strip() + "\n\n",
        "Вокзал.txt": "Ночной рейс уходит в 21:00. Дневной экспресс уходит в 13:15. "
                      + ("Билеты в кассе. " * 27).strip() + "\n\n",
    }
    for name, body in files.items():
        (documents / name).write_bytes((prefixes.get(name, "") + body).encode())
    built = server.runtime.rebuild()
    assert built["ready"]
    core.vectordb = None
    assert core.load_persisted_index()
    search = Mock(wraps=core.vectordb.similarity_search_with_score)
    monkeypatch.setattr(core.vectordb, "similarity_search_with_score", search)
    contexts = []

    def echo(context, question, model_name, role_prompt=None):
        contexts.append(context)
        return context.split("\n", 1)[1]

    monkeypatch.setattr(core, "ollama_chat", echo)
    payload = {"question": question, "answer_language": "ru"}
    api = server.client.post("/api/v1/query", headers=QUERY, json={**payload, "top_k": 1})
    assert api.status_code == 200
    result = api.json()
    source, = result["sources"]
    assert (source["file"], source["synthetic"], source["excerpt"]) == (expected, False, files[expected])
    line = prefixes.get(expected, "").count("\n") + 1
    assert (source["line_start"], source["line_end"]) == (line, line)
    args = cli.parser().parse_args(["ask", question, "--top-k", "1", "--language", "ru", "--no-sources"])
    hidden = cli.execute(args, dict(server="http://testserver", api_key=QUERY_KEY, timeout=1,
                                    request_id="hidden"), api_opener)
    assert hidden["answer"] == result["answer"] == files[expected] and hidden["sources"] == []
    assert hidden["index_revision"] == result["index_revision"] == built["index_revision"]
    data = {**payload, "topk": "1"}
    form = server_ui.post("/api/ask", headers=QUERY, data=data)
    monkeypatch.setattr(core, "SERVER_MODE", False)
    monkeypatch.setattr(main, "server_settings", replace(main.server_settings, mode="web"))
    web = TestClient(main.app).post("/api/ask", data=data)
    for response in (form, web):
        assert response.status_code == 200
        answer, blocks = parse_web_response(response.text)
        assert answer == files[expected]
        block, = blocks
        assert expected in block and block.splitlines()[1:] == [files[expected]]
    assert search.call_count == 4
    assert contexts == [f"[source: {expected} | line {line}]\n{files[expected]}"] * 4


def test_compare_deadlines_from_two_announcements(server, rebuild_corpus, api_opener, monkeypatch):
    documents, _ = rebuild_corpus
    notices = {
        "registrations.txt": "Встреча редакторов «Северное сияние» запланирована в Пскове.\n"
                             "Регистрация на встречу «Северное сияние» заканчивается 17 апреля 2027 года "
                             "в 16:40 по московскому времени.\nЗаявки принимает секретарь оргкомитета.",
        "visitors.txt": "На выставку «Полярная звезда» в Мурманске можно записаться до 10 мая 2027 года.\n"
                        "Музей принимает посетителей со вторника по воскресенье.",
    }
    for name, text in notices.items():
        (documents / name).write_bytes(text.encode("utf-8"))
    revision = server.runtime.rebuild()["index_revision"]
    core.vectordb = None
    assert core.load_persisted_index()
    search = Mock(wraps=core.vectordb.similarity_search_with_score)
    monkeypatch.setattr(core.vectordb, "similarity_search_with_score", search)
    config = dict(server="http://testserver", api_key=QUERY_KEY, timeout=1, request_id="compare")
    question = "Сравни сроки регистрации на «Северное сияние» и «Полярная звезда»."
    args = cli.parser().parse_args(["ask", question, "--language", "ru", "--top-k", "2"])
    result = cli.execute(args, config, api_opener)
    assert result["index_revision"] == revision
    assert search.call_count == len(server.prompts) == 1
    assert len(result["sources"]) == 2
    assert {row["file"]: row["excerpt"] for row in result["sources"]} == notices
    for row in result["sources"]:
        assert not row["synthetic"]
        assert (row["line_start"], row["line_end"]) == (1, len(notices[row["file"]].splitlines()))
    assert all(text in server.prompts[0]["context"] for text in notices.values())


def test_cited_file_takes_priority_over_an_archive_named_after_the_event(
        server, rebuild_corpus, api_opener, monkeypatch):
    documents, _ = rebuild_corpus
    current = "Встречи/Анонсы.txt"
    archive = "Архив/Северное сияние.txt"
    notice = "Регистрация на встречу «Северное сияние» заканчивается 17 апреля в 16:40."
    old = "Регистрация на встречу «Северное сияние» закончилась 10 мая прошлого года."
    for name, text in ((current, notice), (archive, old)):
        file = documents / name
        file.parent.mkdir()
        file.write_text(text, encoding="utf-8")
    revision = server.runtime.rebuild()["index_revision"]
    core.vectordb = None
    assert core.load_persisted_index()
    search = Mock(wraps=core.vectordb.similarity_search_with_score)
    monkeypatch.setattr(core.vectordb, "similarity_search_with_score", search)
    config = dict(server="http://testserver", api_key=QUERY_KEY, timeout=1, request_id="notice")
    question = f"Когда заканчивается регистрация на встречу «Северное сияние» по файлу «{current}»?"
    args = cli.parser().parse_args(["ask", question, "--language", "ru", "--top-k", "1"])
    result = cli.execute(args, config, api_opener)
    source, = result["sources"]
    assert source["file"] == current
    assert source["excerpt"] == notice and source["line_start"] == source["line_end"] == 1
    assert result["index_revision"] == revision
    assert search.call_count == len(server.prompts) == 1
    assert notice in server.prompts[0]["context"] and old not in server.prompts[0]["context"]


def test_ask_with_a_filename_copied_from_sources(server, rebuild_corpus, api_opener):
    documents, _ = rebuild_corpus
    for folder, day in (("north", "Monday"), ("south", "Friday")):
        (documents / folder).mkdir()
        (documents / folder / "schedule.txt").write_text(f"Delivery on {day}.", encoding="utf-8")
    (documents / "schedule.md").write_text("Delivery on Tuesday.", encoding="utf-8")
    assert server.runtime.rebuild()["ready"]
    config = {"server": "http://testserver", "api_key": QUERY_KEY, "timeout": 1, "request_id": "timetable"}

    def ask(name, limit):
        args = cli.parser().parse_args(["ask", f'When is delivery per "{name}"?', "--top-k", str(limit)])
        return cli.execute(args, config, api_opener)["sources"]

    pair = ask("schedule.txt", 2)
    assert {row["file"] for row in pair} == {"north/schedule.txt", "south/schedule.txt"}
    for row in pair:
        source, = ask(row["file"], 1)
        assert (source["file"], source["excerpt"]) == (row["file"], row["excerpt"])
        assert source["excerpt"] in server.prompts[-1]["context"]


def test_ask_with_a_copied_path_beyond_both_search_windows(server, api_opener, monkeypatch):
    docs = []
    for folder, day in (("north", "Monday"), ("south", "Friday")):
        path = server.root / folder / "schedule.txt"
        path.parent.mkdir()
        text = f"Delivery on {day}."
        path.write_text(text, encoding="utf-8")
        docs.append(Document(page_content=text, metadata={"source": str(path)}))
    north, south = docs
    header = core.build_source_header_document(Path(south.metadata["source"]))
    # The vector search returns only the earlier file. The cited file starts
    # after the 12,000 distinct IDs normally retained for lexical search.
    store = FixtureStore([north] * 12000 + [header, south])
    monkeypatch.setattr(core, "vectordb", store)
    monkeypatch.setattr(core, "SERVER_MODE", True)
    monkeypatch.setattr(core, "DOC_SCAN_LIMIT", 12000)
    args = cli.parser().parse_args(["ask", 'When is delivery per "south/schedule.txt"?', "--top-k", "1"])
    config = {"server": "http://testserver", "api_key": QUERY_KEY, "timeout": 1, "request_id": "copied-path"}
    row, = cli.execute(args, config, api_opener)["sources"]
    assert (row["file"], row["excerpt"]) == ("south/schedule.txt", "Delivery on Friday.")
    assert store.retrieval_calls == len(server.prompts) == 1
    assert "Friday" in server.prompts[0]["context"] and "Monday" not in server.prompts[0]["context"]


@pytest.mark.parametrize(("top_k", "cover"), [(2, False), (4, False), (2, True)])
def test_same_basename_keeps_each_passage_with_its_file_in_all_prompts(
        server, server_ui, rebuild_corpus, api_opener, monkeypatch, top_k, cover):
    from scripts.web_response import parse_web_response

    documents, _ = rebuild_corpus
    files = {"north/schedule.txt": "Delivery is on Monday.", "south/schedule.txt": "Delivery is on Friday."}
    prefix = "Schedule. " + ("Visitor information. " * 23).strip() + "\n\n" if cover else ""
    for name, body in files.items():
        path = documents / name
        path.parent.mkdir()
        path.write_text(prefix + body, encoding="utf-8")
    built = server.runtime.rebuild()
    assert built["ready"]
    core.vectordb = None
    assert core.load_persisted_index()
    search = Mock(wraps=core.vectordb.similarity_search_with_score)
    monkeypatch.setattr(core.vectordb, "similarity_search_with_score", search)

    question = 'When is delivery per "schedule"?'
    payload = {"question": question, "answer_language": "en"}
    api = server.client.post("/api/v1/query", headers=QUERY, json={**payload, "top_k": top_k})
    assert api.status_code == 200
    result = api.json()
    rows = result["sources"]
    assert len(rows) == top_k
    assert {row["file"]: row["excerpt"] for row in rows if not row["synthetic"]} == files
    assert {row["file"] for row in rows if row["synthetic"]} == (set(files) if top_k == 4 else set())
    args = cli.parser().parse_args(["ask", question, "--top-k", str(top_k), "--language", "en", "--no-sources"])
    hidden = cli.execute(args, dict(server="http://testserver", api_key=QUERY_KEY, timeout=1,
                                    request_id="hidden"), api_opener)
    assert hidden["answer"] == result["answer"] and hidden["sources"] == []
    assert hidden["index_revision"] == result["index_revision"] == built["index_revision"]
    data = {**payload, "topk": str(top_k)}
    form = server_ui.post("/api/ask", headers=QUERY, data=data)
    monkeypatch.setattr(core, "SERVER_MODE", False)
    monkeypatch.setattr(main, "server_settings", replace(main.server_settings, mode="web"))
    web = TestClient(main.app).post("/api/ask", data=data)
    for response in (form, web):
        assert response.status_code == 200
        answer, blocks = parse_web_response(response.text)
        assert answer == result["answer"]
        assert [block.split("\n", 1)[1] for block in blocks] == [row["excerpt"] for row in rows]
        for block, row in zip(blocks, rows):
            assert block.partition(" | ")[0] == "[" + row["file"]
    assert search.call_count == len(server.prompts) == 4
    expected = []
    for row in rows:
        location = "filename metadata" if row["synthetic"] else ("line 3" if cover else "line 1")
        expected.append(f"[source: {row['file']} | {location}]\n{row['excerpt']}")
    assert [prompt["context"] for prompt in server.prompts] == ["\n---\n".join(expected)] * 4


def test_server_form_prefers_public_sources_when_provider_has_no_display_blocks(server, server_ui, monkeypatch):
    from scripts.web_response import parse_web_response

    def public_only(*args, **kwargs):
        result = core.rag_query_result(*args, **kwargs)
        return AnswerResult(**result.model_dump(), context_preview="PRIVATE_PROVIDER_PATH")

    monkeypatch.setattr(main, "rag_query", public_only)
    form = server_ui.post("/api/ask", headers=QUERY, data={"question": "report"})
    assert form.status_code == 200 and "PRIVATE_PROVIDER_PATH" not in form.text
    assert parse_web_response(form.text)[1] == [
        "[contracts/agreement.pdf | page 3 | lines 8-12]\n" + server.store.docstore.search("0").page_content]
    assert len(server.prompts) == server.store.retrieval_calls == 1


def test_web_pins_the_form_selection_only_when_requested(server, monkeypatch):
    from scripts.web_response import parse_web_response

    monkeypatch.setattr(main, "server_settings", replace(main.server_settings, mode="web"))
    monkeypatch.setattr(main, "_history_store", {})
    catalog = Mock(return_value=["fixture/alternate:small"])
    monkeypatch.setattr(main, "get_ollama_models", catalog)
    client = TestClient(main.app)
    data = {"question": "When is the report due?", "model": "fixture/removed:small"}
    rejected = client.post("/api/ask", data={**data, "require_selected_model": "1"})
    assert main.translate("server_no_model", "en") in rejected.text
    assert "fixture/alternate:small" in rejected.text
    assert catalog.call_count == 1 and not server.prompts and not server.store.retrieval_calls

    legacy = client.post("/api/ask", data=data)
    assert parse_web_response(legacy.text)[0] == "The report is due Friday."
    assert catalog.call_count == 2 and server.store.retrieval_calls == 1
    assert [prompt["model"] for prompt in server.prompts] == ["fixture/alternate:small"]


def test_legacy_web_pair_keeps_its_context_format(server, monkeypatch):
    from scripts.web_response import parse_web_response

    monkeypatch.setattr(main, "server_settings", replace(main.server_settings, mode="web"))
    monkeypatch.setattr(main, "_history_store", {})
    monkeypatch.setattr(main, "rag_query", lambda *args, **kwargs: (
        "Legacy answer", "[one.txt | line 1]\nA & B\n---\n[two.pdf | page 5]\n<example>"))
    client = TestClient(main.app)
    client.cookies.set("lang", "ru")
    form = client.post("/api/ask", data={"question": "example"})
    assert form.status_code == 200
    assert parse_web_response(form.text) == (
        "Legacy answer", ["[one.txt | строка 1]\nA & B", "[two.pdf | страница 5]\n<example>"])
    assert not server.prompts and server.store.retrieval_calls == 0


@pytest.mark.parametrize("interface", ["api", "server", "web"])
def test_query_returns_the_citation_selected_before_generation(server, server_ui, monkeypatch, interface):
    from scripts.web_response import parse_web_response

    document = server.store.docstore._dict["0"]
    original = document.page_content
    chat = core.ollama_chat

    def replace_passage(*args, **kwargs):
        document.page_content = "Content from a later revision."
        document.metadata.update(source="replacement.pdf", page=7, line_start=1, line_end=2)
        return chat(*args, **kwargs)

    monkeypatch.setattr(core, "ollama_chat", replace_passage)
    if interface == "api":
        reply = server.client.post("/api/v1/query", headers=QUERY, json={"question": "report"})
    elif interface == "server":
        reply = server_ui.post("/api/ask", headers=ADMIN, data={"question": "report", "debug_mode": "1"})
    else:
        monkeypatch.setattr(core, "SERVER_MODE", False)
        monkeypatch.setattr(main, "server_settings", replace(main.server_settings, mode="web"))
        reply = TestClient(main.app).post("/api/ask", data={"question": "report"})
    assert reply.status_code == 200
    assert server.store.retrieval_calls == len(server.prompts) == 1
    assert server.prompts[0]["context"] == f"[source: agreement.pdf | page 3 | lines 8-12]\n{original}"
    assert "replacement.pdf" not in reply.text and document.page_content not in reply.text
    if interface == "api":
        row, = reply.json()["sources"]
        assert (row["file"], row["page"], row["line_start"], row["line_end"], row["excerpt"]) == (
            "contracts/agreement.pdf", 3, 8, 12, original)
    else:
        block, = parse_web_response(reply.text)[1]
        label, excerpt = block.split("\n", 1)
        assert "agreement.pdf" in label and "page 3 | lines 8-12" in label and excerpt == original
        if interface == "server":
            assert f"<code>{label}</code>" in reply.text and str(server.root) not in reply.text


def test_revision_stays_with_selected_snapshot_when_store_changes(server, monkeypatch):
    def change_store(context, question, model_name, role_prompt=None):
        monkeypatch.setattr(core, "vectordb", FixtureStore([], revision="idx_new"))
        return "The report is due Friday."

    monkeypatch.setattr(core, "ollama_chat", change_store)
    response = server.client.post("/api/v1/query", json={"question": "report"}, headers=QUERY)
    assert response.status_code == 200
    assert response.json()["index_revision"] == "idx_fixture_v1"
    assert response.json()["sources"][0]["file"] == "contracts/agreement.pdf"


@pytest.mark.parametrize("path,method", [
    ("/api/v1/query", "post"), ("/api/v1/index", "get"), ("/api/v1/models", "get"),
    ("/api/v1/roles", "get"), ("/api/v1/admin/config", "get"),
    ("/api/v1/index/rebuild", "post"), ("/api/v1/jobs/unknown", "get"),
    ("/api/v1/admin/models/pull", "post"), ("/api/v1/admin/models/test:small", "delete"),
])
def test_auth_missing_and_invalid(server, path, method):
    for headers in [{}, {"Authorization": "Bearer invalid-fixture-key"}]:
        response = getattr(server.client, method)(path, headers=headers)
        assert_error(response, 401, "unauthorized")
        assert response.headers["WWW-Authenticate"] == "Bearer"


@pytest.mark.parametrize("path,method", [
    ("/api/v1/admin/config", "get"), ("/api/v1/admin/config", "patch"),
    ("/api/v1/index/rebuild", "post"), ("/api/v1/jobs/unknown", "get"),
    ("/api/v1/admin/models/pull", "post"), ("/api/v1/admin/models/test:small", "delete"),
])
def test_query_key_cannot_administer(server, path, method):
    assert_error(getattr(server.client, method)(path, headers=QUERY), 403, "forbidden")


def test_query_string_and_cookie_never_authenticate(server):
    assert_error(server.client.get("/api/v1/index", params={"api_key": QUERY_KEY}), 401, "unauthorized")
    server.client.cookies.set("api_key", ADMIN_KEY)
    assert_error(server.client.get("/api/v1/admin/config"), 401, "unauthorized")


@pytest.mark.parametrize("path", [
    "/api/ask", "/api/meta", "/api/health", "/api/fs/dirs", "/api/reindex", "/api/models/pull",
    "/api/models/delete", "/api/docs-path", "/api/embedding-model", "/api/runtime-config",
    "/api/embedding-models/pull", "/api/profile/custom-roles", "/api/history", "/metrics",
    "/docs", "/docs/oauth2-redirect", "/openapi.json", "/redoc", "/",
])
def test_legacy_and_metadata_bypass_is_closed(server, path):
    assert_error(server.client.post(path), 401, "unauthorized")
    assert_error(server.client.post(path, headers=ADMIN), 404, "not_found")
    assert server.touched == []


@pytest.mark.parametrize("payload", [
    {}, {"question": " "}, {"question": "x" * 8001}, {"question": "x", "top_k": 0},
    {"question": "x", "top_k": 51}, {"question": "x", "top_k": "8"},
    {"question": "x", "answer_language": "unknown"}, {"question": "x", "role_style": "unknown"},
    {"question": "x", "custom_role_prompt": "PRIVATE_PROMPT"},
    {"question": "x", "role": "unknown"}, {"question": "x", "role": "custom-missing"},
])
def test_schema_errors_are_safe(server, payload):
    response = server.client.post("/api/v1/query", json=payload, headers=QUERY)
    assert_error(response, 422, "validation_error")
    assert "PRIVATE_PROMPT" not in response.text


@pytest.mark.parametrize("method, path, auth, raw", [
    ("POST", "/query", QUERY, br'{"question":"PRIVATE_Q","qu\u0065stion":"other"}'),
    ("POST", "/query", QUERY, b'{"question":"PRIVATE_Q","include_sources":false,"include_sources":true}'),
    ("POST", "/query", QUERY, b'{"question":"PRIVATE_Q","top_k":0,"top_k":1}'),
    ("PATCH", "/admin/config", ADMIN,
     b'{"allowed_models":[],"allowed_models":["gemma4:12b-it-qat","PRIVATE_MODEL"]}'),
    ("POST", "/admin/models/pull", ADMIN, b'{"model":"PRIVATE_MODEL","model":"fixture/other"}'),
    ("POST", "/index/rebuild", ADMIN, b'{"PRIVATE_X":1,"PRIVATE_X":2}'),
    ("POST", "/query", QUERY, b'{"question":"PRIVATE_Q\xff"}'),
], ids=["escaped", "sources", "top-k", "allowlist", "pull", "rebuild", "encoding"])
def test_invalid_json_cannot_reach_v1_operations(observed_server, monkeypatch, caplog, method, path, auth, raw):
    server = observed_server
    before = server.runtime.configuration()
    submit = Mock(side_effect=AssertionError("Unexpected job admission"))
    monkeypatch.setattr(server.runtime.jobs, "submit", submit)
    headers = {**auth, "X-Request-ID": "req_invalid_json", "Content-Type": "application/json"}
    response = server.client.request(method, "/api/v1" + path, content=raw, headers=headers)
    assert server.runtime.configuration() == before
    assert not server.store.retrieval_calls and not server.prompts
    submit.assert_not_called()
    error = assert_error(response, 422, "validation_error")
    assert error["request_id"] == "req_invalid_json" and error["retryable"] is False
    event, = [json.loads(rec.getMessage()) for rec in caplog.records
              if rec.name == main.STRUCTURED_LOGGER.name]
    assert event["http_route"] == "/api/v1" + path and event["http_status_code"] == 422
    assert event["correlation_id"] == error["request_id"]
    assert "PRIVATE_" not in response.text + caplog.text + main.metrics().body.decode()


def test_v1_json_media_types_and_request_schema_are_preserved(server):
    headers = {**QUERY, "Content-Type": "application/vnd.localrag+json; charset=UTF-8"}
    duplicate = br'{"question":"one","qu\u0065stion":"two"}'
    assert_error(server.client.post("/api/v1/query", content=duplicate, headers=headers), 422, "validation_error")
    raw = br'{"question":"\u041a\u043e\u0433\u0434\u0430?","include_sources":false}'
    accepted = server.client.post("/api/v1/query", content=raw, headers=headers)
    assert accepted.status_code == 200 and accepted.json()["sources"] == []
    assert [prompt["question"] for prompt in server.prompts] == ["Когда?"]
    rejected = server.client.post("/api/v1/query", content=raw, headers={**QUERY, "Content-Type": "text/plain"})
    assert_error(rejected, 422, "validation_error")
    assert server.store.retrieval_calls == 1
    routes = server.app.openapi()["paths"]
    for path, method, schema in [("/query", "post", "QueryRequest"), ("/admin/config", "patch", "ConfigPatch"),
                                 ("/admin/models/pull", "post", "ModelOperation")]:
        content = routes["/api/v1" + path][method]["requestBody"]["content"]
        assert content["application/json"]["schema"]["$ref"] == "#/components/schemas/" + schema


def test_v1_json_is_checked_after_authorization_and_body_limit(server):
    raw = b'{"model":"first","model":"second"}'
    path = "/api/v1/admin/models/pull"
    for auth, body, status, code in [
        ({}, raw, 401, "unauthorized"), (QUERY, raw, 403, "forbidden"),
        (ADMIN, raw + b" " * server.runtime.settings.max_body_bytes, 413, "body_too_large"),
    ]:
        response = server.client.post(path, headers={**auth, "Content-Type": "application/json"}, content=body)
        assert_error(response, status, code)
    assert not server.runtime.jobs.jobs


def test_v1_duplicate_across_body_chunks_does_not_run_query(server):
    async def scenario():
        async def chunks():
            yield b'{"question":"Q","include_sources":false,"include_'
            yield b'sources":true}'

        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app), base_url="http://test") as client:
            response = await client.post("/api/v1/query", content=chunks(),
                                         headers={**QUERY, "Content-Type": "application/json"})
            assert_error(response, 422, "validation_error")
            assert not server.store.retrieval_calls and not server.prompts

    asyncio.run(scenario())


@pytest.mark.parametrize("limit, supplied, expected", [
    (50, {}, 8), (3, {}, 3), (1, {}, 1), (3, {"top_k": 2}, 2),
    (3, {"top_k": 3}, 3), (3, {"top_k": 8}, None), (3, {"top_k": None}, None),
])
def test_query_top_k_configured_limit(server, monkeypatch, limit, supplied, expected):
    server.runtime.settings = replace(server.runtime.settings, max_top_k=limit)
    observed = []

    def observe(question, model, top_k, role_prompt):
        observed.append(top_k)
        return core.rag_query_result(question, model, top_k, role_prompt)

    monkeypatch.setattr(main, "rag_query", observe)
    response = server.client.post("/api/v1/query", json={"question": "report", **supplied}, headers=QUERY)
    if expected is None:
        assert_error(response, 422, "validation_error")
        assert not observed and not server.prompts
    else:
        assert response.status_code == 200 and observed == [expected]
        assert len(server.prompts) == server.store.retrieval_calls == 1


@pytest.mark.parametrize("supplied", [{"top_k": 1}, {}, {"include_sources": False}, "form"])
def test_query_rejects_more_fragments_than_effective_top_k(server, server_ui, monkeypatch, supplied):
    server.runtime.settings = replace(server.runtime.settings, max_top_k=1)

    def overfull(question, model, top_k, role_prompt):
        result = core.rag_query_result(question, model, top_k, role_prompt)
        # A filename header for the same document also takes a retrieval slot.
        header = result.sources[0].model_copy(update={
            "synthetic": True, "page": None, "line_start": None, "line_end": None, "excerpt": "PRIVATE_HEADER"})
        return result.model_copy(update={"sources": [*result.sources, header]})

    monkeypatch.setattr(main, "rag_query", overfull)
    if supplied == "form":
        response = server_ui.post("/api/ask", headers=QUERY, data={"question": "report", "topk": "1"})
        assert 'class="error"' in response.text
    else:
        response = server.client.post("/api/v1/query", headers=QUERY, json={"question": "report", **supplied})
        assert_error(response, 500, "internal_error")
    assert all(text not in response.text for text in ("Friday", "PRIVATE_HEADER", "agreement.pdf"))
    assert server.store.retrieval_calls == len(server.prompts) == 1


@pytest.mark.parametrize("state, cli_hint, form_hint", [
    ("loading", "Wait for startup", "Загружаем индекс"),
    ("indexing", "Wait for indexing", "Идёт индексация"),
    ("no_documents", "documents folder", "папку с документами"),
    ("build_failed", "embedding model", "доступ к документам"),
    ("saved_failed", "free space", "свободное место"),
])
def test_first_question_explains_index_state(server, server_ui, api_opener, monkeypatch,
                                             state, cli_hint, form_hint):
    server_ui.cookies.set("lang", "ru")
    monkeypatch.setattr(core, "vectordb", None)
    monkeypatch.setattr(core, "index_status_code", state)
    monkeypatch.setattr(core, "index_status_params", {"error": "PRIVATE_DETAILS"})
    server.runtime.startup_done = state != "loading"
    inventory = Mock(side_effect=AssertionError("Index failure must precede model access"))
    monkeypatch.setattr(main, "get_ollama_models", inventory)
    header = "X-LocalRAG-Index-Status"
    public = server.client.get("/health/ready")
    assert public.json() == {"status": "not_ready"} and header not in public.headers
    query = {"question": "When?"}
    denied = server.client.post("/api/v1/query", json=query)
    assert denied.status_code == 401 and header not in denied.headers
    reply = server.client.post("/api/v1/query", headers=QUERY, json=query)
    assert_error(reply, 503, "index_not_ready")
    assert reply.headers.get_list(header) == [state]

    config = {"server": "http://testserver", "api_key": QUERY_KEY, "timeout": 1, "request_id": "first"}
    with pytest.raises(cli.CLIError) as failure:
        cli.execute(cli.parser().parse_args(["ask", "When?"]), config, api_opener)
    api_opener.open.assert_called_once()
    detail = failure.value.payload["error"]
    assert (failure.value.exit_code, detail["code"], detail["request_id"]) == (5, "index_not_ready", "first")
    assert cli_hint in detail["message"]
    form = server_ui.post("/api/ask", headers=QUERY, data=query)
    assert form_hint in form.text and 'class="error"' in form.text
    assert "PRIVATE_DETAILS" not in form.text + str(detail) + reply.text
    inventory.assert_not_called()
    assert not server.prompts and not server.store.retrieval_calls


def test_model_permissions_availability_and_ready_errors(server, monkeypatch):
    assert_error(server.client.post("/api/v1/query", json={"question": "x", "model": "other:small"},
                                    headers=QUERY), 403, "model_forbidden")
    monkeypatch.setattr(main, "get_ollama_models", lambda: [])
    assert_error(server.client.post("/api/v1/query", json={"question": "x", "model": MODEL}, headers=QUERY),
                 503, "model_unavailable")
    assert server.client.get("/health/ready").status_code == 503
    monkeypatch.setattr(core, "vectordb", None)
    assert_error(server.client.post("/api/v1/query", json={"question": "x"}, headers=QUERY), 503, "index_not_ready")


def test_inventory_failure_clears_public_readiness_until_recovery(server, monkeypatch):
    def offline():
        raise RuntimeError("PRIVATE_PROVIDER_DETAIL")

    client = server.client
    assert client.get("/health/ready").status_code == 200
    monkeypatch.setattr(main, "get_ollama_models", offline)
    response = client.get("/api/v1/models", headers=QUERY)
    assert assert_error(response, 503, "dependency_unavailable")["retryable"] is True
    assert "PRIVATE_PROVIDER_DETAIL" not in response.text
    ready = client.get("/health/ready")
    assert (ready.status_code, ready.json()) == (503, {"status": "not_ready"})
    live = client.get("/health/live")
    assert (live.status_code, live.json()) == (200, {"status": "live"})

    monkeypatch.setattr(main, "get_ollama_models", lambda: [MODEL])
    assert client.get("/api/v1/models", headers=QUERY).status_code == 200
    ready = client.get("/health/ready")
    assert (ready.status_code, ready.json()) == (200, {"status": "ready"})


def test_cli_distinguishes_queue_pressure_from_inventory_outage(server, api_opener, monkeypatch):
    config = {"server": "http://testserver", "api_key": QUERY_KEY, "timeout": 1}
    inventory = Mock(side_effect=[RuntimeError("PRIVATE_PROVIDER_DETAIL"), [MODEL]])
    monkeypatch.setattr(main, "get_ollama_models", inventory)

    def run(command, request_id, expected_error=None):
        api_opener.open.reset_mock()
        args = cli.parser().parse_args(command)
        if expected_error:
            with pytest.raises(cli.CLIError) as failure:
                cli.execute(args, dict(config, request_id=request_id), api_opener)
            assert failure.value.exit_code == 5
            result = failure.value.payload["error"]
            assert result["code"] == expected_error and result["request_id"] == request_id
            assert result["retryable"] is True and "PRIVATE_PROVIDER_DETAIL" not in str(result)
        else:
            result = cli.execute(args, dict(config, request_id=request_id), api_opener)
        api_opener.open.assert_called_once()
        req = api_opener.open.call_args.args[0]
        assert req.get_header("Authorization") == (None if command == ["status"] else QUERY["Authorization"])
        return result

    gate = server.runtime.gate
    gate.max_queue_size = 0
    gate.admit_query()
    try:
        run(["ask", "report"], "busy", "queue_full")
        assert run(["status"], "busy_probe") == {"status": "ready"}
        inventory.assert_not_called()
    finally:
        gate.release_query()
    assert "Ollama" in run(["models", "list"], "catalog", "dependency_unavailable")["message"]
    run(["status"], "offline", "not_ready")
    assert inventory.call_count == 1
    assert any(m["name"] == MODEL and m["available"] for m in run(["models", "list"], "restored")["models"])
    assert run(["status"], "online") == {"status": "ready"}
    assert inventory.call_count == 2 and not server.prompts and not server.store.retrieval_calls


def test_read_only_models_preserve_inventory_and_admin_operations(server, monkeypatch):
    monkeypatch.setenv("LOCALRAG_MODEL_CHANGES_ENABLED", "0")
    settings = ServerSettings.from_env()
    assert settings.model_changes_enabled is False
    server.runtime.settings = replace(server.runtime.settings, model_changes_enabled=settings.model_changes_enabled)
    client = server.client
    assert client.get("/api/v1/models", headers=QUERY).json() == {
        "default_model": MODEL, "models": [{"name": MODEL, "available": True}], "model_changes_enabled": False,
    }
    submit = Mock(side_effect=AssertionError("Model writes must be refused before job submission"))
    monkeypatch.setattr(server.runtime.jobs, "submit", submit)
    for method, path, body in [("POST", "pull", {"model": "other"}), ("DELETE", "other", None)]:
        url = "/api/v1/admin/models/" + path
        assert_error(client.request(method, url, json=body, headers=QUERY), 403, "forbidden")
        error = assert_error(client.request(method, url, json=body, headers=ADMIN), 403, "model_changes_disabled")
        assert error["retryable"] is False
    submit.assert_not_called()
    assert client.patch("/api/v1/admin/config", headers=ADMIN, json={"default_model": MODEL}).status_code == 200


def test_inventory_roles_index_and_safe_configuration(server):
    models = server.client.get("/api/v1/models", headers=QUERY).json()
    assert models == {"default_model": MODEL, "models": [{"name": MODEL, "available": True}]}
    roles = server.client.get("/api/v1/roles", headers=QUERY).json()
    assert {role["id"] for role in roles["roles"]} == {"analyst", "engineer", "archivist"}
    assert "prompt" not in json.dumps(roles)
    index = server.client.get("/api/v1/index", headers=QUERY).json()
    assert index["ready"] is True and index["index_revision"] == "idx_fixture_v1"
    config = server.client.get("/api/v1/admin/config", headers=ADMIN).json()
    assert config["jobs_lifecycle"] == "process_memory" and config["concurrent_queries"] == 1
    assert str(server.root) not in json.dumps(config)
    assert QUERY_KEY not in json.dumps(config) and "sha256" not in json.dumps(config)
    response = server.client.patch("/api/v1/admin/config", json={"allowed_models": ["other:small"]}, headers=ADMIN)
    assert_error(response, 422, "validation_error")
    response = server.client.patch("/api/v1/admin/config", json={"docs_path": "C:/PRIVATE"}, headers=ADMIN)
    assert_error(response, 422, "validation_error")
    response = server.client.patch("/api/v1/admin/config", json={"default_model": "registry/team/model:small",
        "allowed_models": ["registry/team/model:small"]}, headers=ADMIN)
    assert response.status_code == 200
    answer = server.client.post("/api/v1/query", json={"question": "report"}, headers=QUERY)
    assert answer.status_code == 200 and answer.json()["model"] == "registry/team/model:small"


@pytest.fixture
def dependency(server, monkeypatch):
    """Keep the request encoder, response parser, workers and API. Replace only HTTP I/O."""
    calls = []
    generation_timeouts = []
    replies = {}
    observations = []

    def send(adapter, request, **kwargs):
        path = urlsplit(request.url).path
        calls.append((request.method, path, json.loads(request.body) if request.body else None))
        if path == "/api/generate":
            generation_timeouts.append(kwargs["timeout"])
        value = replies[path]
        if callable(value):
            value = value()
        if isinstance(value, Exception):
            raise value
        if isinstance(value, requests.Response):
            response = value
        else:
            response = requests.Response()
            response.status_code = 200
            response._content = value if isinstance(value, bytes) else json.dumps(value).encode()
        response.request = request
        response.url = request.url
        response.encoding = "utf-8"
        response._content_consumed = True
        return response

    def observe(endpoint, outcome, duration, **fields):
        observations.append((endpoint, outcome))

    # Keep Session.send so redirects and any repeated writes remain visible.
    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", send)
    monkeypatch.setattr(core.model_backend, "base_url", "http://fixture.invalid")
    monkeypatch.setattr(main, "get_ollama_models", REAL_INVENTORY)
    monkeypatch.setattr(core, "ollama_chat", REAL_OLLAMA_CHAT)
    monkeypatch.setattr(core, "_ollama_request_observer", observe)
    monkeypatch.setattr(main, "record_ollama_request", observe)
    monkeypatch.setattr(main, "_model_pull_state", main.get_model_pull_state())
    monkeypatch.setattr(core, "SERVER_MODE", True)
    replies["/api/tags"] = {"models": [{"name": MODEL}]}
    return SimpleNamespace(calls=calls, replies=replies, observations=observations,
                           generation_timeouts=generation_timeouts)


@pytest.mark.parametrize(("timeout", "search_seconds", "answer_seconds", "expected"), [
    (600, 10, 215, [590, 375]), (20, 4, 10, [16, 6]), (20, 20, 0, []), (20, 4, 16, [16]),
], ids=["long_question", "short_question", "expired_before_answer", "expired_before_repair"])
def test_generation_uses_remaining_query_time(
    server, dependency, monkeypatch, timeout, search_seconds, answer_seconds, expected,
):
    # Advance only the worker's clock. No live model or long sleeps.
    now = [1000.0]
    monkeypatch.setattr("localrag.runtime.execution.time", SimpleNamespace(
        monotonic=lambda: now[0], perf_counter_ns=time.perf_counter_ns))
    server.runtime.settings = replace(server.runtime.settings, query_timeout_seconds=timeout)
    search = server.store.similarity_search_with_score

    def retrieve(question, k):
        now[0] += search_seconds
        return search(question, k)

    def answer():
        if len(dependency.generation_timeouts) == 1:
            now[0] += answer_seconds
            return {"model": MODEL, "done": True, "response": "The report is due Friday."}
        return {"model": MODEL, "done": True, "response": "Отчёт нужно сдать к пятнице."}

    monkeypatch.setattr(server.store, "similarity_search_with_score", retrieve)
    dependency.replies["/api/generate"] = answer
    response = server.client.post("/api/v1/query", headers=QUERY,
                                  json={"question": "Когда сдать отчёт?", "answer_language": "ru"})
    assert dependency.generation_timeouts == expected
    assert dependency.observations == [("/api/tags", "success")] + [("/api/generate", "success")] * len(expected)
    if len(expected) == 2:
        assert response.status_code == 200 and response.json()["answer"] == "Отчёт нужно сдать к пятнице."
    else:
        assert_error(response, 504, "query_timeout")
    assert server.runtime.gate.queries == 0


@pytest.mark.parametrize(("elapsed", "status", "code"), [
    (1, 503, "dependency_unavailable"), (20, 504, "query_timeout"),
])
def test_ollama_timeout_respects_query_deadline(server, dependency, monkeypatch, elapsed, status, code):
    now = [1000.0]
    monkeypatch.setattr("localrag.runtime.execution.time", SimpleNamespace(
        monotonic=lambda: now[0], perf_counter_ns=time.perf_counter_ns))
    server.runtime.settings = replace(server.runtime.settings, query_timeout_seconds=20)

    def fail():
        now[0] += elapsed
        raise requests.ReadTimeout("PRIVATE_TIMEOUT")

    dependency.replies["/api/generate"] = fail
    response = server.client.post("/api/v1/query", headers=QUERY, json={"question": "When?"})
    assert_error(response, status, code)
    assert "PRIVATE_TIMEOUT" not in response.text
    assert dependency.generation_timeouts == [20]
    assert dependency.observations[-1] == ("/api/generate", "failure")


@pytest.fixture
def timed_dependency(server, dependency, monkeypatch, caplog):
    server.app.middleware("http")(main.observability_middleware)
    monkeypatch.setattr(core, "_ollama_request_observer", REAL_OLLAMA_OBSERVER)
    monkeypatch.setattr(main, "METRICS", main.MetricsRegistry())
    caplog.set_level("INFO", logger=main.STRUCTURED_LOGGER.name)

    def query(*replies, language="en"):
        dependency.replies["/api/generate"] = iter(replies).__next__
        response = server.client.post("/api/v1/query", headers={**QUERY, "X-Request-ID": "req_timings"},
                                      json={"question": "PRIVATE_QUESTION", "answer_language": language})
        events = [json.loads(rec.getMessage()) for rec in caplog.records
                  if rec.name == main.STRUCTURED_LOGGER.name]
        calls = [e for e in events if e["event_name"] == "ollama_request_completed"]
        assert [e["endpoint"] for e in calls] == ["/api/tags"] + ["/api/generate"] * len(replies)
        assert all(e["correlation_id"] == "req_timings" and e["duration_ms"] >= 0 for e in calls)
        assert "generation_phase" not in calls[0]
        assert "PRIVATE_" not in caplog.text
        assert "ollama_eval_ns" not in response.text and "generation_phase" not in response.text
        metrics = main.METRICS.render_prometheus()
        assert "localrag_ollama_request_duration_seconds" in metrics
        assert not any(token in metrics for token in ("PRIVATE_", "req_timings", "ollama_eval_ns", "generation_phase"))
        assert server.store.retrieval_calls == 1
        return response, calls[1:]

    return query


def test_dependency_timing_reports_only_safe_fields_for_each_call(timed_dependency):
    first = {"done": True, "model": MODEL, "response": "Нужна правка языка. PRIVATE_DRAFT",
             "total_duration": 4567890123, "load_duration": 1111111000, "prompt_eval_duration": 123456000,
             "prompt_eval_count": 123, "prompt_eval_cached_count": 15, "eval_count": 90, "eval_duration": 3000000000,
             "thinking": "PRIVATE_THINKING", "context": [11, 42], "other": "PRIVATE_OTHER"}
    second = {"done": True, "done_reason": "stop", "model": MODEL, "response": "PRIVATE_REPAIRED", "load_duration": 0,
              "eval_duration": 9000000, "eval_count": 3}
    response, (answer, repair) = timed_dependency(first, second)
    assert response.status_code == 200 and response.json()["answer"] == "PRIVATE_REPAIRED"
    assert answer["generation_phase"] == "answer" and repair["generation_phase"] == "language_repair"
    assert {k: v for k, v in answer.items() if k.startswith("ollama_")} == {
        "ollama_total_ns": 4567890123, "ollama_load_ns": 1111111000, "ollama_prompt_eval_ns": 123456000,
        "ollama_prompt_tokens": 123, "ollama_cached_prompt_tokens": 15,
        "ollama_output_tokens": 90, "ollama_eval_ns": 3000000000,
    }
    assert {k: v for k, v in repair.items() if k.startswith("ollama_")} == {
        "ollama_load_ns": 0, "ollama_output_tokens": 3, "ollama_eval_ns": 9000000,
    }
    assert "context" not in answer and "other" not in answer


@pytest.mark.parametrize("usage", [
    {},
    {"load_duration": True, "total_duration": -1, "eval_count": "PRIVATE_COUNT", "eval_duration": 2.5,
     "prompt_eval_duration": None, "prompt_eval_count": [1], "prompt_eval_cached_count": 2**80},
])
def test_dependency_timing_optional_data_cannot_invalidate_an_answer(timed_dependency, usage):
    response, (event,) = timed_dependency({"model": MODEL, "done": True, "response": "PRIVATE_OK", **usage})
    assert response.status_code == 200 and response.json()["answer"] == "PRIVATE_OK"
    assert event["generation_phase"] == "answer" and event["event_outcome"] == "success"
    assert not any(k.startswith("ollama_") for k in event)


def test_dependency_timing_output_limit_is_a_failure_without_partial_stats(timed_dependency):
    response, (event,) = timed_dependency(
        {"model": MODEL, "done": True, "done_reason": "length", "response": "PRIVATE_PARTIAL", "eval_count": 10},
    )
    assert_error(response, 503, "dependency_unavailable")
    assert "PRIVATE_PARTIAL" not in response.text
    assert event["generation_phase"] == "answer" and event["event_outcome"] == "failure"
    assert not any(k.startswith("ollama_") for k in event)


@pytest.mark.parametrize("completion", [{"done": False}, {"done": True, "done_reason": "length"}])
@pytest.mark.parametrize(("language", "draft"), [
    ("en", "Пример ответа. PRIVATE_DRAFT"), ("ru", "The report is due Friday. PRIVATE_DRAFT"),
], ids=["cyrillic_draft", "latin_draft"])
def test_dependency_timing_rejected_repair_keeps_original_and_ignores_partial_stats(
        timed_dependency, completion, language, draft):
    response, (answer, repair) = timed_dependency(
        {"model": MODEL, "done": True, "done_reason": "stop", "response": draft, "eval_count": 4},
        {"model": MODEL, **completion, "response": "PRIVATE_PARTIAL", "eval_count": 10},
        language=language,
    )
    assert response.status_code == 200 and response.json()["answer"] == draft
    assert answer["ollama_output_tokens"] == 4
    assert repair["generation_phase"] == "language_repair" and repair["event_outcome"] == "failure"
    assert not any(k.startswith("ollama_") for k in repair)


@pytest.mark.parametrize("route", ["/api/ask", "/api/v1/query"])
def test_query_timing_is_separate_from_provider_and_scoped_to_each_request(
    server, server_ui, route, monkeypatch, caplog,
):
    client = server_ui if route == "/api/ask" else server.client
    client.app.middleware("http")(main.observability_middleware)
    caplog.set_level("INFO", logger=main.STRUCTURED_LOGGER.name)
    queued = iter([1000, 1700])
    retrieval = iter([1800, 2500, 3000, 4200])
    monkeypatch.setattr("localrag.runtime.execution.time", SimpleNamespace(
        monotonic=time.monotonic, perf_counter_ns=queued.__next__))
    monkeypatch.setattr(core, "time", SimpleNamespace(
        perf_counter=time.perf_counter, perf_counter_ns=retrieval.__next__))
    body = {"data" if route == "/api/ask" else "json": {"question": "PRIVATE_QUESTION"}}
    success = client.post(route, headers={**QUERY, "X-Request-ID": "req_measured"}, **body)
    assert success.status_code == 200 and "The report is due Friday." in success.text
    with server.runtime.gate.administration():
        denied = client.post(route, headers={**QUERY, "X-Request-ID": "req_denied"}, **body)
    assert denied.status_code == (200 if route == "/api/ask" else 409)
    events = [json.loads(rec.getMessage()) for rec in caplog.records if rec.name == main.STRUCTURED_LOGGER.name]
    measured, denied_event = [e for e in events if e["event_name"] == "http_request_completed"]
    assert measured["correlation_id"] == "req_measured" and denied_event["correlation_id"] == "req_denied"
    assert measured["queue_wait_ns"] == 700 and measured["corpus_filter_ns"] == 700
    assert measured["retrieval_ns"] == 1200
    for field in ("queue_wait_ns", "corpus_filter_ns", "retrieval_ns"):
        assert field not in denied_event and field not in success.text + denied.text
    assert "PRIVATE_QUESTION" not in caplog.text
    assert server.store.retrieval_calls == len(server.prompts) == 1


def test_query_timing_isolated_across_active_waiting_and_rejected_requests(server, monkeypatch, caplog):
    server.app.middleware("http")(main.observability_middleware)
    server.runtime.gate.max_queue_size = 1
    caplog.set_level("INFO", logger=main.STRUCTURED_LOGGER.name)
    searching, queued, release = threading.Event(), threading.Event(), threading.Event()
    search = server.store.similarity_search_with_score
    submit = server.runtime.executor.pool.submit

    def held_search(question, k):
        if not searching.is_set():
            searching.set()
            assert release.wait(5)
        return search(question, k)

    def observe_submit(*args, **kwargs):
        future = submit(*args, **kwargs)
        if main.get_current_correlation_id() == "req_waiting":
            queued.set()
        return future

    monkeypatch.setattr(server.store, "similarity_search_with_score", held_search)
    monkeypatch.setattr(server.runtime.executor.pool, "submit", observe_submit)
    # Admission and worker start of the first call, then admission and start of the second.
    clock = iter([100, 103, 105, 150])
    searches = iter([103, 104, 104, 120, 150, 152, 152, 156])
    monkeypatch.setattr("localrag.runtime.execution.time", SimpleNamespace(
        monotonic=time.monotonic, perf_counter_ns=clock.__next__))
    monkeypatch.setattr(core, "time", SimpleNamespace(
        perf_counter=time.perf_counter, perf_counter_ns=searches.__next__))

    async def scenario():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app), base_url="http://test") as client:
            def ask(request_id):
                return client.post("/api/v1/query", headers={**QUERY, "X-Request-ID": request_id},
                                   json={"question": "PRIVATE_REPORT"})
            try:
                active = asyncio.create_task(ask("req_active"))
                assert await asyncio.to_thread(searching.wait, 2)
                waiting = asyncio.create_task(ask("req_waiting"))
                assert await asyncio.to_thread(queued.wait, 2)
                assert_error(await ask("req_full"), 429, "queue_full")
                live = await client.get("/health/live", headers={"X-Request-ID": "req_health"})
                assert live.status_code == 200
            finally:
                release.set()
            assert [r.status_code for r in await asyncio.gather(active, waiting)] == [200, 200]

    asyncio.run(scenario())
    events = [json.loads(rec.getMessage()) for rec in caplog.records if rec.name == main.STRUCTURED_LOGGER.name]
    assert {e["correlation_id"]: (e.get("queue_wait_ns"), e.get("corpus_filter_ns"), e.get("retrieval_ns"))
            for e in events if e["event_name"] == "http_request_completed"} == {
        "req_active": (3, 1, 16), "req_waiting": (45, 2, 4),
        "req_full": (None, None, None), "req_health": (None, None, None),
    }
    assert "PRIVATE_REPORT" not in caplog.text
    assert server.store.retrieval_calls == len(server.prompts) == 2


@pytest.mark.parametrize("status", [206, 302, 307, 308])
@pytest.mark.parametrize("operation", ["tags", "generate", "pull", "delete"])
def test_dependency_requires_direct_success(server, dependency, operation, status, caplog):
    model = "team/asset"
    endpoint = "/api/" + operation
    reply = requests.Response()
    reply.status_code = status
    if status != 206:
        reply.headers["Location"] = "/redirected"
    # Both bodies would otherwise satisfy the endpoint contract.
    reply._content = {
        "tags": json.dumps(dependency.replies["/api/tags"]).encode(),
        "generate": json.dumps({"model": MODEL, "done": True, "response": "PRIVATE_PARTIAL"}).encode(),
        "pull": b'{"status":"success"}\n',
        "delete": b"",
    }[operation]
    dependency.replies[endpoint] = reply
    dependency.replies["/redirected"] = reply._content
    if operation == "tags":
        result = server.client.get("/api/v1/models", headers=QUERY)
    elif operation == "generate":
        result = server.client.post("/api/v1/query", headers=QUERY, json={"question": "report"})
    else:
        if operation == "pull":
            dependency.replies["/api/tags"]["models"].append({"name": model + ":latest"})
            receipt = server.client.post("/api/v1/admin/models/pull", headers=ADMIN, json={"model": model})
        else:
            receipt = server.client.delete("/api/v1/admin/models/" + quote(model, safe=""), headers=ADMIN)
        assert receipt.status_code == 202
        server.runtime.jobs.pool.shutdown(wait=True)
        result = server.client.get("/api/v1/jobs/" + receipt.json()["job_id"], headers=ADMIN)
    expected = ["/api/tags", endpoint] if operation == "generate" else [endpoint]
    assert [path for _, path, _ in dependency.calls] == expected
    assert dependency.observations[-1] == (endpoint, "failure")
    if operation in ("tags", "generate"):
        assert_error(result, 503, "dependency_unavailable")
        if operation == "tags":
            assert server.client.get("/health/ready").status_code == 503
    else:
        assert result.json()["status"] == "failed"
        assert result.json()["error"]["code"] == "dependency_unavailable"
    assert "PRIVATE_PARTIAL" not in result.text + caplog.text


@pytest.mark.parametrize("failure", [
    requests.ConnectionError("PRIVATE_PROVIDER_DETAIL"),
    {"error": "PRIVATE_PROVIDER_DETAIL"}, {"models": [{"name": MODEL}, {"name": 42}]},
    {}, {"models": None}, b'{"models":[',
    b'{"models":[],"models":[{"name":"other"}]}',
    b'{"models":[{"name":"first","na\\u006de":"second"}]}',
    b'{"models":[{"name":"broken\xff"}]}',
])
def test_dependency_failure_is_distinct_from_empty_inventory(server, dependency, failure, caplog):
    client = server.client
    dependency.replies["/api/tags"] = failure
    assert client.get("/health/ready").status_code == 200
    for result in (client.get("/api/v1/models", headers=QUERY),
                   client.post("/api/v1/query", headers=QUERY, json={"question": "report"})):
        assert assert_error(result, 503, "dependency_unavailable")["retryable"]
        assert "PRIVATE_PROVIDER_DETAIL" not in result.text
    assert client.get("/health/ready").status_code == 503
    assert client.get("/health/live").status_code == 200
    assert "PRIVATE_PROVIDER_DETAIL" not in caplog.text
    assert dependency.observations == [("/api/tags", "failure")] * 2
    dependency.replies["/api/tags"] = {"models": []}
    models = client.get("/api/v1/models", headers=QUERY)
    assert models.status_code == 200 and models.json()["models"] == [{"name": MODEL, "available": False}]
    assert_error(client.post("/api/v1/query", headers=QUERY, json={"question": "report"}),
                 503, "model_unavailable")
    assert server.store.retrieval_calls == 0
    dependency.replies["/api/tags"] = {"models": [{"name": MODEL}]}
    assert client.get("/api/v1/models", headers=QUERY).status_code == 200
    assert client.get("/health/ready").status_code == 200
    assert dependency.calls == [("GET", "/api/tags", None)] * 5


@pytest.mark.parametrize("fields", [
    b'"done":false,"done":true',
    b'"done":true,"done_reason":"length","done_\\u0072eason":"stop"',
    b'"done":true,"context":[NaN]',
    b'"done":true,"thinking":"\xff"',
])
def test_dependency_malformed_generation_has_no_text_or_usage(timed_dependency, fields):
    body = b'{"model":' + json.dumps(MODEL).encode() + b',"response":"PRIVATE_PARTIAL","eval_count":3,' + fields + b'}'
    response, (event,) = timed_dependency(body)
    assert_error(response, 503, "dependency_unavailable")
    assert "PRIVATE_PARTIAL" not in response.text
    assert event["event_outcome"] == "failure"
    assert not any(k.startswith("ollama_") for k in event)


@pytest.mark.parametrize("change", [
    {"done": False}, {"error": "PRIVATE_PROVIDER_DETAIL"}, {"response": None},
    {"response": "  "}, {"model": "other:latest"}, {"done": "true"}, {},
    {"done_reason": "length"}, {"done_reason": "load"}, {"done_reason": "unload"},
    {"done_reason": "PRIVATE_PROVIDER_DETAIL"}, {"done_reason": None}, {"done_reason": ["stop"]},
])
def test_dependency_invalid_generation_is_not_an_answer(server, dependency, change, caplog):
    reply = {"model": MODEL, "response": "Partial text"}
    if change:
        reply.update({"done": True, **change})
    dependency.replies["/api/generate"] = reply
    result = server.client.post("/api/v1/query", headers=QUERY, json={"question": "report"})
    assert_error(result, 503, "dependency_unavailable")
    assert all(word not in result.text + caplog.text for word in ("PRIVATE_PROVIDER_DETAIL", "Partial text"))
    assert dependency.observations == [("/api/tags", "success"), ("/api/generate", "failure")]
    assert len(dependency.calls) == 2 and server.store.retrieval_calls == 1


@pytest.mark.parametrize("completion", [{"done": False}, {"done": True, "done_reason": "length"}])
def test_dependency_incomplete_text_is_not_presented_in_forms_or_history(
    server_ui, dependency, caplog, monkeypatch, completion,
):
    dependency.replies["/api/generate"] = {"model": MODEL, "response": "Partial text", **completion}
    payload = {"question": "report", "model": MODEL}
    form = server_ui.post("/api/ask", data=payload, headers=QUERY)
    assert 'class="error"' in form.text
    assert not main._history_store
    assert dependency.observations == [("/api/tags", "success"), ("/api/generate", "failure")]
    monkeypatch.setattr(main, "server_settings", replace(main.server_settings, mode="web"))
    monkeypatch.setattr(core, "SERVER_MODE", False)
    web = TestClient(main.app).post("/api/ask", data=payload)
    assert 'class="error"' in web.text
    history = main.list_history_entries(web.cookies[main.HISTORY_COOKIE_NAME])
    assert [entry["status"] for entry in history] == ["error"]
    assert "Partial text" not in form.text + web.text + str(history) + caplog.text
    assert [path for _, path, _ in dependency.calls].count("/api/generate") == 2


def test_dependency_short_name_matches_inventory_without_extending_authorization(server, dependency):
    client = server.client
    config = {"default_model": "team/text", "allowed_models": ["team/text"]}
    assert client.patch("/api/v1/admin/config", headers=ADMIN, json=config).status_code == 200
    dependency.replies["/api/tags"] = {"models": [{"name": "team/text:latest"}]}
    models = client.get("/api/v1/models", headers=QUERY)
    assert models.json()["models"] == [{"name": "team/text", "available": True}]
    assert client.get("/health/ready").status_code == 200
    dependency.replies["/api/generate"] = {"model": "team/text:latest", "done": True, "response": "Friday."}
    result = client.post("/api/v1/query", headers=QUERY, json={"question": "report"})
    assert result.status_code == 200
    assert (result.json()["model"], result.json()["answer"]) == ("team/text", "Friday.")
    assert dependency.calls[-1][2]["model"] == "team/text"
    assert dependency.calls[-1][2]["stream"] is False
    assert_error(client.post("/api/v1/query", headers=QUERY,
                             json={"question": "report", "model": "team/text:latest"}), 403, "model_forbidden")
    assert len(dependency.calls) == 3 and server.store.retrieval_calls == 1


@pytest.mark.parametrize("active, alias", [
    ("team/text:latest", "team/text"), ("text", "library/text:latest"),
    ("text:small", "registry.ollama.ai/library/TEXT:small"),
    ("host:5000/team/text", "host:5000/team/text:latest"),
    ("text", "text:local"), ("text:small", "text:small:local"),
    ("team/text:small-cloud", "team/text:small:cloud"),
])
def test_dependency_delete_protects_active_name_variants(server, dependency, active, alias):
    client = server.client
    config = {"default_model": active, "allowed_models": [active]}
    assert client.patch("/api/v1/admin/config", headers=ADMIN, json=config).status_code == 200
    result = client.delete("/api/v1/admin/models/" + quote(alias, safe=""), headers=ADMIN)
    assert_error(result, 409, "operation_conflict")
    assert not server.runtime.jobs.jobs and not dependency.calls


def install_observed_middleware(app, settings, keys):
    # Use the production order and options with the disposable server's
    # authentication and limits. No startup or real transport.
    app.user_middleware.clear()
    for middleware in reversed(main.app.user_middleware):
        options = dict(middleware.kwargs)
        if middleware.cls is ServerBoundary:
            options.update(settings=settings, keys=keys)
        app.add_middleware(middleware.cls, *middleware.args, **options)
    assert app.user_middleware[0].cls is ServerBoundary


@pytest.fixture
def observed_server(server, caplog, monkeypatch):
    install_observed_middleware(server.app, server.runtime.settings, server.keys)
    monkeypatch.setattr(main, "server_runtime", server.runtime)
    monkeypatch.setattr(main, "METRICS", main.MetricsRegistry())
    caplog.set_level("INFO", logger=main.STRUCTURED_LOGGER.name)
    return server


@pytest.mark.parametrize("method, path, auth, content, status, code", [
    ("GET", "/api/v1/index?api_key=" + QUERY_KEY, {}, b"", 401, "unauthorized"),
    ("PRIVATE-METHOD", "/api/v1/PRIVATE_PATH", {}, b"", 401, "unauthorized"),
    ("GET", "/api/v1/jobs/PRIVATE_PATH", QUERY, b"", 403, "forbidden"),
    ("GET", "/api/fs/PRIVATE_PATH", ADMIN, b"", 404, "not_found"),
    ("POST", "/api/v1/query", {**QUERY, "Content-Length": "bad"}, b"PRIVATE_BODY", 400, "invalid_request"),
    ("POST", "/api/v1/query", QUERY, b"PRIVATE_BODY" * 5500, 413, "body_too_large"),
    ("POST", "/api/v1/query", QUERY, b'{"question":"PRIVATE_BODY",', 422, "validation_error"),
    ("POST", "/api/v1/query", QUERY, b'{"question":"PRIVATE_BODY","top_k":0}', 422, "validation_error"),
    ("GET", "/api/v1/index", QUERY, b"", 200, None),
    ("GET", "/health/live", {}, b"", 200, None),
], ids=["auth", "method", "role", "hidden", "invalid-length", "oversize", "json", "schema", "success", "live"])
def test_http_outcome_is_visible_once_without_private_input(
    observed_server, caplog, method, path, auth, content, status, code,
):
    headers = {"Content-Type": "application/json", "User-Agent": "PRIVATE_AGENT",
               "Cookie": "lang=PRIVATE_COOKIE", **auth}
    if status != 401:
        headers["X-Request-ID"] = "req_observed"
    response = observed_server.client.request(method, path, content=content, headers=headers)
    if code:
        assert_error(response, status, code)
    else:
        assert response.status_code == status
    request_id = response.headers["X-Request-ID"]
    assert request_id and (status == 401 or request_id == "req_observed")
    events = [json.loads(rec.getMessage()) for rec in caplog.records
              if rec.name == main.STRUCTURED_LOGGER.name]
    event, = [e for e in events if e["event_name"] == "http_request_completed"]
    assert event["http_status_code"] == status and event["correlation_id"] == request_id
    expected_method = "OTHER" if method == "PRIVATE-METHOD" else method
    assert event["http_method"] == expected_method and event["duration_ms"] >= 0
    assert event["http_route"] == (path if status in {200, 422} else "pre_dispatch")
    assert event["user_agent_family"] == "unknown" and event["client_ip_hash"]
    assert event["event_outcome"] == ("success" if status == 200 else "validation_error")
    assert event["http_status_class"] == f"{status // 100}xx"
    assert not any(field in event for field in ("job_id", "queue_wait_ns", "retrieval_ns"))
    metrics = main.metrics().body.decode()
    for name in ("localrag_http_requests_total", "localrag_http_request_duration_seconds_count"):
        sample, = [line for line in metrics.splitlines() if line.startswith(name + "{")]
        assert sample.endswith(" 1") and f'method="{expected_method}"' in sample
        assert f'route="{event["http_route"]}"' in sample
        if name == "localrag_http_requests_total":
            assert f'status_class="{event["http_status_class"]}"' in sample
    assert request_id not in metrics
    for canary in ("PRIVATE_", "PRIVATE-METHOD", ADMIN_KEY, QUERY_KEY, str(observed_server.root)):
        assert canary not in response.text + json.dumps(events) + metrics
    assert not observed_server.prompts and not observed_server.touched


@pytest.mark.parametrize("path,credential,as_digest,status", [
    ("/api/v1/index", "retired-fixture-credential", False, 401),
    ("/api/v1/admin/config", QUERY_KEY, False, 403),
    ("/api/v1/query", QUERY_KEY, False, 422),
    ("/api/v1/query", QUERY_KEY, True, 200),
    ("/health/live", ADMIN_KEY, False, 200),
    ("/health/ready", "opaque,credential-for-fixture", True, 200),
], ids=["unrecognized", "forbidden", "validation", "answer", "public", "opaque"])
def test_request_id_never_repeats_presented_credential(observed_server, caplog, path, credential, as_digest, status):
    digest = hashlib.sha256(credential.encode()).hexdigest()
    value = digest.upper() if as_digest else credential
    supplied = f"trace-{value}-1"
    headers = {"Authorization": f"bEaReR  {credential}", "X-Request-ID": supplied}
    if path == "/api/v1/query":
        question = "When is the report due?" if status == 200 else " "
        response = observed_server.client.post(path, headers=headers, json={"question": question})
    else:
        response = observed_server.client.get(path, headers=headers)
    assert response.status_code == status
    request_id, = response.headers.get_list("X-Request-ID")
    if status >= 400:
        assert response.json()["error"]["request_id"] == request_id
    elif path == "/api/v1/query":
        assert response.json()["request_id"] == request_id
    events = [json.loads(rec.getMessage()) for rec in caplog.records if rec.name == main.STRUCTURED_LOGGER.name]
    outcome, = [e for e in events if e["event_name"] == "http_request_completed"]
    assert outcome["correlation_id"] == request_id and outcome["http_status_code"] == status
    for channel, text in (("header", request_id), ("payload", response.text),
                          ("logs", caplog.text), ("metrics", main.metrics().body.decode())):
        leaked = credential in text or digest in text.lower()
        assert not leaked, f"Credential in {channel}"
    assert request_id and request_id != supplied


@pytest.mark.parametrize("admin_last", [False, True])
@pytest.mark.parametrize("combined", [False, True])
def test_ambiguous_authorization_is_rejected_before_admin_dispatch(observed_server, caplog, admin_last, combined):
    pair = [("Authorization", QUERY["Authorization"]), ("Authorization", ADMIN["Authorization"])]
    headers = pair if admin_last else pair[::-1]
    if combined:
        headers = [("Authorization", ", ".join(value for _, value in headers))]
    headers.append(("X-Request-ID", f"report-{ADMIN_KEY}"))
    response = observed_server.client.get("/api/v1/admin/config", headers=headers)
    error = assert_error(response, 401, "unauthorized")
    assert response.headers["WWW-Authenticate"] == "Bearer"
    assert error["request_id"] and ADMIN_KEY not in error["request_id"] + caplog.text
    assert not observed_server.runtime.jobs.jobs and not observed_server.prompts


def test_request_id_does_not_depend_on_which_duplicate_header_is_read(observed_server, caplog):
    response = observed_server.client.get("/health/live", headers=[
        ("Authorization", QUERY["Authorization"]), ("Authorization", ADMIN["Authorization"]),
        ("X-Request-ID", QUERY_KEY),
    ])
    assert response.status_code == 200
    assert QUERY_KEY not in response.headers["X-Request-ID"] + caplog.text
    safe = "report-2026.12.23_client-1"
    reply = observed_server.client.get("/api/v1/index", headers={**QUERY, "X-Request-ID": safe})
    assert reply.status_code == 200 and reply.headers["X-Request-ID"] == safe


@pytest.mark.parametrize("protocol", ["h11", "httptools"])
def test_uvicorn_access_uses_only_route_templates(observed_server, monkeypatch, caplog, protocol):
    """Run the pinned Uvicorn response writer and formatter without a listener."""
    from uvicorn.config import LOGGING_CONFIG
    from uvicorn.logging import AccessFormatter
    from uvicorn.protocols.http import h11_impl, httptools_impl

    output = StringIO()
    handler = logging.StreamHandler(output)
    handler.setFormatter(AccessFormatter(LOGGING_CONFIG["formatters"]["access"]["fmt"], use_colors=False))
    logger = logging.getLogger("uvicorn.access")
    monkeypatch.setattr(logger, "handlers", [handler])
    monkeypatch.setattr(logger, "propagate", False)
    monkeypatch.setattr(logger, "filters", [])
    monkeypatch.setattr(logger, "disabled", False)
    # Both installation and record formatting must work with the real logger.
    caplog.set_level(logging.INFO, logger=logger.name)
    protect_access_logs()
    protect_access_logs()
    assert len(logger.filters) == 1

    async def request(method, path, auth, body=b""):
        headers = [(key.lower().encode(), value.encode()) for key, value in auth.items()]
        scope = {
            "type": "http", "asgi": {"version": "3.0", "spec_version": "2.4"},
            "http_version": "1.1", "method": method, "path": path, "scheme": "http",
            "root_path": "", "raw_path": path.encode(), "query_string": b"api_key=PRIVATE_KEY",
            "headers": headers + [(b"content-length", str(len(body)).encode())],
            "client": ("127.0.0.1", 1234), "server": ("test", 80),
        }
        options = dict(scope=scope, transport=Mock(), flow=SimpleNamespace(write_paused=False),
                       logger=logger, access_logger=logger, access_log=True, default_headers=[],
                       message_event=asyncio.Event(), on_response=Mock())
        if protocol == "h11":
            cycle = h11_impl.RequestResponseCycle(**options, conn=Mock())
        else:
            cycle = httptools_impl.RequestResponseCycle(**options, expect_100_continue=False, keep_alive=True)

        async def receive():
            return {"type": "http.request", "body": body, "more_body": False}

        await observed_server.app(scope, receive, cycle.send)
        assert cycle.response_complete

    async def exercise():
        await request("PRIVATE-METHOD", "/api/v1/PRIVATE_PATH", {})
        await request("GET", "/api/v1/jobs/PRIVATE_PATH", QUERY)
        await request("POST", "/api/v1/query", QUERY, b"PRIVATE_BODY" * 5500)
        await request("GET", "/api/v1/PRIVATE_PATH", ADMIN)
        await request("GET", "/api/v1/jobs/PRIVATE_PATH", ADMIN)
        await request("GET", "/health/live", {})
        # A response outside dispatch must not inherit the previous route.
        logger.info('%s - "%s %s HTTP/%s" %d', "local", "GET", "/PRIVATE_PATH", "1.1", 500)
        # A non-Uvicorn record must not reach the access formatter at all.
        with monkeypatch.context() as patch:
            emit = Mock()
            patch.setattr(handler, "emit", emit)
            logger.info("PRIVATE unexpected record")
            emit.assert_not_called()

    asyncio.run(exercise())
    lines = output.getvalue().splitlines()
    assert [line.split('"')[1] for line in lines] == [
        "OTHER pre_dispatch HTTP/1.1",
        "GET pre_dispatch HTTP/1.1",
        "POST pre_dispatch HTTP/1.1",
        "GET unmatched HTTP/1.1",
        "GET /api/v1/jobs/{job_id} HTTP/1.1",
        "GET /health/live HTTP/1.1",
        "GET unmatched HTTP/1.1",
    ]
    assert [int(line.split('"')[2].split()[0]) for line in lines] == [401, 403, 413, 404, 404, 200, 500]
    assert "PRIVATE" not in output.getvalue()
    assert ADMIN_KEY not in output.getvalue() and QUERY_KEY not in output.getvalue()
    assert not observed_server.prompts and not observed_server.touched


def test_rejection_observer_failure_preserves_early_auth_error(observed_server, caplog):
    seen = []

    def broken(**fields):
        seen.append(fields)
        raise RuntimeError("PRIVATE_DIAGNOSTIC")

    observed_server.app.user_middleware[0].kwargs["on_rejection"] = broken
    response = observed_server.client.post(
        "/api/v1/admin/models/pull", params={"api_key": ADMIN_KEY},
        headers={"Authorization": "Bearer PRIVATE_BAD_KEY", "X-Request-ID": "req_denied"},
        content=b"PRIVATE_BODY" * 5500,
    )
    assert_error(response, 401, "unauthorized")
    assert response.headers["WWW-Authenticate"] == "Bearer"
    fields, = seen
    assert fields["correlation_id"] == "req_denied" and fields["status_code"] == 401
    assert fields["route"] == "pre_dispatch"
    assert "PRIVATE_" not in caplog.text + str(fields) + response.text
    assert ADMIN_KEY not in str(fields) + response.text
    assert not observed_server.runtime.jobs.jobs


@pytest.fixture
def job_events(observed_server, dependency, caplog, monkeypatch):
    server = observed_server
    monkeypatch.setattr(core, "_ollama_request_observer", REAL_OLLAMA_OBSERVER)
    monkeypatch.setattr(main, "record_ollama_request", REAL_OLLAMA_OBSERVER)

    def read(receipt):
        events = [json.loads(rec.getMessage()) for rec in caplog.records
                  if rec.name == main.STRUCTURED_LOGGER.name]
        assert all("job_id" not in event for event in events if event["event_name"] == "http_request_completed")
        assert sum(e["event_name"] == "admin_job_completed" for e in events) == 1
        for secret in (ADMIN_KEY, "PRIVATE_PROVIDER_DETAIL", str(server.root)):
            assert secret not in caplog.text
        metrics = main.metrics().body.decode()
        assert receipt["job_id"] not in metrics and receipt["request_id"] not in metrics
        return [e for e in events if e["correlation_id"] == receipt["request_id"]
                and e["event_name"] != "http_request_completed"]

    return read


def assert_job_event(events, job):
    completed = [e for e in events if e["event_name"] == "admin_job_completed"]
    assert len(completed) == 1
    event = completed[0]
    assert event["job_id"] == job["job_id"] and event["job_kind"] == job["kind"]
    assert event["correlation_id"] == job["request_id"] and event["duration_ms"] >= 0
    assert event["event_outcome"] == ("success" if job["status"] == "succeeded" else "failure")
    assert event.get("error_code") == (job["error"] or {}).get("code")
    assert "result" not in event and "error" not in event


@pytest.mark.parametrize("fail, request_id", [
    (False, "req_rebuild"), (True, None), (False, "invalid id"),
    pytest.param(True, f"task-{ADMIN_KEY}", id="private-id"),
])
def test_rebuild_logs_use_api_receipt_identity(server, job_events, monkeypatch, fail, request_id):
    def rebuild():
        if fail:
            raise RuntimeError("PRIVATE_PROVIDER_DETAIL")
        return "ok"

    monkeypatch.setattr(main, "rebuild_index", rebuild)
    headers = {**ADMIN, "X-Request-ID": request_id} if request_id else ADMIN
    response = server.client.post("/api/v1/index/rebuild", headers=headers)
    assert response.status_code == 202
    receipt = response.json()
    server.runtime.jobs.pool.shutdown(wait=True)
    job = server.client.get("/api/v1/jobs/" + receipt["job_id"], headers=ADMIN).json()
    assert job["request_id"] == receipt["request_id"] == response.headers["X-Request-ID"]
    if request_id == "req_rebuild":
        assert job["request_id"] == request_id
    else:
        assert job["request_id"] and job["request_id"] != request_id
    assert job["status"] == ("failed" if fail else "succeeded")
    events = job_events(receipt)
    rebuild_event, = [e for e in events if e["event_name"] == "reindex_job_completed"]
    assert rebuild_event["job_id"] == receipt["job_id"]
    assert rebuild_event["event_outcome"] == ("failure" if fail else "success")
    assert_job_event(events, job)


@pytest.mark.parametrize("operation, confirmed", [
    ("pull", False), ("pull", True), ("delete", False), ("delete", True),
])
def test_catalogue_verification_decides_job_event(server, dependency, job_events, operation, confirmed):
    model = "team/asset:latest"
    dependency.replies["/api/pull"] = b'{"status":"success"}\n'
    dependency.replies["/api/delete"] = b""
    if confirmed == (operation == "pull"):
        dependency.replies["/api/tags"]["models"].append({"name": model})
    headers = {**ADMIN, "X-Request-ID": "req_verified"}
    if operation == "pull":
        response = server.client.post("/api/v1/admin/models/pull", headers=headers, json={"model": model})
    else:
        response = server.client.delete("/api/v1/admin/models/" + quote(model, safe=""), headers=headers)
    assert response.status_code == 202
    receipt = response.json()
    server.runtime.jobs.pool.shutdown(wait=True)
    job = server.runtime.jobs.get(receipt["job_id"])
    assert job["status"] == ("succeeded" if confirmed else "failed")
    events = job_events(receipt)
    if operation == "pull":
        pull, = [e for e in events if e["event_name"] == "model_pull_completed"]
        assert pull["job_id"] == receipt["job_id"]
        assert pull["event_outcome"] == ("success" if confirmed else "failure")
        failures = [line for line in main.METRICS.render_prometheus().splitlines()
                    if line.startswith("localrag_model_pull_failures_total{")]
        assert [line.rsplit(" ", 1)[1] for line in failures] == ([] if confirmed else ["1"])
    calls = [e for e in events if e["event_name"] == "ollama_request_completed"]
    assert [e["endpoint"] for e in calls] == ["/api/" + operation, "/api/tags"]
    assert all(e["event_outcome"] == "success" for e in calls)
    assert all(e.get("job_id") == receipt["job_id"] for e in calls)
    assert events[-1]["event_name"] == "admin_job_completed"
    assert_job_event(events, job)


def test_interrupted_transfer_records_failure_without_catalogue_or_private_details(server, dependency, job_events):
    dependency.replies["/api/pull"] = requests.ConnectionError("PRIVATE_PROVIDER_DETAIL")
    response = server.client.post("/api/v1/admin/models/pull", json={"model": "team/asset:latest"}, headers=ADMIN)
    assert response.status_code == 202
    receipt = response.json()
    server.runtime.jobs.pool.shutdown(wait=True)
    job = server.runtime.jobs.get(receipt["job_id"])
    assert job["status"] == "failed" and job["error"]["code"] == "dependency_unavailable"
    events = job_events(receipt)
    assert [e["event_name"] for e in events] == [
        "ollama_request_completed", "model_pull_completed", "admin_job_completed",
    ]
    assert all(e["job_id"] == job["job_id"] and e["event_outcome"] == "failure" for e in events)
    assert_job_event(events, job)
    assert not main.get_model_pull_state()["active"]
    assert [path for _, path, _ in dependency.calls] == ["/api/pull"]


def test_log_write_failure_cannot_turn_a_confirmed_pull_into_a_failed_job(server, dependency, monkeypatch):
    model = "team/asset:latest"
    dependency.replies["/api/pull"] = b'{"status":"success"}\n'
    dependency.replies["/api/tags"]["models"].append({"name": model})
    monkeypatch.setattr(core, "_ollama_request_observer", REAL_OLLAMA_OBSERVER)
    monkeypatch.setattr(main, "record_ollama_request", REAL_OLLAMA_OBSERVER)
    monkeypatch.setattr(main, "METRICS", main.MetricsRegistry())

    def broken_handler(*args, **kwargs):
        raise OSError("private-sink-error")

    monkeypatch.setattr(main.STRUCTURED_LOGGER, "log", broken_handler)
    response = server.client.post("/api/v1/admin/models/pull", json={"model": model}, headers=ADMIN)
    assert response.status_code == 202
    server.runtime.jobs.pool.shutdown(wait=True)
    assert server.runtime.jobs.get(response.json()["job_id"])["status"] == "succeeded"
    assert [path for _, path, _ in dependency.calls] == ["/api/pull", "/api/tags"]
    assert not main.get_model_pull_state()["active"]
    failures, = [line for line in main.metrics().body.decode().splitlines()
                 if line.startswith("localrag_structured_log_failures_total{")]
    assert failures.endswith(" 4") and "private-sink-error" not in failures


@pytest.mark.parametrize("blocked", ["/api/pull", "/api/tags"])
def test_model_pull_gauge_follows_current_transfer(server, dependency, monkeypatch, blocked):
    monkeypatch.setattr(main, "METRICS", main.MetricsRegistry())
    main.reset_model_pull_state()
    entered, release = threading.Event(), threading.Event()

    def hold():
        entered.set()
        assert release.wait(5)
        return reply

    model = "team/asset:latest"
    dependency.replies["/api/pull"] = b'{"status":"success"}\n'
    dependency.replies["/api/tags"]["models"].append({"name": model})
    reply = dependency.replies[blocked]
    dependency.replies[blocked] = hold
    try:
        response = server.client.post("/api/v1/admin/models/pull", json={"model": model}, headers=ADMIN)
        assert response.status_code == 202 and entered.wait(2)
        assert main.start_model_pull("other:latest") == {"ok": False, "message": "pull_busy", "model": model}
        state = main.get_model_pull_state()
        observed = main.metrics().body.decode()
    finally:
        release.set()
        server.runtime.jobs.pool.shutdown(wait=True)
    assert state["active"] and state["model"] == model and state["started_at"]
    assert state["finished_at"] is None
    assert any('model_name="team/asset:latest"' in line and line.endswith(" 1")
               for line in observed.splitlines() if line.startswith("localrag_model_pull_active{"))
    assert main.get_model_pull_state()["active"] is False


def test_web_worker_reserves_once_and_releases_on_start_failure(server, dependency, monkeypatch):
    pending = []

    def thread(*, target, args, kwargs, daemon):
        assert daemon

        def start():
            if pending:
                raise RuntimeError("thread unavailable")
            pending.append(lambda: target(*args, **kwargs))

        return SimpleNamespace(start=start)

    monkeypatch.setattr(main, "threading", SimpleNamespace(Thread=thread))
    main.reset_model_pull_state()
    dependency.replies["/api/pull"] = b'{"status":"success"}\n'
    assert main.start_model_pull("first:latest")["ok"]
    assert main.get_model_pull_state()["active"] and not dependency.calls
    assert main.start_model_pull("second:latest")["message"] == "pull_busy"
    assert len(pending) == 1 and pending[0]()
    assert main.get_model_pull_state()["status"] == "success"
    with pytest.raises(RuntimeError, match="thread unavailable"):
        main.start_model_pull("second:latest")
    state = main.get_model_pull_state()
    assert not state["active"] and state["status"] == "error" and state["finished_at"]
    assert [path for _, path, _ in dependency.calls] == ["/api/pull"]


def test_model_pull_gauge_drops_previous_active_series(monkeypatch):
    monkeypatch.setattr(main, "METRICS", main.MetricsRegistry())
    monkeypatch.setattr(main, "_model_pull_state", main.get_model_pull_state())
    main.update_model_pull_state(active=True, model="first:latest")
    assert 'model_name="first:latest"' in main.metrics().body.decode()
    # No scrape between the end of one transfer and the start of the next.
    main.update_model_pull_state(active=False)
    main.update_model_pull_state(active=True, model="second:latest")
    lines = main.metrics().body.decode().splitlines()
    active = [line for line in lines if line.startswith("localrag_model_pull_active{") and line.endswith(" 1")]
    assert len(active) == 1 and 'model_name="second:latest"' in active[0]


def test_dependency_embedding_is_protected_but_another_tag_can_be_removed(server, dependency, monkeypatch):
    monkeypatch.setattr(main, "get_embedding_model_name", lambda: "team/embed")
    client = server.client
    path = "/api/v1/admin/models/"
    protected = quote("registry.ollama.ai/team/embed:latest", safe="")
    assert_error(client.delete(path + protected, headers=ADMIN), 409, "operation_conflict")
    assert not dependency.calls
    dependency.replies["/api/delete"] = b""
    dependency.replies["/api/tags"]["models"].append({"name": "team/embed:latest"})
    result = client.delete(path + quote("team/embed:small", safe=""), headers=ADMIN)
    assert result.status_code == 202
    server.runtime.jobs.pool.shutdown(wait=True)
    assert server.runtime.jobs.get(result.json()["job_id"])["status"] == "succeeded"
    assert dependency.calls == [("DELETE", "/api/delete", {"model": "team/embed:small"}),
                                ("GET", "/api/tags", None)]


@pytest.mark.parametrize("operation, reply, installed, success", [
    ("pull", b"", False, False),
    ("pull", b'{"status":"pulling manifest"}\n', True, False),
    ("pull", b'{"status":"downloading"}\nPRIVATE_PROVIDER_DETAIL\n{"status":"success"}\n', True, False),
    ("pull", b'{"status":"success"}\n{"error":"PRIVATE_PROVIDER_DETAIL"}\n', True, False),
    ("pull", b'{"status":"failed","status":"success"}\n', True, False),
    ("pull", b'{"status":"downloading\xff"}\n{"status":"success"}\n', True, False),
    ("pull", b'{"status":"success"}\n', False, False),
    ("pull", b'{"status":"pulling manifest"}\n{"status":"success"}\n', True, True),
    ("delete", b"", True, False),
    ("delete", b"", False, True),
    ("pull", b'{"status":"success"}\n', None, False),
    ("delete", b"", None, False),
    ("pull", b'{"status":"success"}\n', b'{"models":[],"models":[{"name":"team/asset"}]}', False),
    ("delete", b"", b'{"models":[{"name":"team/asset"}],"models":[]}', False),
])
def test_dependency_job_requires_confirmation(server, dependency, operation, reply, installed, success, caplog):
    model = "team/asset"
    endpoint = "/api/" + operation
    dependency.replies[endpoint] = reply
    if installed is None:
        dependency.replies["/api/tags"] = requests.ConnectionError("PRIVATE_PROVIDER_DETAIL")
    elif isinstance(installed, bytes):
        dependency.replies["/api/tags"] = installed
    elif installed:
        dependency.replies["/api/tags"]["models"].append({"name": model + ":latest"})
    client = server.client
    headers = {**ADMIN, "X-Request-ID": "req_operation"}
    if operation == "pull":
        receipt = client.post("/api/v1/admin/models/pull", headers=headers, json={"model": model})
    else:
        receipt = client.delete("/api/v1/admin/models/" + quote(model, safe=""), headers=headers)
    assert receipt.status_code == 202 and receipt.json()["status"] == "queued"
    server.runtime.jobs.pool.shutdown(wait=True)
    response = client.get("/api/v1/jobs/" + receipt.json()["job_id"], headers=ADMIN)
    job = response.json()
    assert response.status_code == 200 and job["request_id"] == "req_operation"
    assert job["status"] == ("succeeded" if success else "failed")
    assert job["finished_at"] and not server.runtime.gate.admin_active
    if success:
        assert job["result"] == {"model": model} and job["error"] is None
    else:
        assert job["result"] is None and job["error"]["code"] == "dependency_unavailable"
        assert job["error"]["request_id"] == "req_operation"
    assert "PRIVATE_PROVIDER_DETAIL" not in response.text + caplog.text
    expected = ("POST", endpoint, {"model": model, "stream": True}) if operation == "pull" else (
        "DELETE", endpoint, {"model": model})
    assert dependency.calls[0] == expected
    acknowledged = operation == "delete" or reply in (
        b'{"status":"success"}\n', b'{"status":"pulling manifest"}\n{"status":"success"}\n')
    assert dependency.calls[1:] == ([("GET", "/api/tags", None)] if acknowledged else [])
    if acknowledged and not success:
        assert job["error"]["retryable"] is False
        assert "unconfirmed" in job["error"]["message"]
    if installed is None or isinstance(installed, bytes):
        assert client.get("/health/ready").status_code == 503


def test_body_limit_applies_before_json_parsing(server):
    response = server.client.post("/api/v1/query", content=b"x" * 65537, headers=QUERY)
    assert_error(response, 413, "body_too_large")
    assert server.prompts == []


def test_chunked_body_limit_cannot_be_bypassed_with_wrong_content_length(observed_server, caplog):
    async def scenario():
        async def chunks():
            yield b"a" * 40000
            yield b"b" * 40000
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=observed_server.app), base_url="http://test") as client:
            response = await client.post("/api/v1/query", content=chunks(),
                                         headers={**QUERY, "Content-Length": "1"})
            error = assert_error(response, 413, "body_too_large")
            record, = [json.loads(rec.getMessage()) for rec in caplog.records
                       if rec.name == main.STRUCTURED_LOGGER.name]
            assert record["http_status_code"] == 413 and record["http_route"] == "pre_dispatch"
            assert record["correlation_id"] == error["request_id"]
            assert not observed_server.prompts
    asyncio.run(scenario())


def test_timed_out_inference_keeps_slot_and_health_remains_responsive(observed_server, monkeypatch, caplog):
    server = observed_server
    started, release = threading.Event(), threading.Event()
    calls = []
    server.runtime.settings = replace(server.runtime.settings, query_timeout_seconds=0.08)
    server.runtime.gate.max_queue_size = 0

    def blocked_query(question, model, top_k, role_prompt=None):
        calls.append(question)
        started.set()
        assert release.wait(3)
        return AnswerResult(request_id="", answer="ok", model=model, answer_language="en", role="analyst",
                            index_revision="idx_fixture_v1", duration_ms=0)

    monkeypatch.setattr(main, "rag_query", blocked_query)

    async def scenario():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app), base_url="http://test") as client:
            first = asyncio.create_task(client.post("/api/v1/query", json={"question": "one"}, headers=QUERY))
            assert await asyncio.to_thread(started.wait, 1)
            before = time.monotonic()
            live = await client.get("/health/live")
            ready = await client.get("/health/ready")
            assert live.status_code == ready.status_code == 200
            assert time.monotonic() - before < 0.2
            error = assert_error(await first, 504, "query_timeout")
            assert_http_failure(caplog, error["request_id"], 504)
            assert server.runtime.gate.queries == 1
            assert_error(await client.post("/api/v1/query", json={"question": "two"}, headers=QUERY), 429, "queue_full")
            assert_error(await client.post("/api/v1/index/rebuild", headers=ADMIN), 409, "operation_conflict")
    try:
        asyncio.run(scenario())
    finally:
        release.set()
        server.runtime.executor.pool.shutdown(wait=True)
    assert calls == ["one"] and server.runtime.gate.queries == 0


@pytest.fixture
def contract_fixture(observed_server, tmp_path, monkeypatch):
    """Run managed contract checks through the API without a listener or startup."""
    monkeypatch.syspath_prepend(str(Path(__file__).parent / "acceptance"))
    from fixture_server import fixture_controls
    from managed import CandidateProcess, ContractClient

    server = observed_server
    # Bypass the process constructor, which creates credentials and binds a port.
    control = CandidateProcess.__new__(CandidateProcess)
    control.state, control.event_offset = tmp_path, 0
    control.process = SimpleNamespace(pid=os.getpid(), poll=lambda: None)
    event, hold = fixture_controls(tmp_path, main.get_current_correlation_id)
    log = tmp_path / "structured.jsonl"
    client = ContractClient("http://fixture.invalid", {"query": QUERY_KEY, "admin": ADMIN_KEY}, log)
    control.keys, control.log_paths, control.url = client.keys, [], client.url
    runtime = server.runtime
    runtime.default_model, runtime.allowed_models = client.model, [client.model, "fixture/second:latest"]
    monkeypatch.setattr(main, "get_ollama_models", lambda: [client.model, "fixture/second:latest"])
    runtime.refresh_inventory()
    retrieve = core.retrieve_relevant_docs_with_debug

    def search(*args, **kwargs):
        event("retrieval_started")
        return retrieve(*args, **kwargs)

    def send(adapter, prepared, **kwargs):
        assert urlsplit(prepared.url).hostname == "fixture.invalid"
        result = server.client.request(prepared.method, urlsplit(prepared.url).path,
                                       headers=dict(prepared.headers), content=prepared.body, follow_redirects=False)
        response = requests.Response()
        response.status_code, response._content = result.status_code, result.content
        response.headers.update(result.headers)
        return response

    monkeypatch.setattr(core, "retrieve_relevant_docs_with_debug", search)
    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", send)
    handler = logging.FileHandler(log, encoding="utf-8")
    main.STRUCTURED_LOGGER.addHandler(handler)
    try:
        yield control, client, event, hold
    finally:
        main.STRUCTURED_LOGGER.removeHandler(handler)
        handler.close()


@pytest.fixture
def admission_fixture(contract_fixture, server, monkeypatch):
    runtime = server.runtime
    for action in ("pull", "delete"):
        monkeypatch.setattr(runtime, action, Mock(side_effect=AssertionError("Unexpected job")))
    yield contract_fixture
    runtime.pull.assert_not_called()
    runtime.delete.assert_not_called()


def test_admin_jobs_in_memory(contract_fixture, server, rebuild_corpus, monkeypatch, request):
    from fixture_server import fixture_model_operations, fixture_workers
    from test_runtime_lifecycle import check_admin_jobs

    control, client, event, hold = contract_fixture
    monkeypatch.setattr(main, "_model_pull_state", main.get_model_pull_state())
    main.reset_model_pull_state()
    (control.state / "inventory.json").write_text(json.dumps(server.runtime.allowed_models), encoding="utf-8")
    inventory, pull, delete = fixture_model_operations(control.state, event, hold, main.get_current_correlation_id)
    monkeypatch.setattr(main, "get_ollama_models", inventory)
    monkeypatch.setattr(core, "get_ollama_models", inventory)
    monkeypatch.setattr(main.model_backend, "pull", pull)
    monkeypatch.setattr(main.model_backend, "delete", delete)
    corpus, _ = rebuild_corpus
    (corpus / "report.txt").write_text("The fixture operator stores backups in the Cedar vault.", encoding="utf-8")
    assert server.runtime.rebuild()["ready"]
    chat, build = fixture_workers(control.state, event, hold, core.build_vectorstore)
    monkeypatch.setattr(core, "ollama_chat", chat)
    monkeypatch.setattr(core, "build_vectorstore", build)
    result = check_admin_jobs(control, client)
    server.runtime.jobs.pool.shutdown(wait=True)
    assert list(server.runtime.jobs.jobs) == [job["job_id"] for job in result["jobs"]]
    assert control.events("query_started") == control.events("query_finished") == 2
    assert not server.prompts and not main.get_model_pull_state()["active"]
    record = json.dumps({**result, "http": client.exchanges})
    for private in (client.question, "Cedar vault", control.state.name, "PRIVATE_", QUERY_KEY, ADMIN_KEY):
        assert private not in record
    request.node.user_properties.append(("in_memory_jobs", record))


@pytest.mark.parametrize("expired", [False, True], ids=["completed", "expired"])
def test_queue_scenario_in_memory(admission_fixture, server, monkeypatch, request, expired):
    from fixture_server import fixture_answer
    from test_runtime_lifecycle import check_queue_admission

    control, client, event, hold = admission_fixture
    runtime = server.runtime
    runtime.gate.max_queue_size = 1
    runtime.settings = replace(runtime.settings, max_queue_size=1, metrics_enabled=True,
                               query_timeout_seconds=2 if expired else 20)
    server.app.user_middleware[0].kwargs["settings"] = runtime.settings
    monkeypatch.setattr(runtime, "rebuild", Mock(side_effect=AssertionError("Unexpected rebuild")))
    source = server.root / "contracts/evidence.txt"
    source.write_text("The fixture operator stores backups in the Cedar vault.", encoding="utf-8")
    doc = server.store.docstore.search("0")
    doc.metadata = {"source": str(source), "line_start": 1, "line_end": 1}
    doc.page_content = source.read_text(encoding="utf-8")

    def chat(context, *args, **kwargs):
        try:
            hold("query")
            return fixture_answer(context)
        finally:
            event("query_finished")

    monkeypatch.setattr(core, "ollama_chat", chat)
    result = check_queue_admission(control, client, expired=expired)
    assert not runtime.jobs.jobs
    assert server.store.retrieval_calls == 2 and runtime.gate.query_load() == (0, 0, 1)
    runtime.rebuild.assert_not_called()
    record = json.dumps({**result, "http": client.exchanges})
    for private in (client.question, "Cedar vault", "contracts/evidence.txt", QUERY_KEY, ADMIN_KEY):
        assert private not in record
    request.node.user_properties.append(("in_memory_queue", record))


def test_rebuild_scenario_in_memory(admission_fixture, server, rebuild_corpus, monkeypatch, request):
    from test_runtime_lifecycle import check_rebuild_admission

    control, client, _, hold = admission_fixture
    build = core.build_vectorstore

    def held_build():
        hold("rebuild")
        return build()

    monkeypatch.setattr(core, "build_vectorstore", held_build)
    result = check_rebuild_admission(control, client)
    server.runtime.jobs.pool.shutdown(wait=True)
    assert list(server.runtime.jobs.jobs) == [result["job_id"]]
    assert server.store.retrieval_calls == 0 and not server.prompts
    monkeypatch.setattr(core, "vectordb", None)
    assert core.load_persisted_index()
    assert server.runtime.index()["index_revision"] == result["after"]
    request.node.user_properties.append(("in_memory_rebuild", json.dumps({**result, "http": client.exchanges})))


def test_expired_waiting_query_is_never_inferred(server, monkeypatch):
    started, release = threading.Event(), threading.Event()
    queued = threading.Event()
    submit = server.runtime.executor.pool.submit

    def observe_submit(*args, **kwargs):
        future = submit(*args, **kwargs)
        if server.runtime.gate.query_load()[1] == 1:
            queued.set()
        return future

    monkeypatch.setattr(server.runtime.executor.pool, "submit", observe_submit)
    calls = []
    server.runtime.settings = replace(server.runtime.settings, query_timeout_seconds=0.1)
    server.runtime.gate.max_queue_size = 1
    server.app.user_middleware[0].kwargs["settings"] = replace(server.runtime.settings, metrics_enabled=True)
    monkeypatch.setattr(main, "server_runtime", server.runtime)
    monkeypatch.setattr(main, "METRICS", main.MetricsRegistry())

    def check_load(response, occupied, queued):
        assert response.status_code == 200
        for metric, expected in (("slot_occupied", occupied), ("queue_depth", queued), ("queue_capacity", 1)):
            samples = [line for line in response.text.splitlines() if line.startswith(f"localrag_query_{metric}{{")]
            assert len(samples) == 1 and samples[0].endswith(f" {expected}")
            assert "request_id" not in samples[0] and "question" not in samples[0]

    def block(question, model, top_k, role_prompt=None):
        calls.append(question)
        started.set()
        assert release.wait(3)
        return ("ok", "")
    monkeypatch.setattr(main, "rag_query", block)

    async def scenario():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app), base_url="http://test") as client:
            first = asyncio.create_task(client.post("/api/v1/query", json={"question": "one"}, headers=QUERY))
            assert await asyncio.to_thread(started.wait, 1)
            check_load(await client.get("/metrics", headers=ADMIN), 1, 0)
            second = asyncio.create_task(client.post("/api/v1/query", json={"question": "two"}, headers=QUERY))
            assert await asyncio.to_thread(queued.wait, 1)
            check_load(await client.get("/metrics", headers=ADMIN), 1, 1)
            assert_error(await client.post("/api/v1/query", json={"question": "three"}, headers=QUERY), 429, "queue_full")
            assert_error(await first, 504, "query_timeout")
            assert_error(await second, 504, "query_timeout")
            # Even abandoned WorkItems retain queue admission until consumed.
            assert server.runtime.gate.queries == 2
            assert_error(await client.post("/api/v1/query", json={"question": "four"}, headers=QUERY), 429, "queue_full")
            check_load(await client.get("/metrics", headers=ADMIN), 1, 1)
    try:
        asyncio.run(scenario())
    finally:
        release.set()
        server.runtime.executor.pool.shutdown(wait=True)
    assert calls == ["one"] and server.runtime.gate.queries == 0
    check_load(server.client.get("/metrics", headers=ADMIN), 0, 0)


def test_cancelled_http_tasks_keep_admission_without_reporting_a_500(observed_server, dependency, monkeypatch, caplog):
    server = observed_server
    dependency.replies["/api/generate"] = {"model": MODEL, "done": True, "response": "The report is due Friday."}
    gate = server.runtime.gate
    gate.max_queue_size = 1
    started, queued, release, drained = (threading.Event() for _ in range(4))
    submit = server.runtime.executor.pool.submit
    submissions = []
    search = server.store.similarity_search_with_score

    def held_search(question, k):
        started.set()
        assert release.wait(10)
        return search(question, k)

    def observe_submit(*args, **kwargs):
        future = submit(*args, **kwargs)
        submissions.append(future)
        if len(submissions) == 2:
            queued.set()
        return future

    monkeypatch.setattr(server.store, "similarity_search_with_score", held_search)
    monkeypatch.setattr(server.runtime.executor.pool, "submit", observe_submit)

    async def scenario():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app), base_url="http://test") as client:
            def ask(request_id):
                return client.post("/api/v1/query", headers={**QUERY, "X-Request-ID": request_id},
                                   json={"question": "PRIVATE_CANCELLATION_QUESTION"})

            try:
                running = asyncio.create_task(ask("cancel_running"))
                assert await asyncio.to_thread(started.wait, 2)
                waiting = asyncio.create_task(ask("cancel_waiting"))
                assert await asyncio.to_thread(queued.wait, 2)
                for task in (waiting, running):
                    task.cancel("PRIVATE_CANCELLATION_REASON")
                    with pytest.raises(asyncio.CancelledError):
                        await task
                assert gate.query_load() == (1, 1, 1)
                for _ in range(16):
                    assert_error(await ask("busy"), 429, "queue_full")
                assert_error(await client.post("/api/v1/index/rebuild", headers=ADMIN), 409, "operation_conflict")
                assert (await client.get("/health/live")).status_code == 200
                assert len(submissions) == 2 and not any(f.done() for f in submissions)
                submissions[1].add_done_callback(lambda _: drained.set())
            finally:
                release.set()
            assert await asyncio.to_thread(drained.wait, 2)
            assert gate.query_load() == (0, 0, 1)
            assert server.store.retrieval_calls == 1 and not dependency.generation_timeouts
            assert (await ask("recovered")).status_code == 200
            assert server.store.retrieval_calls == 2 and len(dependency.generation_timeouts) == 1

    asyncio.run(scenario())
    events = [json.loads(rec.getMessage()) for rec in caplog.records if rec.name == main.STRUCTURED_LOGGER.name]
    cancelled = [e for e in events if e["event_domain"] == "http" and e["correlation_id"].startswith("cancel_")]
    assert [(e["correlation_id"], e["event_name"], e.get("http_status_code")) for e in cancelled] == [
        ("cancel_waiting", "http_request_cancelled", None), ("cancel_running", "http_request_cancelled", None),
    ]
    for event in cancelled:
        assert event["event_outcome"] == "skipped" and "http_status_class" not in event
        assert event["http_method"] == "POST" and event["http_route"] == "/api/v1/query"
    metrics = main.metrics().body.decode()
    samples = [s for s in metrics.splitlines() if s.startswith("localrag_http_requests_total{")
               and 'route="/api/v1/query"' in s]
    assert len(samples) == 3
    for status, count in (("cancelled", 2), ("4xx", 16), ("2xx", 1)):
        assert any(f'status_class="{status}"' in s and s.endswith(f" {count}") for s in samples)
    duration, = [s for s in metrics.splitlines() if s.startswith("localrag_http_request_duration_seconds_count{")
                 and 'route="/api/v1/query"' in s]
    assert duration.endswith(" 19")
    for marker in ("PRIVATE_CANCELLATION", QUERY_KEY, ADMIN_KEY):
        assert marker not in caplog.text + metrics


def test_cancelled_caller_keeps_running_slot_until_sync_call_finishes(server, monkeypatch):
    started, release = threading.Event(), threading.Event()
    server.runtime.gate.max_queue_size = 0

    def block():
        started.set()
        assert release.wait(3)
        return "done"

    async def scenario():
        task = asyncio.create_task(server.runtime.executor.run(block, timeout=2))
        assert await asyncio.to_thread(started.wait, 1)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert server.runtime.gate.queries == 1
        with pytest.raises(ServiceError) as error:
            await server.runtime.executor.run(lambda: "unexpected", timeout=1)
        assert error.value.code == "queue_full"
    try:
        asyncio.run(scenario())
    finally:
        release.set()
        server.runtime.executor.pool.shutdown(wait=True)
    assert server.runtime.gate.queries == 0


@pytest.mark.parametrize("command, retryable", [
    (["ask", "report"], True),
    (["index", "rebuild"], True),
    (["models", "pull", MODEL], True),
    (["models", "delete", "registry/team/model:small"], True),
    (["models", "delete", MODEL], False),
])
def test_cli_preserves_conflict_policy_from_api(server, command, retryable):
    def exchange(req, timeout):
        response = server.client.request(req.get_method(), req.selector, headers=dict(req.header_items()),
                                         content=req.data)
        detail = assert_error(response, 409, "operation_conflict")
        assert detail["retryable"] is retryable
        raise HTTPError(req.full_url, 409, "Conflict", response.headers, BytesIO(response.content))

    opener = Mock()
    opener.open.side_effect = exchange
    config = {"server": "http://testserver", "api_key": ADMIN_KEY, "timeout": 1, "request_id": "req_conflict"}
    with server.runtime.gate.administration(), pytest.raises(cli.CLIError) as failure:
        cli.execute(cli.parser().parse_args(command), config, opener)
    opener.open.assert_called_once()
    assert failure.value.exit_code == 4
    error = failure.value.payload["error"]
    assert (error["code"], error["request_id"]) == ("operation_conflict", "req_conflict")
    assert error["retryable"] is retryable
    assert ("localrag index status" in error["message"]) == (command[1] in {"rebuild", "pull"})
    assert not server.runtime.jobs.jobs
    assert not server.prompts and not server.store.retrieval_calls


@pytest.mark.parametrize("kind", ["query", "admin"])
def test_worker_start_failure_does_not_replay_rejected_http_request(observed_server, monkeypatch, caplog, kind):
    server = observed_server
    runtime = server.runtime
    calls = []

    def rebuild():
        calls.append(main.get_current_correlation_id())
        return runtime.index()

    monkeypatch.setattr(runtime, "rebuild", rebuild)
    start = threading.Thread.start

    def fail_worker(thread):
        if thread.name.startswith("localrag-" + kind):
            raise RuntimeError("PRIVATE_WORKER_FAILURE")
        return start(thread)

    def request(request_id):
        if kind == "query":
            return server.client.post("/api/v1/query", headers={**QUERY, "X-Request-ID": request_id},
                                      json={"question": request_id})
        return server.client.post("/api/v1/index/rebuild", headers={**ADMIN, "X-Request-ID": request_id})

    with monkeypatch.context() as fault:
        fault.setattr(threading.Thread, "start", fail_worker)
        failed = request("req_rejected")
    assert assert_error(failed, 500, "internal_error")["request_id"] == "req_rejected"
    assert not calls and not runtime.jobs.jobs and not server.prompts
    assert not runtime.gate.admin_active and runtime.gate.queries == 0
    accepted = request("req_accepted")
    if kind == "query":
        assert accepted.status_code == 200 and accepted.json()["request_id"] == "req_accepted"
        assert [p["question"] for p in server.prompts] == ["req_accepted"]
        assert server.store.retrieval_calls == 1
    else:
        assert accepted.status_code == 202
        runtime.jobs.pool.shutdown(wait=True)
        assert calls == ["req_accepted"]
        assert runtime.jobs.get(accepted.json()["job_id"])["status"] == "succeeded"
    assert not runtime.gate.admin_active and runtime.gate.queries == 0
    events = [json.loads(r.getMessage()) for r in caplog.records if r.name == main.STRUCTURED_LOGGER.name]
    finished = [event for event in events if event["event_name"] == "admin_job_completed"]
    assert [event["correlation_id"] for event in finished] == (["req_accepted"] if kind == "admin" else [])
    assert "PRIVATE_WORKER_FAILURE" not in failed.text + caplog.text


def test_admin_jobs_conflict_and_have_observable_completion(server, job_events, monkeypatch):
    started, release = threading.Event(), threading.Event()

    def rebuild():
        started.set()
        assert release.wait(3)
        return server.runtime.index()

    monkeypatch.setattr(server.runtime, "rebuild", rebuild)
    response = server.client.post("/api/v1/index/rebuild", json={}, headers=ADMIN)
    assert response.status_code == 202 and response.json()["status"] == "queued"
    job_id = response.json()["job_id"]
    try:
        assert started.wait(1)
        assert server.client.get(f"/api/v1/jobs/{job_id}", headers=ADMIN).json()["status"] == "running"
        for path, kwargs in [
            ("/api/v1/index/rebuild", {}),
            ("/api/v1/admin/models/pull", {"json": {"model": "other:small"}}),
            ("/api/v1/query", {"json": {"question": "report"}, "headers": QUERY}),
        ]:
            assert_error(server.client.post(path, headers=kwargs.pop("headers", ADMIN), **kwargs), 409, "operation_conflict")
        assert_error(server.client.patch("/api/v1/admin/config", json={"default_model": MODEL}, headers=ADMIN),
                     409, "operation_conflict")
        assert_error(server.client.delete("/api/v1/admin/models/other:small", headers=ADMIN), 409, "operation_conflict")
    finally:
        release.set()
        server.runtime.jobs.pool.shutdown(wait=True)
    job = server.client.get(f"/api/v1/jobs/{job_id}", headers=ADMIN).json()
    assert job["status"] == "succeeded" and job["finished_at"] and job["result"]["ready"]
    assert_job_event(job_events(response.json()), job)
    assert_error(server.client.get("/api/v1/jobs/unknown", headers=ADMIN), 404, "not_found")


def test_pull_delete_job_names_and_failed_job_errors_are_safe(server, monkeypatch):
    name = "registry/team/model:small"
    called = []
    monkeypatch.setattr(server.runtime, "pull", lambda value: called.append(value) or {"model": value})
    response = server.client.post("/api/v1/admin/models/pull", json={"model": name}, headers=ADMIN)
    assert response.status_code == 202
    server.runtime.jobs.pool.shutdown(wait=True)
    assert called == [name]
    assert server.runtime.jobs.get(response.json()["job_id"])["result"] == {"model": name}
    # New manager simulates next process; ids from the old manager are absent.
    from localrag.runtime.jobs import JobManager
    server.runtime.jobs = JobManager(server.runtime.gate)
    assert_error(server.client.get(f'/api/v1/jobs/{response.json()["job_id"]}', headers=ADMIN), 404, "not_found")
    assert_error(server.client.delete(f"/api/v1/admin/models/{MODEL}", headers=ADMIN), 409, "operation_conflict")

    def fail_delete(model):
        called.append(model)
        raise RuntimeError("PRIVATE_TOKEN C:/private/documents")
    monkeypatch.setattr(server.runtime, "delete", fail_delete)
    response = server.client.delete("/api/v1/admin/models/registry%2Fteam%2Fmodel%3Asmall", headers=ADMIN)
    assert response.status_code == 202
    server.runtime.jobs.pool.shutdown(wait=True)
    job = server.client.get(f'/api/v1/jobs/{response.json()["job_id"]}', headers=ADMIN)
    assert job.status_code == 200 and job.json()["status"] == "failed"
    assert "PRIVATE_TOKEN" not in job.text and "C:/private" not in job.text
    assert called == [name, name]


def test_fail_closed_settings_and_hashed_key_file(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALRAG_MODE", "server")
    monkeypatch.setenv("LOCALRAG_AUTH_ENABLED", "0")
    with pytest.raises(ValueError, match="require authentication"):
        ServerSettings.from_env()
    monkeypatch.setenv("LOCALRAG_AUTH_ENABLED", "1")
    monkeypatch.setenv("LOCALRAG_MAX_CONCURRENT_QUERIES", "2")
    with pytest.raises(ValueError):
        ServerSettings.from_env()
    with pytest.raises(ValueError, match="secret file"):
        KeyStore.load(None)
    file = tmp_path / "keys.json"
    file.write_text(json.dumps({"keys": [{"id": "fixture", "role": "admin", "sha256":
        hashlib.sha256(ADMIN_KEY.encode()).hexdigest()}]}), encoding="utf-8")
    file.chmod(0o600)
    assert KeyStore.load(str(file)).authorize(ADMIN["Authorization"], "admin") == "admin"
    file.write_text(json.dumps({"keys": [{"id": "fixture", "role": "admin", "key": ADMIN_KEY}]}), encoding="utf-8")
    with pytest.raises(ValueError) as error:
        KeyStore.load(str(file))
    assert ADMIN_KEY not in str(error.value)


@pytest.mark.parametrize("duplicate", ["keys", "id", "role", "sha256"])
def test_secret_rejects_repeated_json_fields_even_when_the_last_value_is_valid(tmp_path, duplicate):
    record = {"id": "test-key", "role": "admin", "sha256": hashlib.sha256(ADMIN_KEY.encode()).hexdigest()}
    # A pasted edit must never turn a query key into an admin key by field order.
    earlier = {"id": "previous", "role": "query", "sha256": "0" * 64, "keys": []}
    field = json.dumps(duplicate) + ":"
    content = json.dumps({"keys": [record]}).replace(field, field + json.dumps(earlier[duplicate]) + "," + field)
    secret = tmp_path / "secret.json"
    secret.write_text(content, encoding="utf-8")
    secret.chmod(0o600)
    with pytest.raises(ValueError) as error:
        KeyStore.load(str(secret))
    assert str(error.value) == "Invalid or inaccessible API key secret file."


def test_secret_size_in_bytes_bom_and_malformed_input(tmp_path):
    secret = tmp_path / "secret.json"
    record = {"id": "fixture", "role": "query", "sha256": hashlib.sha256(QUERY_KEY.encode()).hexdigest()}
    limit = json.dumps({"keys": [record]}).encode("utf-8-sig").ljust(65536)
    secret.write_bytes(limit)
    secret.chmod(0o600)
    assert KeyStore.load(str(secret)).authorize(QUERY["Authorization"], "query") == "query"
    for data in (limit + b" ", b"\xff", b'{"keys":' + b"[" * 4096 + b"]" * 4096 + b"}"):
        secret.write_bytes(data)
        with pytest.raises(ValueError) as error:
            KeyStore.load(str(secret))
        assert str(error.value) == "Invalid or inaccessible API key secret file."


def test_startup_index_loading_does_not_block_liveness(server, monkeypatch):
    started, release = threading.Event(), threading.Event()
    server.runtime.startup_done = False

    def bootstrap():
        started.set()
        assert release.wait(3)
    monkeypatch.setattr(main, "ensure_index_ready_on_startup", bootstrap)

    async def scenario():
        await server.runtime.start()
        try:
            assert await asyncio.to_thread(started.wait, 1)
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app), base_url="http://test") as client:
                assert (await client.get("/health/live")).status_code == 200
                assert (await client.get("/health/ready")).status_code == 503
                assert_error(await client.post("/api/v1/query", json={"question": "report"}, headers=QUERY),
                             503, "index_not_ready")
        finally:
            release.set()
            await server.runtime.close()
    asyncio.run(scenario())


def test_synthetic_source_metadata_is_labelled_and_has_no_fake_page_or_lines(server, monkeypatch):
    header = Document(page_content="Filename metadata only", metadata={
        "source": str(server.root / "contracts" / "agreement.pdf"), "page": 0,
        "line_start": 1, "line_end": 1, "synthetic_source_header": True})
    monkeypatch.setattr(core, "vectordb", FixtureStore([header]))
    response = server.client.post("/api/v1/query", json={"question": "Filename"}, headers=QUERY)
    source = response.json()["sources"][0]
    assert source["synthetic"] and source["page"] is None
    assert source["line_start"] is None and source["line_end"] is None
    assert server.prompts[0]["context"].splitlines()[0] == "[source: agreement.pdf | filename metadata]"


@pytest.fixture
def rebuild_corpus(tmp_path, monkeypatch):
    class FixtureEmbeddings(Embeddings):
        def embed_documents(self, texts):
            return [self.embed_query(text) for text in texts]

        def embed_query(self, text):
            # Deterministic local fixture only; no network/download/ML weights.
            return [float(len(text) % 7), float("report" in text), 1.0]

    documents = tmp_path / "rebuild-corpus"
    documents.mkdir()
    (documents / "report.txt").write_text("The report is due Friday.\nThe report must be delivered.", encoding="utf-8")
    index = tmp_path / "rebuild-index"
    monkeypatch.setattr(core, "SERVER_MODE", True)
    monkeypatch.setattr(core, "index_status_params", {})
    monkeypatch.setattr(core, "pending_changes", [])
    monkeypatch.setattr(core, "_current_docs_path", documents)
    monkeypatch.setattr(core, "INDEX_PATH", index)
    monkeypatch.setattr(core, "INDEX_METADATA_FILE", index / "index.meta.json")
    monkeypatch.setattr(core, "get_embeddings", lambda: FixtureEmbeddings())
    return documents, index


@pytest.mark.parametrize("edit", ["date", "size"])
def test_edited_report_cannot_supply_a_stale_deadline(
        server, server_ui, rebuild_corpus, api_opener, monkeypatch, edit):
    documents, _ = rebuild_corpus
    report = documents / "report.txt"
    report.write_bytes(b"The report is due Friday.")
    first = server.runtime.rebuild()["index_revision"]
    info = report.stat()
    current = "The report is due Monday." if edit == "date" else "The report is due Wednesday."
    report.write_bytes(current.encode())
    modified = info.st_mtime_ns + (4_000_000_000 if edit == "date" else 0)
    os.utime(report, ns=(info.st_atime_ns, modified))
    payload = {"question": "When is the report due?", "top_k": 1}
    stale = server.client.post("/api/v1/query", headers=QUERY, json=payload)
    assert_error(stale, 503, "index_not_ready")
    assert stale.headers["X-LocalRAG-Index-Status"] == "changes_detected"
    state = server.runtime.index()
    assert state["needs_reindex"] and state["status"] == "changes_detected"
    assert state["index_revision"] == first
    args = cli.parser().parse_args(["ask", payload["question"], "--no-sources"])
    with pytest.raises(cli.CLIError) as failure:
        cli.execute(args, dict(server="http://testserver", api_key=QUERY_KEY, timeout=1,
                               request_id="edited"), api_opener)
    assert "localrag index rebuild" in failure.value.payload["error"]["message"]
    api_opener.open.assert_called_once()
    server_ui.cookies.set("lang", "ru")
    form = server_ui.post("/api/ask", headers=QUERY, data={"question": payload["question"]})
    assert "обновить индекс" in form.text
    assert not server.prompts
    for private in ("Friday", "report.txt", str(documents)):
        assert private not in stale.text + form.text + str(failure.value.payload)

    # A fresh process must also detect the edit from the saved snapshot.
    core.vectordb = None
    monkeypatch.delenv("SKIP_INDEX_BOOTSTRAP", raising=False)
    monkeypatch.setattr(main, "_index_bootstrap_done", False)
    monkeypatch.setattr(core, "ollama_chat", lambda context, *a, **k: context.split("\n", 1)[1])
    main.ensure_index_ready_on_startup()
    reply = server.client.post("/api/v1/query", headers=QUERY, json=payload).json()
    assert reply["index_revision"] != first and not server.runtime.index()["needs_reindex"]
    source, = reply["sources"]
    assert reply["answer"] == source["excerpt"] == current
    assert (source["file"], source["line_start"], source["line_end"]) == ("report.txt", 1, 1)


def test_edited_source_blocks_only_answers_using_it(server, rebuild_corpus, monkeypatch):
    documents, _ = rebuild_corpus
    (documents / "ferry.txt").write_text("The ferry sails at dawn.", encoding="utf-8")
    server.runtime.rebuild()
    retrieve = core.retrieve_relevant_docs_with_debug

    def edit_after_ranking(*args, **kwargs):
        hits = retrieve(*args, **kwargs)
        (documents / "report.txt").write_text("The report is due Monday.", encoding="utf-8")
        return hits

    with monkeypatch.context() as patch:
        patch.setattr(core, "retrieve_relevant_docs_with_debug", edit_after_ranking)
        reply = server.client.post("/api/v1/query", headers=QUERY, json={
            "question": 'When is the report due in "report.txt"?', "include_sources": False, "top_k": 1})
    assert_error(reply, 503, "index_not_ready")
    assert not server.prompts and server.runtime.ready()
    monkeypatch.setattr(core, "ollama_chat", lambda context, *a, **k: "На рассвете.")
    reply = server.client.post("/api/v1/query", headers=QUERY, json={
        "question": 'When does the ferry sail in "ferry.txt"?', "top_k": 1, "answer_language": "ru"})
    assert reply.status_code == 200
    answer = reply.json()
    assert [s["file"] for s in answer["sources"]] == ["ferry.txt"]
    assert "dawn" in answer["sources"][0]["excerpt"] and answer["answer"].endswith("На рассвете.")
    assert "обновить индекс" in answer["answer"] and server.runtime.index()["needs_reindex"]


@pytest.mark.parametrize("as_directory, scan_limit", [(False, 0), (True, 12000)])
def test_query_excludes_removed_documents(server, rebuild_corpus, as_directory, scan_limit, monkeypatch):
    documents, _ = rebuild_corpus
    report = documents / "report.txt"
    schedule = documents / "schedule.txt"
    schedule.write_text("The ferry sails at dawn.", encoding="utf-8")
    server.runtime.rebuild()

    report.unlink()
    if as_directory:
        report.mkdir()
    monkeypatch.setattr(core, "DOC_SCAN_LIMIT", scan_limit)
    reply = server.client.post("/api/v1/query", headers=QUERY, json={"question": "report ferry"})
    assert reply.status_code == 200
    sources = reply.json()["sources"]
    assert {row["file"] for row in sources} == {"schedule.txt"}
    assert any(not row["synthetic"] and "dawn" in row["excerpt"] for row in sources)
    context = server.prompts[0]["context"]
    assert "dawn" in context and "Friday" not in context and "report.txt" not in context

    schedule.unlink()
    reply = server.client.post("/api/v1/query", headers=QUERY,
                               json={"question": "report ferry", "include_sources": False})
    assert_error(reply, 503, "index_not_ready")
    assert len(server.prompts) == 1


def test_removed_match_does_not_hide_the_only_remaining_vector(server, monkeypatch):
    removed = Document(page_content="The report was due Monday.", metadata={"source": "removed.txt"})
    existing = server.store.docstore.search("0")
    store = FixtureStore([removed, existing])
    monkeypatch.setattr(core, "SERVER_MODE", True)
    monkeypatch.setattr(core, "vectordb", store)
    monkeypatch.setattr(core, "DOC_SCAN_LIMIT", 0)
    reply = server.client.post("/api/v1/query", headers=QUERY, json={"question": "report", "top_k": 1})
    assert reply.status_code == 200 and store.retrieval_calls == 1
    source, = reply.json()["sources"]
    assert source["file"] == "contracts/agreement.pdf"
    assert "Friday" in server.prompts[0]["context"] and "Monday" not in server.prompts[0]["context"]


def test_missing_documents_hint_while_index_is_loaded(server, server_ui, api_opener):
    (server.root / "contracts" / "agreement.pdf").unlink()
    assert server.client.get("/health/ready").status_code == 200
    config = {"server": "http://testserver", "api_key": QUERY_KEY, "timeout": 1, "request_id": "missing"}
    with pytest.raises(cli.CLIError) as failure:
        cli.execute(cli.parser().parse_args(["ask", "report"]), config, api_opener)
    message = failure.value.payload["error"]["message"]
    assert "localrag index status" in message and "documents folder" in message
    server_ui.cookies.set("lang", "ru")
    form = server_ui.post("/api/ask", headers=QUERY, data={"question": "report"})
    assert "доступ к документам" in form.text
    assert "agreement.pdf" not in form.text + message and not server.prompts


@pytest.fixture
def cold_restore(server, tmp_path, monkeypatch, rebuild_corpus):
    probe = runpy.run_path(str(Path(__file__).parent / "cli" / "nonroot-probe.py"))
    # These are pytest directories. Actual UID/GID and mode checks run inside the image.
    monkeypatch.setitem(probe["save_fixture"].__globals__, "private_metadata", lambda *a, **k: None)
    corpus, index = rebuild_corpus
    roles, backup = tmp_path / "roles", tmp_path / "backup"
    roles.mkdir()
    profile = roles / "server_profile.json"
    role = {"id": "custom-reviewer", "name": "Reviewer", "prompt": "PRIVATE_SAVED_ROLE",
            "answer_language": "en", "default_model": MODEL, "default_style": "balanced"}
    profile.write_text(json.dumps({"custom_roles": [role]}), encoding="utf-8")
    revision = server.runtime.rebuild()["index_revision"]
    (index / "app_state.json").write_bytes(probe["WEB_STATE_FIXTURE"])
    snapshot = probe["save_fixture"](index, roles, corpus, backup, revision)

    # Both original volumes have moved on. Loading either one must fail this test.
    later_revision = server.runtime.rebuild()["index_revision"]
    assert later_revision != revision
    profile.write_text('{"custom_roles":[]}', encoding="utf-8")
    recovered, profiles = tmp_path / "restored-index", tmp_path / "restored-roles"
    recovered.mkdir()
    profiles.mkdir()
    probe["restore_fixture"](recovered, profiles, corpus, backup, snapshot)
    assert probe["check_web_state"](index, "first") == "preserved"
    assert probe["check_web_state"](recovered, "restored") == "absent"
    monkeypatch.setattr(core, "INDEX_PATH", recovered)
    monkeypatch.setattr(core, "INDEX_METADATA_FILE", recovered / "index.meta.json")
    monkeypatch.setattr(core, "APP_STATE_FILE", recovered / "app_state.json")
    monkeypatch.setattr(core, "_prepared_embedding_models", set())
    monkeypatch.setattr(core, "_cached_embeddings", None)
    monkeypatch.setattr(core, "_build_embeddings_client", Mock(return_value=core.get_embeddings()))
    monkeypatch.setattr(core, "get_embeddings", REAL_GET_EMBEDDINGS)
    monkeypatch.setattr(main, "SERVER_PROFILE_FILE", profiles / profile.name)
    core.vectordb = None
    core.indexed_file_count = 0
    assert core.load_persisted_index()
    assert probe["check_web_state"](recovered, "restored") == "absent"
    return SimpleNamespace(revision=revision, role=role, original_index=index, check_loaded=probe["check_loaded"],
                           later_revision=later_revision, original_profile=profile)


def test_cold_restore_loads_the_saved_revision_profile_and_source(server, cold_restore):
    role, revision = cold_restore.role, cold_restore.revision
    assert server.client.get("/health/ready").status_code == 200
    cold_restore.check_loaded(server.client.get("/api/v1/index", headers=QUERY).json(), revision)
    public = server.client.get("/api/v1/roles", headers=QUERY)
    assert {"id": role["id"], "name": role["name"], "custom": True} in public.json()["roles"]
    response = server.client.post("/api/v1/query", headers=QUERY, json={"question": "report", "role": role["id"]})
    assert response.status_code == 200
    result = response.json()
    assert result["index_revision"] == revision
    assert {row["file"] for row in result["sources"]} == {"report.txt"}
    assert "Friday" in result["sources"][0]["excerpt"]
    assert role["prompt"] in server.prompts[-1]["role_prompt"]
    assert role["prompt"] not in public.text + response.text
    metadata = json.loads((cold_restore.original_index / "index.meta.json").read_bytes())
    assert metadata["index_revision"] == cold_restore.later_revision
    assert json.loads(cold_restore.original_profile.read_bytes())["custom_roles"] == []


def test_check_restored_uses_recovered_api_role_and_passage(server, cold_restore, api_opener,
                                                         tmp_path, monkeypatch, capsys):
    from scripts import server_eval

    monkeypatch.setattr(server_eval, "build_opener", lambda *_: api_opener)
    control = tmp_path / "saved.json"
    control.write_text(json.dumps({
        "index_revision": cold_restore.revision, "indexed_file_count": 1,
        "model": MODEL, "role": cold_restore.role["id"], "answer_language": "en",
        "question": "When is the report due?", "answer_contains": "Friday",
        "source_file": "report.txt", "excerpt_contains": "The report is due Friday.",
    }), encoding="utf-8")
    key = tmp_path / "query.key"
    key.write_text(QUERY_KEY, encoding="utf-8")
    key.chmod(0o600)
    saved_sha256 = hashlib.sha256(control.read_bytes()).hexdigest()
    code = server_eval.main(["check-restored", "--base-url", "http://testserver",
                             "--control-file", str(control), "--control-sha256", saved_sha256,
                             "--key-file", str(key)])
    output = capsys.readouterr()
    result = json.loads(output.out)
    assert code == 0 and result["ok"] and not result["qualification_eligible"], result
    assert result["control_sha256"] == saved_sha256 and result["control_sha256_verified"] is True
    sent = [call.args[0] for call in api_opener.open.call_args_list]
    assert [req.selector for req in sent] == [
        "/health/live", "/health/ready", "/api/v1/index", "/api/v1/models",
        "/api/v1/roles", "/api/v1/query", "/api/v1/index",
    ]
    assert result["correlation_ids"] == [req.get_header("X-request-id") for req in sent]
    assert len(server.prompts) == 1 and cold_restore.role["prompt"] in server.prompts[0]["role_prompt"]
    assert not output.err and not any(text in output.out for text in
                                     (QUERY_KEY, cold_restore.role["prompt"], "Friday", "report.txt"))
    assert server.runtime.index()["index_revision"] == cold_restore.revision


@pytest.mark.parametrize("scenario", ["stable", "rebuilt", "cached"])
def test_server_eval_v2_must_observe_the_final_index_response(
        observed_server, api_opener, rebuild_corpus, monkeypatch, caplog, scenario):
    """Run a single nonqualifying diagnostic through the API. Replay only the first index GET."""
    from scripts import server_eval

    server = observed_server
    revision = server.runtime.rebuild()["index_revision"]
    model = "registry/team/model:small"
    monkeypatch.setattr(server.runtime, "allowed_models", [MODEL, model])
    seeds = server_eval.ROOT / "eval" / "benchmarks"
    bundle = server_eval.contract_module().load_benchmark(
        seeds / "rag_eval_extended.v2.json", seeds / "rag_eval_extended.v2.manifest.json")
    document = (rebuild_corpus[0] / "report.txt").read_bytes()
    corpus = {
        "schema_version": server_eval.V2_CORPUS_SCHEMA, "model": model, "model_digest": "a" * 64,
        "embedding_model": "fixture/embedding", "embedding_digest": "c" * 64,
        "attestation": {"kind": "operator_declared", "reviewer": "SYNTHETIC diagnostic inventory"},
        "files": [{"file": item["file"], "sha256": item["sha256"], "bytes": 1}
                  for item in bundle.manifest["sources"]] + [
                      {"file": "report.txt", "sha256": server_eval.digest(document), "bytes": len(document)}],
    }
    args = SimpleNamespace(model=model, base_url="http://testserver", timeout=1, diagnostic=True,
                           candidate_ref="b" * 40, index_revision=revision, case_ids=[bundle.case_ids[0]],
                           require_full=False, evidence_kind="fixture", role="archivist", language="en", top_k=2)
    original = api_opener.open.side_effect
    cached = None

    def exchange(request, timeout):
        nonlocal cached
        if request.selector == "/api/v1/index" and cached is not None and scenario == "cached":
            response = BytesIO(cached[0])
            response.status, response.headers = 200, cached[1]
            return response
        response = original(request, timeout)
        if request.selector == "/api/v1/index" and cached is None:
            cached = response.getvalue(), response.headers
        if request.selector == "/api/v1/query" and scenario != "stable":
            assert server.runtime.rebuild()["index_revision"] != revision
        return response

    api_opener.open.side_effect = exchange
    monkeypatch.setattr(server_eval, "build_opener", lambda *_: api_opener)
    report = server_eval.run_evaluation_v2(args, bundle, corpus, server_eval.digest(corpus), QUERY_KEY)
    calls = [call.args[0] for call in api_opener.open.call_args_list]
    assert [r.selector for r in calls] == ["/health/live", "/health/ready", "/api/v1/index",
                                           "/api/v1/models", "/api/v1/roles", "/api/v1/query", "/api/v1/index"]
    assert [r.get_header("Cache-control") for r in calls if r.get_method() == "GET"] == ["no-cache, no-store"] * 6
    ids = [r.get_header("X-request-id") for r in calls]
    assert len(set(ids)) == 7
    events = [json.loads(rec.getMessage()) for rec in caplog.records if rec.name == main.STRUCTURED_LOGGER.name]
    observed = [e["correlation_id"] for e in events if e["event_name"] == "http_request_completed"]
    assert observed == (ids[:-1] if scenario == "cached" else ids)
    assert report["summary"]["answered"] == len(server.prompts) == 1
    row, = report["cases"]
    assert row["request_id"] == row["header_request_id"] == ids[5]
    assert row["result"]["index_revision"] == report["index"]["revision"] == revision
    assert not report["qualification_eligible"]
    after = report["index"]["postflight_snapshot"]
    if scenario == "stable":
        assert report["exit_code"] == 3 and after == report["index"]["preflight_snapshot"]
    elif scenario == "rebuilt":
        assert report["exit_code"] == 2 and report["error"]["code"] == "index_snapshot_changed"
        assert after["index_revision"] == server.runtime.index()["index_revision"] != revision
    else:
        assert report["exit_code"] == 2 and report["error"]["code"] == "request_id_mismatch"
        assert after is None and report["index"]["postflight_sha256"] is None


def test_actual_rebuild_persists_revision_and_reload_uses_same_revision(server, tmp_path, monkeypatch, rebuild_corpus):
    documents, index = rebuild_corpus
    response = server.client.post("/api/v1/index/rebuild", headers=ADMIN)
    assert response.status_code == 202
    server.runtime.jobs.pool.shutdown(wait=True)
    job = server.runtime.jobs.get(response.json()["job_id"])
    assert job["status"] == "succeeded", job
    revision = job["result"]["index_revision"]
    assert revision != "idx_fixture_v1" and job["result"]["indexed_file_count"] == 1
    metadata = json.loads((index / "index.meta.json").read_text(encoding="utf-8"))
    assert metadata["index_revision"] == revision and metadata["docs_root"] == str(documents.resolve())
    assert (index / "index.faiss").exists() and (index / "index.pkl").exists()
    monkeypatch.setattr(core, "vectordb", None)
    assert core.load_persisted_index()
    assert core.get_index_snapshot()["index_revision"] == revision
    response = server.client.post("/api/v1/query", json={"question": "report"}, headers=QUERY)
    assert response.status_code == 200
    assert response.json()["index_revision"] == revision
    assert {source["file"] for source in response.json()["sources"]} == {"report.txt"}
    monkeypatch.setattr(core, "_current_docs_path", documents / "subdir" / "..")
    assert core.persisted_index_matches_embedding_config() is True
    monkeypatch.setattr(core, "_current_docs_path", tmp_path / "different-corpus")
    assert core.persisted_index_matches_embedding_config() is False

    # A successful rebuild of the same, now empty, corpus must not restore
    # the previous revision when startup checks the persistent index.
    monkeypatch.setattr(core, "_current_docs_path", documents)
    (documents / "report.txt").rename(tmp_path / "removed-from-fixture.txt")
    empty = server.runtime.rebuild()
    assert empty["status"] == "no_documents" and empty["index_revision"] is None
    assert core.load_persisted_index() is False
    assert not core.get_index_snapshot()["ready"]


@pytest.mark.parametrize("web_state", ["missing", "existing", "write_denied"])
def test_server_embedding_cache_preserves_web_state_on_reload_and_rebuild(
        server, rebuild_corpus, monkeypatch, caplog, web_state):
    documents, index = rebuild_corpus
    revision = server.runtime.rebuild()["index_revision"]
    snapshot = {p.name: p.read_bytes() for p in index.iterdir()}
    state = index / "app_state.json"
    saved = b'{"docs_path_display":"PRIVATE_WEB_PATH","embedding_model":"web-only","extra":true}'
    if web_state != "missing":
        state.write_bytes(saved)
    monkeypatch.setattr(core, "APP_STATE_FILE", state)
    monkeypatch.setattr(core, "_current_docs_path_display", str(documents))
    monkeypatch.setattr(core, "_prepared_embedding_models", set())
    monkeypatch.setattr(core, "_cached_embeddings", None)
    build = Mock(return_value=core.get_embeddings())  # Fixture vectors, real cache and FAISS load.
    monkeypatch.setattr(core, "_build_embeddings_client", build)
    monkeypatch.setattr(core, "get_embeddings", REAL_GET_EMBEDDINGS)
    original = Path.open
    writes = []

    def observe(path, mode="r", *args, **kwargs):
        if path == state and any(flag in mode for flag in "wax+"):
            writes.append(mode)
            if web_state == "write_denied":
                raise PermissionError("PRIVATE_WEB_PATH")
        return original(path, mode, *args, **kwargs)

    monkeypatch.setattr(Path, "open", observe)
    core.vectordb = None
    core.set_index_status("loading")
    assert core.load_persisted_index()
    build.assert_called_once_with(core.get_embedding_model_name())
    loaded = server.client.get("/api/v1/index", headers=QUERY).json()
    assert loaded["status"] == "ready_loaded" and loaded["index_revision"] == revision
    assert all((index / name).read_bytes() == value for name, value in snapshot.items())
    assert server.client.get("/health/ready").status_code == 200
    query = server.client.post("/api/v1/query", headers=QUERY, json={"question": "When is the report due?"})
    assert query.status_code == 200 and query.json()["index_revision"] == revision
    assert any("Friday" in source["excerpt"] for source in query.json()["sources"])

    core.clear_cached_embeddings()
    accepted = server.client.post("/api/v1/index/rebuild", headers=ADMIN)
    assert accepted.status_code == 202
    server.runtime.jobs.pool.shutdown(wait=True)
    job = server.client.get("/api/v1/jobs/" + accepted.json()["job_id"], headers=ADMIN).json()
    assert job["status"] == "succeeded" and job["result"]["ready"]
    assert job["result"]["index_revision"] != revision and build.call_count == 2
    assert not writes
    if web_state == "missing":
        assert not state.exists()
    else:
        assert state.read_bytes() == saved
    assert "PRIVATE_WEB_PATH" not in query.text + caplog.text


def test_index_excludes_foreign_sources_before_embedding_and_persistence(server, rebuild_corpus, monkeypatch):
    documents, index = rebuild_corpus
    valid = core.load_documents()
    marker = "EXTERNAL_SOURCE_CANARY"
    invalid = [Document(page_content=marker, metadata={"source": source}) for source in (
        str(documents.parent / "outside.txt"), "../outside.txt", "folder/../report.txt",
        "C:/private/outside.txt", r"\\private-server\share\outside.txt", None,
    )]
    load = core.load_documents
    monkeypatch.setattr(core, "load_documents", lambda **kwargs: load(**kwargs) + invalid)
    embeddings = core.get_embeddings()
    embed = Mock(wraps=embeddings.embed_documents)
    monkeypatch.setattr(embeddings, "embed_documents", embed)
    monkeypatch.setattr(core, "get_embeddings", lambda: embeddings)
    original = Path.resolve
    foreign = {Path(d.metadata["source"]) for d in invalid if d.metadata["source"]}
    visited = []

    def resolve(path, *args, **kwargs):
        if path in foreign:
            visited.append(path)
            raise AssertionError("Tried to resolve a foreign path")
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "resolve", resolve)
    summary = server.runtime.rebuild()
    assert not visited
    assert summary["ready"] and summary["indexed_file_count"] == 1
    embed.assert_called_once()
    assert list(embed.call_args.args[0]) == [d.page_content for d in valid]
    assert marker.encode() not in (index / "index.pkl").read_bytes()
    core.vectordb = None
    assert core.load_persisted_index()
    state = server.client.get("/api/v1/index", headers=QUERY).json()
    assert state["index_revision"] == summary["index_revision"] and state["indexed_file_count"] == 1
    assert core.vectordb.index.ntotal == len(core.vectordb.docstore._dict) == len(valid)
    response = server.client.post("/api/v1/query", headers=QUERY, json={"question": "report"})
    assert response.status_code == 200 and marker not in response.text + server.prompts[-1]["context"]
    assert {s["file"] for s in response.json()["sources"]} == {"report.txt"}
    assert not visited


def test_named_source_finds_text_with_relative_path_after_reload(server, server_ui, rebuild_corpus, monkeypatch):
    from scripts.web_response import parse_web_response

    documents, _ = rebuild_corpus
    content = "Deliver by Friday."
    (documents / "report.txt").write_text(content, encoding="utf-8")
    monkeypatch.setattr(core, "load_text_like_documents", lambda path: [
        Document(page_content=content, metadata={"source": path.name})])
    assert server.runtime.rebuild()["indexed_file_count"] == 1
    core.vectordb = None
    assert core.load_persisted_index()
    reply = server.client.post("/api/v1/query", headers=QUERY,
                               json={"question": 'When is it due per "report"?', "top_k": 1})
    assert reply.status_code == 200
    source, = reply.json()["sources"]
    assert (source["file"], source["synthetic"], source["excerpt"]) == ("report.txt", False, content)
    data = {"question": 'When is it due per "report"?', "topk": "1", "debug_mode": "1", "answer_language": "en"}
    server_form = server_ui.post("/api/ask", headers=ADMIN, data=data)
    assert server_form.status_code == 200 and str(documents) not in server_form.text
    server_label = "[report.txt | lines 1-1]"
    assert parse_web_response(server_form.text)[1] == [server_label + "\n" + content]
    assert f"<code>{server_label}</code>" in server_form.text
    monkeypatch.setattr(core, "SERVER_MODE", False)
    monkeypatch.setattr(main, "server_settings", replace(main.server_settings, mode="web"))
    monkeypatch.setattr(core, "HOST_FS_MOUNT", documents)
    monkeypatch.setattr(core, "HOST_FS_ROOT", "D:/Library")
    form = TestClient(main.app).post("/api/ask", data=data)
    assert form.status_code == 200 and len(server.prompts) == 3
    assert [prompt["context"] for prompt in server.prompts] == ["[source: report.txt | line 1]\n" + content] * 3
    assert parse_web_response(form.text)[1] == ["[report.txt | line 1]\n" + content]
    assert r"<code>[D:\Library\report.txt | line 1]</code>" in form.text


def test_index_counts_relative_and_absolute_source_as_one_file(server, rebuild_corpus, monkeypatch):
    monkeypatch.setattr(core, "load_text_like_documents", lambda path: [
        Document(page_content=path.read_text(encoding="utf-8"), metadata={"source": path.name})])
    summary = server.runtime.rebuild()
    assert summary["ready"] and summary["indexed_file_count"] == 1
    core.vectordb = None
    assert core.load_persisted_index()
    current = server.runtime.index()
    assert current["indexed_file_count"] == 1 and current["index_revision"] == summary["index_revision"]
    chunks = core.vectordb.docstore._dict.values()
    assert sorted(d.metadata["chunk_index"] for d in chunks) == [0, 1]
    reply = server.client.post("/api/v1/query", headers=QUERY, json={"question": "report"})
    assert reply.status_code == 200 and any(
        row["file"] == "report.txt" and not row["synthetic"] for row in reply.json()["sources"]
    )


def test_rebuild_with_only_rejected_sources_preserves_last_good_index(server, rebuild_corpus, monkeypatch):
    _, index = rebuild_corpus
    previous = server.runtime.rebuild()
    before = {p.name: p.read_bytes() for p in index.iterdir()}
    monkeypatch.setattr(core, "load_documents", lambda *, scanned_sources: [
        Document(page_content="EXTERNAL_SOURCE_CANARY", metadata={"source": "../outside.txt"})])
    with pytest.raises(ServiceError) as error:
        server.runtime.rebuild()
    assert error.value.code == "operation_failed"
    state = server.runtime.index()
    assert state["status"] == "build_failed" and not state["ready"] and state["needs_reindex"]
    assert state["index_revision"] == previous["index_revision"]
    assert {p.name: p.read_bytes() for p in index.iterdir()} == before
    core.vectordb = None
    assert core.load_persisted_index() and server.runtime.index()["index_revision"] == previous["index_revision"]


@pytest.mark.parametrize("fault", ["external", "traversal", "redirect", "missing", "directory", "unreadable"])
def test_reload_rejects_unusable_index_source_before_publication(server, rebuild_corpus, monkeypatch, caplog, fault):
    import stat

    documents, index = rebuild_corpus
    source = documents / "report.txt"
    second = documents / "second.txt"
    second.write_text("Second report.", encoding="utf-8")
    previous = server.runtime.rebuild()
    assert previous["indexed_file_count"] == 2
    if fault in ("external", "traversal"):
        # A complete, checksummed snapshot can still contain legacy loader metadata.
        bad_path = str(documents.parent / "PRIVATE_OUTSIDE.txt") if fault == "external" else "sub/../report.txt"
        row = next(d for d in core.vectordb.docstore._dict.values() if d.metadata["source"] == str(source))
        row.metadata["source"] = bad_path
        # Construct the legacy on-disk fixture directly. Publication checks reject it now.
        core.vectordb.save_local(str(index))
        core.write_embedding_index_metadata(previous["index_revision"])
    elif fault in ("missing", "directory"):
        source.rename(documents.parent / "detached.txt")
        if fault == "directory":
            source.mkdir()
    core.vectordb = None
    core.indexed_file_count = 0
    core.set_index_status("loading")
    snapshot = {p.name: p.read_bytes() for p in index.iterdir()}
    with monkeypatch.context() as patch:
        original = Path.lstat

        def metadata(path, *args, **kwargs):
            if path == source and fault == "redirect":
                return SimpleNamespace(st_mode=stat.S_IFREG, st_file_attributes=0x400)
            if path == source and fault == "unreadable":
                raise PermissionError("PRIVATE_OUTSIDE")
            return original(path, *args, **kwargs)

        patch.setattr(Path, "lstat", metadata)
        assert not core.load_persisted_index()
        state = server.client.get("/api/v1/index", headers=QUERY).json()
        assert state["needs_reindex"] and not state["ready"] and state["index_revision"] is None
        assert core.vectordb is None and server.client.get("/health/ready").status_code == 503
        failed = server.client.post("/api/v1/query", headers=QUERY, json={"question": "report"})
        assert_error(failed, 503, "index_not_ready")
        assert not server.prompts and "PRIVATE_OUTSIDE" not in failed.text + str(state) + caplog.text
        assert {p.name: p.read_bytes() for p in index.iterdir()} == snapshot

    recovered = server.runtime.rebuild()
    assert recovered["ready"] and recovered["index_revision"] != previous["index_revision"]
    assert recovered["indexed_file_count"] == (1 if fault in ("missing", "directory") else 2)
    core.vectordb = None
    assert core.load_persisted_index()
    assert server.runtime.index()["index_revision"] == recovered["index_revision"]


def test_index_reuses_source_paths_only_within_one_pass(server, rebuild_corpus, monkeypatch):
    documents, _ = rebuild_corpus
    paths = [documents / "report.txt", documents / "schedule.txt"]
    for path in paths:
        path.write_text("".join(f"Item {i} for the current report.\n" for i in range(90)), encoding="utf-8")
    normalize = Mock(wraps=core._normalize_source_path)
    monkeypatch.setattr(core, "_normalize_source_path", normalize)
    summary = server.runtime.rebuild()
    assert summary["ready"] and summary["indexed_file_count"] == 2
    for reload_index in (False, True):
        if reload_index:
            normalize.reset_mock()
            core.vectordb = None
            assert core.load_persisted_index()
            assert core.get_index_snapshot()["indexed_file_count"] == 2
        # Admission and final publication each need a fresh check. Reload has one pass.
        calls = [c.args[0] for c in normalize.call_args_list]
        assert len(calls) == len(paths) * (1 if reload_index else 2)
        for start in range(0, len(calls), len(paths)):
            assert sorted(calls[start:start + len(paths)]) == sorted(map(str, paths))
        for path in paths:
            chunks = [d for d in core.vectordb.docstore._dict.values() if d.metadata["source"] == str(path)]
            assert len(chunks) > 5
            assert sorted(d.metadata["chunk_index"] for d in chunks) == list(range(len(chunks)))
            for chunk in chunks:
                if chunk.metadata.get("synthetic_source_header"):
                    assert not {"line_start", "line_end"}.intersection(chunk.metadata)
                else:
                    lines = chunk.page_content.splitlines()
                    assert chunk.metadata["line_start"] == int(lines[0].split()[1]) + 1
                    assert chunk.metadata["line_end"] == int(lines[-1].split()[1]) + 1


@pytest.mark.parametrize("scan_limit", [0, 1, 12000])
def test_private_retrieval_limit_survives_reload_with_hidden_sources(
        server, rebuild_corpus, monkeypatch, scan_limit):
    summary = server.runtime.rebuild()
    assert summary["ready"] and summary["indexed_file_count"] == 1
    core.vectordb = None
    assert core.load_persisted_index()
    indexed = len(core.vectordb.index_to_docstore_id)
    assert 0 < indexed < 20
    monkeypatch.setattr(core, "DOC_SCAN_LIMIT", scan_limit)
    service = server.runtime.service
    policy = service.policy(answer_language="en")
    for limit in (1, 20):
        result = service.run("When is the report due?", MODEL, limit, policy, f"req_{limit}",
                             require_structured=True, include_sources=False, capture_evidence=True)
        snapshot = result._query_evidence
        assert result.answer == "The report is due Friday." and result.sources == []
        assert snapshot.status == "captured" and snapshot.requested_top_k == limit
        assert snapshot.effective_top_k == min(limit, indexed)
        assert 1 <= len(snapshot.chunks) == snapshot.source_record_count <= snapshot.effective_top_k
        assert snapshot.index_revision == result.index_revision == summary["index_revision"]
        assert all(chunk.file == "report.txt" for chunk in snapshot.chunks)
        assert "_query_evidence" not in result.model_dump() and "chunks_sha256" not in result.model_dump_json()
    assert len(server.prompts) == 2


@pytest.mark.parametrize("encoding", ["utf-8-sig", "utf-16-le", "utf-16-be", "utf-32-le", "utf-32-be", "cp1251"])
def test_search_russian_csv_by_contents(server, rebuild_corpus, encoding):
    documents, _ = rebuild_corpus
    table = "Порт;Отправление\r\nСеверодвинск;19:45"
    text = "\ufeff" + table if encoding.startswith(("utf-16", "utf-32")) else table
    (documents / "export.csv").write_bytes(text.encode(encoding))
    assert server.runtime.rebuild()["ready"]
    response = server.client.post("/api/v1/query", headers=QUERY,
                                  json={"question": "Северодвинск", "top_k": 1})
    assert response.status_code == 200
    source, = response.json()["sources"]
    assert (source["file"], source["excerpt"]) == ("export.csv", table)
    assert (source["line_start"], source["line_end"]) == (1, 2)
    assert server.prompts[0]["context"] == "[source: export.csv | lines 1-2]\n" + table


def test_csv_trip_in_last_rows_includes_column_names(server, rebuild_corpus, api_opener):
    documents, _ = rebuild_corpus
    header = "Рейс;Откуда;Куда;Прибытие;Отправление"
    trip = "М-90;Архангельск;Северодвинск;20:30;19:45"
    rows = [header]
    for i in range(1, 90):
        port = "Холмогоры" if i < 21 else "Архангельск"
        rows.append(f"М-{i};{port};Новодвинск;12:{i % 60:02};11:{i % 60:02}")
    rows.append(trip)
    schedule = documents / "Рейсы.csv"
    schedule.write_bytes("\r\n".join(rows).encode("utf-8-sig"))
    assert server.runtime.rebuild()["ready"]

    question = "Во сколько можно уехать из Архангельска в Северодвинск?"
    config = {"server": "http://testserver", "api_key": QUERY_KEY, "timeout": 1, "request_id": "trip"}
    args = cli.parser().parse_args(["ask", question])
    sources = cli.execute(args, config, api_opener)["sources"]
    assert trip in sources[0]["excerpt"] and sources[0]["line_end"] == len(rows)
    assert 2 <= len(sources) <= 8
    columns = sources[1]
    assert (columns["file"], columns["line_start"], columns["line_end"]) == ("Рейсы.csv", 1, 1)
    assert columns["excerpt"] == header and not columns["synthetic"] and columns["score"] is None
    context = server.prompts[0]["context"]
    assert trip in context and "[source: Рейсы.csv | line 1]\n" + header in context
    assert context.count(header) == 1

    args = cli.parser().parse_args(["ask", question, "--top-k", "1"])
    assert cli.execute(args, config, api_opener)["sources"] == sources[:1]

    # Ranking uses the same snapshot for columns and rows. The API must
    # still refuse to send a stale schedule to the model.
    schedule.write_text("Отправление;Прибытие\n07:30;09:15", encoding="utf-8")
    hits, _ = core.retrieve_relevant_docs_with_debug(core.vectordb, question, 8)
    assert trip in hits[0].page_content and hits[1].page_content == header
    assert hits[1].metadata["line_start"] == hits[1].metadata["line_end"] == 1
    with pytest.raises(cli.CLIError) as failure:
        cli.execute(cli.parser().parse_args(["ask", question]), config, api_opener)
    assert failure.value.payload["error"]["code"] == "index_not_ready"
    assert "localrag index rebuild" in str(failure.value)
    assert len(server.prompts) == 2


def test_text_source_lines_survive_rebuild_reload_and_form_rendering(server, server_ui, rebuild_corpus, api_opener):
    documents, _ = rebuild_corpus
    excerpt = "Flight booking\r\rTallinn arrivals\r\nDisplay the report at the gate."
    # The second paragraph starts on line 3 and cannot fit in the first chunk.
    body = "first section " * 33 + "\n\n" + excerpt
    (documents / "report.txt").write_bytes(body.encode())
    summary = server.runtime.rebuild()
    assert summary["ready"] and summary["indexed_file_count"] == 1
    for reload_index in (False, True):
        if reload_index:
            core.vectordb = None
            assert core.load_persisted_index()
        response = server.client.post("/api/v1/query", headers=QUERY, json={"question": "Tallinn", "top_k": 1})
        assert response.status_code == 200 and response.json()["index_revision"] == summary["index_revision"]
        source, = response.json()["sources"]
        assert source["excerpt"] == excerpt and not source["synthetic"]
        assert (source["file"], source["page"], source["line_start"], source["line_end"]) == (
            "report.txt", None, 3, 6)
        context = "[source: report.txt | lines 3-6]\n" + excerpt
        assert server.prompts[-1]["context"] == context
        form = server_ui.post("/api/ask", headers=QUERY, data={"question": "Tallinn", "topk": "1", "lang": "en"})
        assert form.status_code == 200 and "report.txt | lines 3-6" in form.text
        assert server.prompts[-1]["context"] == context
        options = cli.parser().parse_args(["ask", "Tallinn", "--top-k", "1"])
        config = {"server": "http://testserver", "api_key": QUERY_KEY, "timeout": 1, "request_id": "lines"}
        reply = cli.execute(options, config, api_opener)
        assert reply["sources"] == [source] and reply["index_revision"] == summary["index_revision"]
        assert server.prompts[-1]["context"] == context


def test_pdf_first_page_matches_index_query_context_and_sources(server, rebuild_corpus, write_pdf):
    documents, _ = rebuild_corpus
    write_pdf(documents / "shipment.pdf", "Delivery instructions\nFor international shipments\n"
              "Store equipment in Tallinn\nKeep the signed receipt")
    summary = server.runtime.rebuild()
    assert summary["ready"] and summary["indexed_file_count"] == 2
    response = server.client.post("/api/v1/query", headers=QUERY, json={"question": "Tallinn", "top_k": 1})
    assert response.status_code == 200 and response.json()["index_revision"] == summary["index_revision"]
    source, = response.json()["sources"]
    assert source["excerpt"].splitlines()[2] == "Store equipment in Tallinn"
    assert (source["file"], source["page"], source["line_start"], source["line_end"]) == (
        "shipment.pdf", 1, 1, 4)
    assert not source["synthetic"]
    assert server.prompts[0]["context"] == "[source: shipment.pdf | page 1 | lines 1-4]\n" + source["excerpt"]


@pytest.mark.parametrize(("line", "question"), [
    ("Departure: 19:45", 'When is departure according to "Harbor timetable"?'),
    ("Delivery date: 2026-12-31", 'What is the delivery date in "Harbor timetable"?'),
])
def test_short_pdf_schedule_reaches_query_and_context(server, rebuild_corpus, write_pdf, line, question):
    documents, _ = rebuild_corpus
    write_pdf(documents / "Harbor timetable.pdf", "", "Page 2", line)
    assert server.runtime.rebuild()["ready"]
    response = server.client.post("/api/v1/query", headers=QUERY, json={"question": question, "top_k": 1})
    assert response.status_code == 200
    source, = response.json()["sources"]
    assert source["excerpt"] == line
    assert not source["synthetic"]
    assert (source["file"], source["page"], source["line_start"], source["line_end"]) == (
        "Harbor timetable.pdf", 3, 1, 1)
    assert server.prompts[0]["context"] == "[source: Harbor timetable.pdf | page 3 | line 1]\n" + line


def test_pdf_pages_match_across_interfaces_and_reload(
        server, server_ui, rebuild_corpus, api_opener, monkeypatch, policy_pdf):
    from scripts.web_response import parse_web_response

    pdf = policy_pdf
    monkeypatch.setattr(core, "_current_docs_path", pdf.root)
    built = server.runtime.rebuild()
    assert built["ready"] and built["indexed_file_count"] == 2
    revision = built["index_revision"]
    assert revision
    prompts = []

    def echo(context, question, model_name, role_prompt=None):
        prompts.append(context)
        line, = [line for line in context.splitlines() if "stores backups" in line]
        return line

    monkeypatch.setattr(core, "ollama_chat", echo)
    payload = {"question": pdf.question, "answer_language": "en"}
    locations = ("page 3 | lines 1-3", "page 1 | lines 1-2", "filename metadata")
    original = None
    for phase in ("built", "reloaded"):
        if phase == "reloaded":
            core.vectordb = None
            assert core.load_persisted_index()
            assert server.runtime.index()["status"] == "ready_loaded"
        prompts.clear()
        search = Mock(wraps=core.vectordb.similarity_search_with_score)
        monkeypatch.setattr(core.vectordb, "similarity_search_with_score", search)
        for expected_calls, count in enumerate((1, 3), start=1):
            response = server.client.post("/api/v1/query", headers=QUERY, json={**payload, "top_k": count})
            assert response.status_code == 200
            assert search.call_count == len(prompts) == expected_calls
            pdf.check(response.json(), revision, count)
        rows = response.json()["sources"]
        if phase == "built":
            original = rows
        else:
            assert rows == original
        for expected_calls, visible in enumerate((True, False), start=3):
            args = ["ask", pdf.question, "--top-k", "3", "--language", "en"]
            if not visible:
                args.append("--no-sources")
            config = dict(server="http://testserver", api_key=QUERY_KEY, timeout=1,
                          request_id=f"pdf-{phase}-{visible}")
            reply = cli.execute(cli.parser().parse_args(args), config, api_opener)
            assert reply["request_id"] == config["request_id"]
            assert search.call_count == len(prompts) == expected_calls
            pdf.check(reply, revision, 3 if visible else 0)
            if visible:
                assert reply["sources"] == rows
        data = {**payload, "topk": "3"}
        form = server_ui.post("/api/ask", headers=QUERY, data=data)
        assert search.call_count == len(prompts) == 5
        with monkeypatch.context() as web_settings:
            web_settings.setattr(core, "SERVER_MODE", False)
            web_settings.setattr(main, "server_settings", replace(main.server_settings, mode="web"))
            web = TestClient(main.app).post("/api/ask", data=data)
        for response in (form, web):
            assert response.status_code == 200
            answer, blocks = parse_web_response(response.text)
            assert answer == pdf.answer and len(blocks) == 3
            for block, row, location in zip(blocks, rows, locations):
                label, excerpt = block.split("\n", 1)
                expected = f"{pdf.name} | {location}]"
                assert label.replace("\\", "/").endswith(expected)
                if response is form:
                    assert label == "[" + expected
                assert excerpt == row["excerpt"]
        context = [f"[source: Archive policy.pdf | {location}]\n{row['excerpt']}"
                   for row, location in zip(rows, locations)]
        assert prompts == [context[0]] + ["\n---\n".join(context)] * 5
        assert search.call_count == len(prompts) == 6


@pytest.mark.parametrize("other_file", [False, True], ids=["only-subtree", "partial-corpus"])
@pytest.mark.parametrize("failure", ["classify", "open"])
def test_unreadable_subtree_cannot_retire_a_working_index(
        server, rebuild_corpus, monkeypatch, caplog, failure, other_file):
    documents, index = rebuild_corpus
    subtree = documents / "PRIVATE_SUBTREE"
    subtree.mkdir()
    (documents / "report.txt").rename(subtree / "report.txt")
    if other_file:
        (documents / "cover.md").write_text("Cover sheet for the reports.", encoding="utf-8")
    initial = server.runtime.rebuild()
    assert initial["ready"] and initial["indexed_file_count"] == 1 + other_file
    previous = core.vectordb
    snapshot = {p.name: p.read_bytes() for p in index.iterdir()}
    assert set(snapshot) == {"index.meta.json", "index.faiss", "index.pkl"}
    core.pending_changes.append("pending")
    classify, scan = os.DirEntry.is_dir, os.scandir
    failures = []

    def is_directory(entry, **kwargs):
        if Path(entry.path) == subtree:
            failures.append("classify")
            raise PermissionError("PRIVATE_SUBTREE")
        return classify(entry, **kwargs)

    def open_directory(path):
        if path in (subtree, str(subtree)):
            failures.append("open")
            raise PermissionError("PRIVATE_SUBTREE")
        return scan(path)

    embeddings = Mock(wraps=core.get_embeddings)
    with monkeypatch.context() as patch:
        patch.setattr(core, "get_embeddings", embeddings)
        if failure == "classify":
            patch.setattr(os.DirEntry, "is_dir", is_directory)
        else:
            patch.setattr(os, "scandir", open_directory)
        receipt = server.client.post("/api/v1/index/rebuild", headers=ADMIN)
        assert receipt.status_code == 202
        server.runtime.jobs.pool.shutdown(wait=True)

    job = server.client.get(f'/api/v1/jobs/{receipt.json()["job_id"]}', headers=ADMIN).json()
    state = server.client.get("/api/v1/index", headers=QUERY).json()
    saved = {p.name: p.read_bytes() for p in index.iterdir()}
    assert failures == [failure]
    outcome = (job["status"], state["status"], state["indexed_file_count"], saved == snapshot)
    assert outcome == ("failed", "build_failed", initial["indexed_file_count"], True), outcome
    assert job["result"] is None and job["error"]["code"] == "operation_failed"
    assert state["needs_reindex"] and not state["ready"] and state["index_revision"] == initial["index_revision"]
    assert core.vectordb is previous and core.pending_changes == ["pending"]
    embeddings.assert_not_called()
    assert server.client.get("/health/live").status_code == 200
    assert server.client.get("/health/ready").status_code == 503
    denied = server.client.post("/api/v1/query", headers=QUERY, json={"question": "report"})
    assert_error(denied, 503, "index_not_ready")
    assert not server.prompts and "PRIVATE_SUBTREE" not in str(job) + str(state) + denied.text + caplog.text

    core.vectordb = None
    assert core.load_persisted_index() and server.runtime.ready()
    assert server.runtime.index()["index_revision"] == initial["index_revision"]
    answer = server.client.post("/api/v1/query", headers=QUERY, json={"question": "report"})
    assert answer.status_code == 200 and answer.json()["index_revision"] == initial["index_revision"]
    assert any(row["file"] == "PRIVATE_SUBTREE/report.txt" and "Friday" in row["excerpt"]
               for row in answer.json()["sources"] if not row["synthetic"])


def test_rebuild_uses_the_current_scan_after_a_file_was_removed(server, rebuild_corpus):
    documents, index = rebuild_corpus
    (documents / "cover.md").write_text("Cover sheet", encoding="utf-8")
    initial = server.runtime.rebuild()
    assert initial["ready"] and initial["indexed_file_count"] == 2
    (documents / "report.txt").rename(documents.parent / "removed.txt")
    updated = server.runtime.rebuild()
    assert updated["ready"] and updated["indexed_file_count"] == 1
    assert updated["index_revision"] != initial["index_revision"]
    core.vectordb = None
    assert core.load_persisted_index()
    assert server.runtime.index()["index_revision"] == updated["index_revision"]
    assert {Path(d.metadata["source"]).name for d in core.vectordb.docstore._dict.values()} == {"cover.md"}
    assert b"report.txt" not in (index / "index.pkl").read_bytes()


@pytest.mark.parametrize("when", ["before-read", "after-read"])
@pytest.mark.parametrize("replacement", ["directory", "redirect"])
def test_rebuild_preserves_scanned_files_until_embedding(
        server, rebuild_corpus, monkeypatch, caplog, when, replacement):
    import stat

    documents, index = rebuild_corpus
    (documents / "cover.md").write_text("Cover sheet", encoding="utf-8")
    source = documents / "PRIVATE_SOURCE.txt"
    (documents / "report.txt").rename(source)
    initial = server.runtime.rebuild()
    assert initial["ready"] and initial["indexed_file_count"] == 2
    previous = core.vectordb
    snapshot = {p.name: p.read_bytes() for p in index.iterdir()}
    assert set(snapshot) == {"index.meta.json", "index.faiss", "index.pkl"}
    core.pending_changes.append("pending")
    read, lstat = core.load_text_like_documents, Path.lstat
    reads = []
    detached = documents.parent / "detached.txt"
    changed = False

    def load(path):
        nonlocal changed
        reads.append(path.name)
        docs = read(path)
        # All files were classified before the loader opens cover.md.
        if path.name == ("cover.md" if when == "before-read" else source.name):
            if replacement == "directory":
                source.rename(detached)
                source.mkdir()
            changed = True
        return docs

    def metadata(path, *args, **kwargs):
        if path == source and changed and replacement == "redirect":
            return SimpleNamespace(st_mode=stat.S_IFREG, st_file_attributes=0x400)
        return lstat(path, *args, **kwargs)

    embeddings = Mock(wraps=core.get_embeddings)
    with monkeypatch.context() as patch:
        patch.setattr(core, "get_embeddings", embeddings)
        patch.setattr(core, "load_text_like_documents", load)
        patch.setattr(Path, "lstat", metadata)
        receipt = server.client.post("/api/v1/index/rebuild", headers=ADMIN)
        assert receipt.status_code == 202
        server.runtime.jobs.pool.shutdown(wait=True)

    job = server.client.get(f'/api/v1/jobs/{receipt.json()["job_id"]}', headers=ADMIN).json()
    state = server.client.get("/api/v1/index", headers=QUERY).json()
    saved = {p.name: p.read_bytes() for p in index.iterdir()}
    assert changed
    outcome = (job["status"], state["status"], state["indexed_file_count"], saved == snapshot, reads)
    expected_reads = ["cover.md"] if when == "before-read" else ["cover.md", source.name]
    assert outcome == ("failed", "build_failed", 2, True, expected_reads), outcome
    embeddings.assert_not_called()
    assert job["result"] is None and job["error"]["code"] == "operation_failed"
    assert state["needs_reindex"] and not state["ready"] and state["index_revision"] == initial["index_revision"]
    assert core.vectordb is previous and core.pending_changes == ["pending"]
    assert server.client.get("/health/ready").status_code == 503
    denied = server.client.post("/api/v1/query", headers=QUERY, json={"question": "report"})
    assert_error(denied, 503, "index_not_ready")
    assert not server.prompts and "PRIVATE_SOURCE" not in str(job) + str(state) + denied.text + caplog.text

    if replacement == "directory":
        source.rmdir()
        detached.rename(source)
    core.vectordb = None
    assert core.load_persisted_index() and server.runtime.ready()
    assert server.runtime.index()["index_revision"] == initial["index_revision"]
    recovered = server.runtime.rebuild()
    assert recovered["ready"] and recovered["indexed_file_count"] == 2
    assert recovered["index_revision"] != initial["index_revision"]


@pytest.mark.parametrize("fault", ["read", "metadata", "disappeared", "split"])
def test_rebuild_stops_before_publishing_incomplete_corpus(server, rebuild_corpus, monkeypatch, caplog, fault):
    documents, index = rebuild_corpus
    revision = server.runtime.rebuild()["index_revision"]
    previous = core.vectordb
    assert revision and previous is not server.store and server.runtime.ready()
    before = {p.name: p.read_bytes() for p in index.iterdir()}
    assert {"index.meta.json", "index.faiss", "index.pkl"} <= before.keys()
    denied = documents / "second_PRIVATE_FILENAME.txt"
    denied.write_text("second text", encoding="utf-8")
    embeddings = core.get_embeddings
    embedded = []

    def observe_embeddings():
        embedded.append(True)
        return embeddings()

    monkeypatch.setattr(core, "get_embeddings", observe_embeddings)
    if fault == "split":
        target, method = core.RecursiveCharacterTextSplitter, "split_documents"
        original = target.split_documents

        def inject_fault(self, docs):
            if docs[0].page_content == "second text":
                raise ValueError("PRIVATE_FILENAME")
            return original(self, docs)

    else:
        target, method = type(denied), "read_bytes" if fault == "read" else "lstat"
        original = getattr(target, method)

        def inject_fault(path, *args, **kwargs):
            if path == denied:
                if fault == "disappeared":
                    raise FileNotFoundError("PRIVATE_FILENAME")
                raise PermissionError("PRIVATE_FILENAME")
            return original(path, *args, **kwargs)

    monkeypatch.setattr(target, method, inject_fault)
    receipt = server.client.post("/api/v1/index/rebuild", headers={**ADMIN, "X-Request-ID": "req_rebuild"})
    assert receipt.status_code == 202
    server.runtime.jobs.pool.shutdown(wait=True)
    response = server.client.get(f'/api/v1/jobs/{receipt.json()["job_id"]}', headers=ADMIN)
    job = response.json()
    assert response.status_code == 200 and job["status"] == "failed", job
    assert job["result"] is None and job["error"]["code"] == "operation_failed"
    assert job["error"]["request_id"] == "req_rebuild"
    assert not embedded and core.vectordb is previous
    assert {p.name: p.read_bytes() for p in index.iterdir()} == before
    state = server.client.get("/api/v1/index", headers=QUERY)
    assert state.json()["status"] == "build_failed" and state.json()["needs_reindex"]
    assert state.json()["index_revision"] == revision and not state.json()["ready"]
    assert server.client.get("/health/ready").status_code == 503
    assert_error(server.client.post("/api/v1/query", json={"question": "report"}, headers=QUERY),
                 503, "index_not_ready")
    assert "PRIVATE_FILENAME" not in response.text + state.text + caplog.text + core.get_localized_status()
    monkeypatch.setattr(target, method, original)
    core.vectordb = None
    assert core.load_persisted_index()
    assert core.get_index_snapshot()["index_revision"] == revision
    assert core.get_index_snapshot()["indexed_file_count"] == 1
    recovered = server.runtime.rebuild()
    assert recovered["index_revision"] != revision and recovered["indexed_file_count"] == 2
    assert server.runtime.ready()


@pytest.mark.parametrize("fault", ["embedding", "edit", "missing", "directory", "redirect", "denied", "listing"])
def test_rebuild_rechecks_sources_before_replacing_snapshot(server, rebuild_corpus, monkeypatch, caplog, fault):
    import stat

    documents, index = rebuild_corpus
    revision = server.runtime.rebuild()["index_revision"]
    previous = core.vectordb
    before = {p.name: p.read_bytes() for p in index.iterdir()}
    assert revision and server.runtime.ready() and set(before) == {"index.meta.json", "index.faiss", "index.pkl"}
    source = documents / "new_PRIVATE_SOURCE.txt"
    source.write_text("Second report.", encoding="utf-8")
    core.pending_changes.append(source.name)
    detached = documents.parent / "detached.txt"
    staged = []
    write_metadata = core.write_embedding_index_metadata
    lstat = Path.lstat

    def finish_stage(rev, *, directory):
        write_metadata(rev, directory=directory)
        staged.append({p.name for p in directory.iterdir()})
        if fault == "edit":
            source.write_text("New text during indexing.", encoding="utf-8")
        if fault in ("missing", "directory"):
            source.rename(detached)
            if fault == "directory":
                source.mkdir()

    def metadata(path, *args, **kwargs):
        if staged and path == source:
            if fault == "denied":
                raise PermissionError("PRIVATE_SOURCE")
            if fault == "redirect":
                return SimpleNamespace(st_mode=stat.S_IFREG, st_file_attributes=0x400)
        return lstat(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        if fault == "listing":
            scan = os.scandir

            def list_directory(path):
                if staged and path in (documents, str(documents)):
                    raise PermissionError("PRIVATE_SOURCE")
                return scan(path)

            patch.setattr(os, "scandir", list_directory)
        elif fault == "embedding":
            embeddings = core.get_embeddings()
            embed = embeddings.embed_documents

            def detach_during_embedding(texts):
                vectors = embed(texts)
                source.rename(detached)
                return vectors

            patch.setattr(embeddings, "embed_documents", detach_during_embedding)
            patch.setattr(core, "get_embeddings", lambda: embeddings)
        patch.setattr(core, "write_embedding_index_metadata", finish_stage)
        patch.setattr(Path, "lstat", metadata)
        receipt = server.client.post("/api/v1/index/rebuild", headers=ADMIN)
        assert receipt.status_code == 202
        server.runtime.jobs.pool.shutdown(wait=True)
        job = server.client.get(f'/api/v1/jobs/{receipt.json()["job_id"]}', headers=ADMIN).json()
        assert staged == [set(before)]
        state = server.client.get("/api/v1/index", headers=QUERY).json()
        ready = server.client.get("/health/ready")
        denied = server.client.post("/api/v1/query", headers=QUERY, json={"question": "report"})
        kept_store = core.vectordb is previous
        pending = list(core.pending_changes)
        kept_snapshot = {p.name: p.read_bytes() for p in index.iterdir()} == before
        core.vectordb = None
        core.indexed_file_count = 0
        core.set_index_status("loading")
        # A denied root listing also prevents loading the previous revision.
        if fault == "listing":
            assert not core.load_persisted_index()
            patch.setattr(os, "scandir", scan)
        loaded = core.load_persisted_index()
        outcome = (job["status"], ready.status_code, denied.status_code, kept_store, kept_snapshot, loaded)
        assert outcome == ("failed", 503, 503, True, True, True), outcome
        assert pending == [source.name] and not core.pending_changes
        assert job["result"] is None and job["error"]["code"] == "operation_failed"
        assert state["status"] == "build_failed" and state["needs_reindex"] and not state["ready"]
        assert state["index_revision"] == revision and state["indexed_file_count"] == 1
        assert_error(denied, 503, "index_not_ready")
        assert not server.prompts and "PRIVATE_SOURCE" not in str(job) + str(state) + denied.text + caplog.text
        assert server.runtime.index()["index_revision"] == revision and server.runtime.ready()

    if fault == "directory":
        source.rmdir()
    if detached.exists():
        detached.rename(source)
    recovered = server.runtime.rebuild()
    assert recovered["ready"] and recovered["index_revision"] != revision and recovered["indexed_file_count"] == 2
    core.vectordb = None
    assert core.load_persisted_index() and server.runtime.index()["index_revision"] == recovered["index_revision"]


@pytest.mark.parametrize("fault", [
    "index.faiss", "index.pkl", "index.meta.json", "missing_vectors", "missing_documents",
    "unreadable", "unverified", "missing_revision", "changed_revision",
])
def test_restore_checks_the_whole_revision_before_loading(server, rebuild_corpus, monkeypatch, fault):
    documents, index = rebuild_corpus
    report = documents / "report.txt"
    report.write_text("The Friday report is in Copenhagen.", encoding="utf-8")
    old_revision = server.runtime.rebuild()["index_revision"]
    first = {p.name: p.read_bytes() for p in index.iterdir()}
    report.write_text("The July report is in Rome.", encoding="utf-8")
    revision = server.runtime.rebuild()["index_revision"]
    second = {p.name: p.read_bytes() for p in index.iterdir()}
    assert old_revision != revision
    assert all(first[n] != second[n] for n in ("index.faiss", "index.pkl", "index.meta.json"))
    core.vectordb = None
    core.indexed_file_count = 0
    with monkeypatch.context() as patch:
        if fault in first:
            (index / fault).write_bytes(first[fault])
        elif fault in ("missing_vectors", "missing_documents"):
            (index / ("index.faiss" if fault == "missing_vectors" else "index.pkl")).unlink()
        elif fault == "unreadable":
            original = Path.open

            def deny(path, *args, **kwargs):
                if path == index / "index.pkl":
                    raise PermissionError("fixture")
                return original(path, *args, **kwargs)

            patch.setattr(Path, "open", deny)
        else:
            meta = json.loads(second["index.meta.json"])
            if fault == "unverified":
                meta.pop("index_snapshot_sha256", None)
            elif fault == "missing_revision":
                del meta["index_revision"]
            else:
                meta["index_revision"] = old_revision
            core.INDEX_METADATA_FILE.write_text(json.dumps(meta), encoding="utf-8")
        patch.setattr(core, "get_embeddings", lambda: pytest.fail("invalid snapshot reached embeddings"))
        patch.setattr(core.FAISS, "load_local", lambda *a, **k: pytest.fail("unexpected deserialization"))
        assert not core.load_persisted_index()
        state = core.get_index_snapshot()
        assert state["needs_reindex"] and state["index_revision"] is None and not state["ready"]
        assert server.client.get("/health/ready").status_code == 503
        assert_error(server.client.post("/api/v1/query", json={"question": "report"}, headers=QUERY),
                     503, "index_not_ready")

    for name, payload in second.items():
        (index / name).write_bytes(payload)
    assert core.load_persisted_index()
    answer = server.client.post("/api/v1/query", json={"question": "report"}, headers=QUERY)
    assert answer.status_code == 200 and answer.json()["index_revision"] == revision
    sources = answer.json()["sources"]
    assert {s["file"] for s in sources} == {"report.txt"}
    assert [s["excerpt"] for s in sources if not s["synthetic"]] == ["The July report is in Rome."]
    assert "Copenhagen" not in answer.text


@pytest.mark.parametrize("fault", ["missing", "file", "denied"])
def test_reload_requires_access_to_the_corpus_directory(server, rebuild_corpus, monkeypatch, caplog, fault):
    documents, index = rebuild_corpus
    revision = server.runtime.rebuild()["index_revision"]
    snapshot = {p.name: p.read_bytes() for p in index.iterdir()}
    core.vectordb = None
    core.indexed_file_count = 0
    core.set_index_status("loading")
    embed = Mock(wraps=core.get_embeddings)
    load = Mock(wraps=core.FAISS.load_local)
    monkeypatch.setattr(core, "get_embeddings", embed)
    monkeypatch.setattr(core.FAISS, "load_local", load)
    with monkeypatch.context() as patch:
        if fault == "denied":
            scan = os.scandir

            def unavailable(path):
                if path in (documents, str(documents)):
                    raise PermissionError("PRIVATE_CORPUS_ERROR")
                return scan(path)

            patch.setattr(os, "scandir", unavailable)
        else:
            detached = documents.with_name("detached")
            documents.rename(detached)
            if fault == "file":
                documents.write_text("not a directory", encoding="utf-8")
        try:
            loaded = core.load_persisted_index()
            ready = server.client.get("/health/ready")
            response = server.client.post("/api/v1/query", headers=QUERY, json={"question": "report"})
            stale_source = any("Friday" in row["excerpt"] for row in response.json().get("sources", []))
            assert (loaded, ready.status_code, response.status_code, stale_source) == (
                False, 503, 503, False)
            assert_error(response, 503, "index_not_ready")
            assert "Friday" not in response.text
            assert not server.prompts
            assert core.needs_reindex
            with pytest.raises(ServiceError) as error:
                server.runtime.rebuild()
            assert error.value.code == "operation_failed"
            state = server.client.get("/api/v1/index", headers=QUERY)
            assert state.json() == {"status": "build_failed", "ready": False, "indexed_file_count": 0,
                                    "needs_reindex": True, "index_revision": None}
            assert server.client.get("/health/live").status_code == 200
            assert server.client.get("/health/ready").status_code == 503
            for value in (str(documents), "PRIVATE_CORPUS_ERROR"):
                assert value not in ready.text + response.text + state.text + caplog.text
            embed.assert_not_called()
            load.assert_not_called()
            assert {p.name: p.read_bytes() for p in index.iterdir()} == snapshot
        finally:
            if fault != "denied":
                if fault == "file":
                    documents.unlink()
                detached.rename(documents)

    assert core.load_persisted_index()
    embed.assert_called_once_with()
    load.assert_called_once()
    assert server.client.get("/health/ready").status_code == 200
    reply = server.client.post("/api/v1/query", headers=QUERY, json={"question": "report"})
    assert reply.status_code == 200 and reply.json()["index_revision"] == revision
    assert any("Friday" in row["excerpt"] for row in reply.json()["sources"])


def test_empty_mount_at_startup_preserves_snapshot_until_explicit_rebuild(server, rebuild_corpus, monkeypatch):
    documents, index = rebuild_corpus
    revision = server.runtime.rebuild()["index_revision"]
    snapshot = {p.name: p.read_bytes() for p in index.iterdir()}
    source = documents / "report.txt"
    moved = documents.with_name("detached.txt")
    source.rename(moved)
    core.vectordb = None
    core.indexed_file_count = 0
    core.set_index_status("loading")
    with monkeypatch.context() as patch:
        patch.setattr(core, "get_embeddings", lambda: pytest.fail("empty mount reached embeddings"))
        patch.setattr(core.FAISS, "load_local", lambda *a, **k: pytest.fail("empty mount loaded FAISS"))
        assert not core.load_persisted_index()
        main.run_reindex_job(trigger="startup")
        state = server.client.get("/api/v1/index", headers=QUERY).json()
        assert state["status"] == "no_documents" and state["index_revision"] is None
        assert not state["ready"] and state["indexed_file_count"] == 0
        assert server.client.get("/health/live").status_code == 200
        assert server.client.get("/health/ready").status_code == 503
        denied = server.client.post("/api/v1/query", headers=QUERY, json={"question": "report"})
        assert_error(denied, 503, "index_not_ready")
        assert "Friday" not in denied.text and not server.prompts
        assert {p.name: p.read_bytes() for p in index.iterdir()} == snapshot

    moved.rename(source)
    assert core.load_persisted_index()
    assert core.get_index_snapshot()["index_revision"] == revision
    source.rename(moved)
    assert server.runtime.rebuild()["status"] == "no_documents"
    assert not core.INDEX_METADATA_FILE.exists()
    moved.rename(source)
    assert not core.load_persisted_index()


@pytest.fixture
def indexed_contract(contract_fixture, server, rebuild_corpus, monkeypatch):
    from fixture_server import fixture_workers, observe_index_access

    control, _, event, hold = contract_fixture
    corpus, index = rebuild_corpus
    name = "contracts/evidence.txt"
    (corpus / "contracts").mkdir()
    (corpus / "report.txt").rename(corpus / name)
    (corpus / name).write_text(
        "Fixture backup policy\nThe fixture operator stores backups in the Cedar vault.\nRecovery checks run each Friday.",
        encoding="utf-8",
    )
    chat, build = fixture_workers(control.state, event, hold, core.build_vectorstore)
    monkeypatch.setattr(core, "ollama_chat", chat)
    monkeypatch.setattr(core, "build_vectorstore", build)
    embeddings, load = observe_index_access(event, core.get_embeddings, core.FAISS.load_local)
    monkeypatch.setattr(core, "get_embeddings", embeddings)
    monkeypatch.setattr(core.FAISS, "load_local", staticmethod(load))
    initial = server.runtime.rebuild()["index_revision"]
    config = json.loads(core.INDEX_METADATA_FILE.read_bytes())
    assert config["index_revision"] == initial
    return corpus, index, config


def test_model_policy_in_memory(contract_fixture, server, indexed_contract, monkeypatch, request):
    """Reuse the managed policy checks with new configuration objects in one interpreter."""
    from test_runtime_lifecycle import exercise_model_policy

    control, client, _, _ = contract_fixture
    _, index, _ = indexed_contract
    control.secret = control.state / "server-keys.json"
    control.write_secret()
    main.SERVER_PROFILE_FILE.write_text('{"qa_sentinel":"fixture-profile-persist"}', encoding="utf-8")
    control.env = {"LLM_MODEL": client.model, "LOCALRAG_ALLOWED_MODELS": client.model + ",fixture/second:latest"}
    current = None

    def configure(phase):
        nonlocal current
        if current is not None:
            current.executor.close()
            current.jobs.close()
            control.event_offset = (control.state / "events.jsonl").stat().st_size
            core.vectordb = None
            core.indexed_file_count = 0
            core.set_index_status("loading")
            assert core.load_persisted_index()

        with monkeypatch.context() as env:
            env.setenv("LOCALRAG_MODE", "server")
            env.setenv("LOCALRAG_API_KEYS_FILE", str(control.secret))
            env.delenv("LOCALRAG_ALLOWED_MODELS", raising=False)
            for name, value in control.env.items():
                env.setenv(name, value)
            settings = ServerSettings.from_env()
        current = ServerRuntime(settings, main)
        current.startup_done = True
        current.refresh_inventory()
        app = FastAPI()
        install_api(app, current)
        install_observed_middleware(app, settings, KeyStore.load(settings.keys_file))
        monkeypatch.setattr(main, "server_runtime", current)
        monkeypatch.setattr(server, "client", TestClient(app))

    try:
        configure("initial")
        result = exercise_model_policy(control, client, index, configure)
    finally:
        if current is not None:
            current.executor.close()
            current.jobs.close()
    assert {phase["pid"] for phase in result["phases"].values()} == {os.getpid()}
    assert not server.prompts
    record = json.dumps({**result, "http": client.exchanges})
    for private in (control.state.name, client.model, "fixture/second", client.question, "Cedar vault", QUERY_KEY, ADMIN_KEY):
        assert private not in record
    request.node.user_properties.append(("in_memory_policy", record))


@pytest.mark.parametrize("fault", ["wrong_worker", "denied_work", "role_error", "unfiltered_catalogue"])
def test_model_policy_rejects_inconsistent_evidence(contract_fixture, server, indexed_contract, monkeypatch, fault):
    from test_runtime_lifecycle import check_model_policy

    control, client, event, _ = contract_fixture
    _, _, config = indexed_contract
    second = "fixture/second:latest"
    server.runtime.default_model, server.runtime.allowed_models = second, [second]
    send, chat = client.request, core.ollama_chat
    injected = []

    def wrong_worker(context, question, model_name, role_prompt=None):
        assert model_name == second
        injected.append(fault)
        return chat(context, question, client.model, role_prompt)

    def inconsistent(method, path, **kwargs):
        response = send(method, path, **kwargs)
        body = response.json()
        if path == "/api/v1/models" and fault == "unfiltered_catalogue":
            body["models"].append({"name": client.model, "available": True})
        elif response.status_code == 403 and fault == "role_error":
            body["error"]["code"] = "forbidden"
        elif response.status_code == 403 and fault == "denied_work":
            event("retrieval_started")
        else:
            return response
        injected.append(fault)
        response._content = json.dumps(body).encode()
        return response

    if fault == "wrong_worker":
        monkeypatch.setattr(core, "ollama_chat", wrong_worker)
    else:
        monkeypatch.setattr(client, "request", inconsistent)
    with pytest.raises(AssertionError):
        check_model_policy(control, client, config["index_revision"], restricted=True)
    assert injected == [fault]


@pytest.mark.parametrize("case", [
    "docs_root", "embedding_model", "embedding_adapter_version", "index_snapshot_sha256",
    "alternate.txt", "contracts/evidence.txt",
])
def test_corpus_identity_in_memory(contract_fixture, server, indexed_contract, monkeypatch, request, case):
    import importlib.util
    from concurrent.futures import ThreadPoolExecutor
    from test_runtime_lifecycle import (
        alternate_corpus, check_corpus_blocked, check_corpus_phase, equivalent_corpus_path, prepare_mismatch,
    )

    control, client, _, _ = contract_fixture
    corpus, index, config = indexed_contract
    initial = config["index_revision"]
    phases = []

    def step(root, previous, *, reload, alternate=None):
        # Exercise the loader on an empty in-memory slot, with no process or lifespan.
        with monkeypatch.context() as settings:
            settings.setenv("LOCALRAG_MODE", "server")
            settings.setenv("INDEX_PATH", str(index))
            settings.setenv("LOCALRAG_DOCS_ROOT", str(root))
            settings.setenv("DOCS_PATH", str(corpus))
            spec = importlib.util.spec_from_file_location("corpus_config", core.__file__)
            configured = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(configured)
        assert configured.get_docs_path() == root.resolve()
        monkeypatch.setattr(core, "_current_docs_path", configured.get_docs_path())
        core.vectordb = None
        core.indexed_file_count = 0
        core.set_index_status("loading")
        control.event_offset = (control.state / "events.jsonl").stat().st_size
        before = {p.name: p.read_bytes() for p in index.iterdir()}
        assert core.load_persisted_index() is reload
        assert {p.name: p.read_bytes() for p in index.iterdir()} == before
        if not reload:
            assert core.needs_reindex and not server.runtime.ready()
            with ThreadPoolExecutor(max_workers=1) as pool:
                control.marker("hold-rebuild")
                try:
                    task = pool.submit(core.rebuild_index, startup=True)
                    control.wait(lambda: any(e["event"] == "rebuild_started"
                                             for e in control.read_events(control.event_offset)))
                    check_corpus_blocked(control, client)
                finally:
                    control.marker("hold-rebuild", False)
                task.result(timeout=10)
        assert server.runtime.ready()
        phase = check_corpus_phase(control, client, index, root, config, previous, reload=reload, alternate=alternate)
        phases.append(phase)
        return phase["revision"]

    if case.endswith(".txt"):
        other = control.state / "second-corpus"
        alternate_corpus(corpus, other, case)
        step(equivalent_corpus_path(corpus), initial, reload=True)
        second = step(other, initial, reload=False, alternate=case)
        assert step(corpus, second, reload=False) != initial
    else:
        assert prepare_mismatch(index, case) == config
        if case.startswith("embedding_"):
            meta = json.loads(core.INDEX_METADATA_FILE.read_bytes())
            assert meta[case] != config[case]
            assert meta["index_snapshot_sha256"] == core._index_snapshot_sha256(index, meta)
        rebuilt = step(corpus, initial, reload=False)
        step(corpus, rebuilt, reload=True)
    assert not server.prompts
    assert len({e["request_id"] for e in client.exchanges}) == len(client.exchanges)
    record = json.dumps(dict(case=case, initial_revision=initial, phases=phases, http=client.exchanges))
    for private in (control.state.name, client.question, "Cedar vault", "Maple vault", QUERY_KEY, ADMIN_KEY):
        assert private not in record
    request.node.user_properties.append(("in_memory_corpus", record))


def test_compose_switches_documents_behind_one_mount(server, rebuild_corpus, monkeypatch):
    documents, index = rebuild_corpus
    report = documents / "report.txt"
    stamp = report.stat().st_mtime_ns
    monkeypatch.delenv("SKIP_INDEX_BOOTSTRAP", raising=False)
    monkeypatch.setattr(core, "ollama_chat", lambda context, *a, **k: context.split("\n", 1)[1])

    def start(folder, day):
        # Docker always exposes the same in-container root. Both reports have
        # the same relative path, byte count and modification time.
        monkeypatch.setenv("LOCALRAG_CORPUS_BIND", folder)
        line = f"The report is due {day}."
        report.write_bytes(line.encode())
        os.utime(report, ns=(stamp, stamp))
        monkeypatch.setattr(main, "_index_bootstrap_done", False)
        core.vectordb = None
        core.set_index_status("loading")
        main.ensure_index_ready_on_startup()
        state = server.runtime.index()
        response = server.client.post("/api/v1/query", headers=QUERY,
                                      json={"question": "When is the report due?", "top_k": 1})
        assert response.status_code == 200
        result = response.json()
        source, = result["sources"]
        assert result["answer"] == source["excerpt"] == line
        assert source["file"] == "report.txt" and source["line_start"] == 1
        assert result["index_revision"] == state["index_revision"]
        assert folder not in response.text and folder not in (index / "index.meta.json").read_text(encoding="utf-8")
        return state

    first = start("D:/documents/north", "Friday")
    second = start("D:/documents/south", "Monday")
    same = start("D:/documents/south/.", "Monday")
    restored = start("D:/documents/north", "Friday")
    assert same["status"] == "ready_loaded" and same["index_revision"] == second["index_revision"]
    assert len({state["index_revision"] for state in (first, second, restored)}) == 3

    # A missing bind setting must not silently adopt a Compose snapshot.
    core.vectordb = None
    monkeypatch.delenv("LOCALRAG_CORPUS_BIND")
    monkeypatch.setattr(core, "get_embeddings", lambda: pytest.fail("unexpected embedding load"))
    assert not core.load_persisted_index()


def test_complete_snapshot_still_requires_matching_config(server, rebuild_corpus, monkeypatch):
    documents, index = rebuild_corpus
    monkeypatch.delenv("LOCALRAG_CORPUS_BIND", raising=False)
    revision = server.runtime.rebuild()["index_revision"]
    core.vectordb = None
    with monkeypatch.context() as patch:
        patch.setenv("LOCALRAG_CORPUS_BIND", "/srv/documents")
        patch.setattr(core, "get_embeddings", lambda: pytest.fail("legacy index reached embeddings"))
        assert not core.load_persisted_index()
    for field, value in (("_current_docs_path", documents.parent / "other"),
                         ("_current_embed_model_name", "fixture/alternate"),
                         ("EMBEDDING_ADAPTER_VERSION", -1)):
        with monkeypatch.context() as patch:
            patch.setattr(core, field, value)
            patch.setattr(core, "get_embeddings", lambda: pytest.fail("incompatible config reached embeddings"))
            assert not core.load_persisted_index()
            assert not server.runtime.ready()
    monkeypatch.setattr(core, "_current_docs_path", documents / "subdir" / "..")
    assert core.load_persisted_index()
    assert core.get_index_snapshot()["index_revision"] == revision
    assert {p.name for p in index.iterdir()} == {"index.meta.json", "index.faiss", "index.pkl"}


def test_web_keeps_legacy_index_compatibility_but_server_requires_verification(server, rebuild_corpus, monkeypatch):
    monkeypatch.setattr(core, "SERVER_MODE", False)
    revision = server.runtime.rebuild()["index_revision"]
    assert "index_snapshot_sha256" not in json.loads(core.INDEX_METADATA_FILE.read_bytes())
    core.vectordb = None
    assert core.load_persisted_index()
    assert core.get_index_snapshot()["index_revision"] == revision
    core.vectordb = None
    monkeypatch.setattr(core, "SERVER_MODE", True)
    monkeypatch.setattr(core, "get_embeddings", lambda: pytest.fail("unverified Web snapshot reached embeddings"))
    assert not core.load_persisted_index()
    assert core.needs_reindex and not server.runtime.ready()


@pytest.mark.parametrize("fault", ["embeddings", "save", "incomplete", "index.pkl", "index.meta.json"])
def test_failed_rebuild_never_publishes_an_unsaved_revision(server, rebuild_corpus, monkeypatch, caplog, fault):
    documents, index = rebuild_corpus
    revision = server.runtime.rebuild()["index_revision"]
    previous = core.vectordb
    before = {p.name: p.read_bytes() for p in index.iterdir()}
    (documents / "second.txt").write_text("The second report is due tomorrow.", encoding="utf-8")
    core.pending_changes.append("second.txt")

    def broken_embeddings():
        raise RuntimeError("PRIVATE_STORAGE_PATH")

    def incomplete_save(store, path):
        (Path(path) / "index.faiss").write_bytes(b"partial vectors")
        if fault == "save":
            raise OSError("PRIVATE_STORAGE_PATH")

    replace_file = os.replace

    def interrupted(src, dst, *args, **kwargs):
        if Path(dst) == index / fault:
            raise OSError("PRIVATE_STORAGE_PATH")
        return replace_file(src, dst, *args, **kwargs)

    with monkeypatch.context() as patch:
        if fault == "embeddings":
            patch.setattr(core, "get_embeddings", broken_embeddings)
        elif fault in ("save", "incomplete"):
            patch.setattr(core.FAISS, "save_local", incomplete_save)
        else:
            patch.setattr(os, "replace", interrupted)
        receipt = server.client.post("/api/v1/index/rebuild", headers=ADMIN)
        assert receipt.status_code == 202
        server.runtime.jobs.pool.shutdown(wait=True)
        job = server.client.get(f'/api/v1/jobs/{receipt.json()["job_id"]}', headers=ADMIN).json()
        assert job["status"] == "failed" and job["result"] is None
        assert job["error"]["code"] == "operation_failed"
        state = server.client.get("/api/v1/index", headers=QUERY).json()
        assert state["status"] == ("build_failed" if fault == "embeddings" else "saved_failed")
        assert not state["ready"] and state["needs_reindex"]
        assert state["index_revision"] == revision and state["indexed_file_count"] == 1
        assert core.vectordb is previous and core.pending_changes == ["second.txt"]
        assert "PRIVATE_STORAGE_PATH" not in str(job) + str(state) + caplog.text + core.get_localized_status()
        assert server.client.get("/health/ready").status_code == 503
        assert_error(server.client.post("/api/v1/query", json={"question": "report"}, headers=QUERY),
                     503, "index_not_ready")

    core.vectordb = None
    if fault in ("embeddings", "save", "incomplete"):
        assert {p.name: p.read_bytes() for p in index.iterdir()} == before
        assert core.load_persisted_index()
        assert core.get_index_snapshot()["index_revision"] == revision
    else:
        assert not core.INDEX_METADATA_FILE.exists()
        assert not core.load_persisted_index()
    recovered = server.runtime.rebuild()
    assert recovered["index_revision"] != revision and recovered["indexed_file_count"] == 2
    assert not core.pending_changes and server.runtime.ready()
    core.vectordb = None
    assert core.load_persisted_index()
    assert core.get_index_snapshot()["index_revision"] == recovered["index_revision"]


def test_failed_save_cannot_relabel_a_new_index_with_an_old_revision(server, tmp_path, monkeypatch):
    index = tmp_path / "failed-index"
    monkeypatch.setattr(core, "INDEX_PATH", index)
    monkeypatch.setattr(core, "INDEX_METADATA_FILE", index / "index.meta.json")
    core.write_embedding_index_metadata("idx_previous")
    (index / "index.faiss").write_bytes(b"old fixture vectors")
    (index / "index.pkl").write_bytes(b"untouched fixture metadata")

    def interrupted(path):
        assert path == str(index)
        (index / "index.faiss").write_bytes(b"replacement fixture vectors")
        raise OSError("fixture disk full")

    monkeypatch.setattr(core, "load_documents", lambda: [server.store.docstore._dict["0"]])
    monkeypatch.setattr(core, "is_low_signal_pdf_chunk", lambda doc: False)
    monkeypatch.setattr(core, "get_embeddings", lambda: object())
    monkeypatch.setattr(core.FAISS, "from_documents", lambda *args: SimpleNamespace(save_local=interrupted))
    with pytest.raises(ServiceError) as error:
        server.runtime.rebuild()
    assert error.value.code == "operation_failed"
    assert (index / "index.faiss").read_bytes() == b"replacement fixture vectors"
    assert (index / "index.pkl").read_bytes() == b"untouched fixture metadata"
    assert not core.persisted_index_matches_embedding_config()
    monkeypatch.setattr(core, "get_embeddings", lambda: pytest.fail("mixed index reached the backend"))
    assert core.load_persisted_index() is False


def test_secret_dependency_errors_are_not_reflected_or_logged(server, monkeypatch, caplog):
    raw = "PRIVATE_QUESTION C:/private/index KEY_secret"

    def bad_post(*args, **kwargs):
        raise RuntimeError(raw)

    # Use the real Ollama transport error handler, with only HTTP substituted.
    monkeypatch.setattr(core, "ollama_chat", REAL_OLLAMA_CHAT)
    monkeypatch.setattr(core.requests, "post", bad_post)
    response = server.client.post("/api/v1/query", json={"question": raw}, headers=QUERY)
    assert_error(response, 503, "dependency_unavailable")
    assert raw not in response.text and raw not in caplog.text

    # Unexpected extension failures also cannot reflect arbitrary exception text.
    def bad_query(*args, **kwargs):
        main.logging.error("Fixture inference failed (%s)", "RuntimeError")
        raise RuntimeError(raw)
    monkeypatch.setattr(main, "rag_query", bad_query)
    response = server.client.post("/api/v1/query", json={"question": raw}, headers=QUERY)
    assert_error(response, 500, "internal_error")
    assert raw not in response.text and raw not in caplog.text


@pytest.mark.parametrize("kind", ["profile", "state"])
def test_unreadable_state_logs_no_operator_path_or_contents(kind, tmp_path, monkeypatch, caplog):
    private = tmp_path / f"PRIVATE_OPERATOR_{kind}.json"
    private.write_text('{"PRIVATE_BROKEN_JSON":', encoding="utf-8")
    if kind == "profile":
        monkeypatch.setattr(main, "SERVER_PROFILE_FILE", private)
        assert main.load_server_profile() == {"custom_roles": []}
        assert "Failed to read server profile" in caplog.text
    else:
        monkeypatch.setattr(core, "APP_STATE_FILE", private)
        assert core.load_runtime_state() == {}
        assert "Failed to read runtime state" in caplog.text
    assert str(tmp_path) not in caplog.text
    assert "PRIVATE_" not in caplog.text


@pytest.fixture
def import_env(tmp_path):
    root = tmp_path / "pinned"
    root.mkdir()
    index = tmp_path / "isolated-index"
    index.mkdir()
    (index / "app_state.json").write_text(json.dumps({"docs_path_display": str(tmp_path / "outside"),
        "embedding_model": "legacy-model"}), encoding="utf-8")
    keyfile = tmp_path / "keys.json"
    keyfile.write_text(json.dumps({"keys": [{"id": "test", "role": "admin", "sha256":
        hashlib.sha256(ADMIN_KEY.encode()).hexdigest()}]}), encoding="utf-8")
    keyfile.chmod(0o600)
    return {
        **os.environ, "LOCALRAG_MODE": "server", "LOCALRAG_AUTH_ENABLED": "1",
        "LOCALRAG_API_KEYS_FILE": str(keyfile), "LOCALRAG_DOCS_ROOT": str(root),
        "DOCS_PATH": str(tmp_path / "outside"), "INDEX_PATH": str(index),
        "EMBED_MODEL": "intfloat/multilingual-e5-large", "OLLAMA_BASE_URL": "http://127.0.0.1:9",
    }


@pytest.mark.parametrize("mode", ["server", "api-only", "web"])
@pytest.mark.parametrize(("prepared", "valid"), [(["web-only"], True), (1, False), (["web-only", 1], False)])
def test_embedding_cache_persistence_is_local_to_web(import_env, monkeypatch, caplog, mode, prepared, valid):
    import importlib.util

    for key in ("INDEX_PATH", "LOCALRAG_DOCS_ROOT", "EMBED_MODEL"):
        monkeypatch.setenv(key, import_env[key])
    monkeypatch.setenv("HOST_FS_ROOT", "")  # Use the test directory directly, including on Windows.
    monkeypatch.setenv("LOCALRAG_MODE", mode)
    index = Path(import_env["INDEX_PATH"])
    web_docs = index.parent / "PRIVATE_WEB_PATH"
    state = index / "app_state.json"
    saved = json.dumps({"docs_path_display": str(web_docs), "embedding_model": "web-model",
                        "prepared_embedding_models": prepared}).encode()
    state.write_bytes(saved)
    spec = importlib.util.spec_from_file_location("isolated_core", core.__file__)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    build = Mock(return_value=object())
    monkeypatch.setattr(module, "_build_embeddings_client", build)
    assert module.get_embeddings() is module.get_embeddings() is build.return_value
    if mode == "web":
        build.assert_called_once_with("web-model")
        assert module.get_docs_path() == web_docs
        expected = ["web-model", "web-only"] if valid else ["web-model"]
        assert json.loads(state.read_bytes())["prepared_embedding_models"] == expected
    else:
        build.assert_called_once_with(import_env["EMBED_MODEL"])
        assert module.get_docs_path() == Path(import_env["LOCALRAG_DOCS_ROOT"])
        assert not web_docs.exists() and state.read_bytes() == saved
        assert "web-only" not in module._prepared_embedding_models
    assert ("Invalid prepared model list in runtime state" in caplog.text) is not valid
    assert "PRIVATE_WEB_PATH" not in caplog.text and str(index) not in caplog.text


def test_broken_state_does_not_disable_file_logging(tmp_path, import_env):
    # A clean interpreter is necessary: pytest already installed root handlers.
    # Keep both possible file destinations out of the checkout.
    source = Path(main.__file__).parent
    for name in ("main.py", "VERSION", "app/app.py", "app/locales/en.json"):
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source / name, tmp_path / name)
    (tmp_path / "web/static").mkdir(parents=True)
    (Path(import_env["INDEX_PATH"]) / "app_state.json").write_text('{"PRIVATE_BROKEN":', encoding="utf-8")
    code = """
import sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
sys.path.insert(0, str(Path.cwd()))
sys.path.insert(0, str(Path.cwd() / "app"))
import main
from fastapi.testclient import TestClient
assert Path(main.__file__).parent == Path.cwd()
assert Path(sys.modules["app"].__file__).parent == Path.cwd() / "app"
assert "gradio" not in sys.modules and "chromadb" not in sys.modules
client = TestClient(main.app)
live = client.get("/health/live", headers={"X-Request-ID": "file-log-first-start-live"})
assert live.status_code == 200 and live.headers["X-Request-ID"] == "file-log-first-start-live"
invalid = client.post("/api/v1/query", json={"question": "PRIVATE_INVALID_QUESTION", "top_k": 0},
                      headers={"Authorization": "Bearer " + sys.stdin.read(),
                               "X-Request-ID": "file-log-first-start-invalid"})
assert invalid.status_code == 422 and invalid.headers["X-Request-ID"] == "file-log-first-start-invalid"
assert invalid.json()["error"]["code"] == "validation_error" and "PRIVATE_" not in invalid.text
client.close()
"""
    result = subprocess.run([sys.executable, "-c", code, str(source)], cwd=tmp_path, input=ADMIN_KEY,
                            env=import_env, capture_output=True, text=True, timeout=40)
    assert result.returncode == 0, result.stderr
    logs = (tmp_path / "localrag.log", tmp_path / "app/localrag.log")
    text = "".join(path.read_text(encoding="utf-8") for path in logs if path.is_file())
    for request_id in ("file-log-first-start-live", "file-log-first-start-invalid"):
        assert text.count(request_id) == 1
    assert "Failed to read runtime state" in text
    for value in ("PRIVATE_", ADMIN_KEY, import_env["INDEX_PATH"]):
        assert value not in text + result.stderr + result.stdout


def test_server_secret_validation_precedes_ml_import_and_corpus_is_pinned(tmp_path, import_env):
    env = import_env
    code = 'import main,sys; c=sys.modules["app"]; assert c.get_docs_path()==__import__("pathlib").Path(__import__("os").environ["LOCALRAG_DOCS_ROOT"]); assert c.get_embedding_model_name()=="intfloat/multilingual-e5-large"; assert not main.server_settings.ui_enabled; print("PINNED_CONFIG_OK")'
    result = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True, timeout=40)
    assert result.returncode == 0, result.stderr
    assert "PINNED_CONFIG_OK" in result.stdout
    env["LOCALRAG_API_KEYS_FILE"] = str(tmp_path / "missing-secret")
    code = 'import sys\ntry:\n import main\nexcept ValueError:\n assert "torch" not in sys.modules; print("FAIL_CLOSED_BEFORE_ML")\nelse:\n raise AssertionError("missing secret accepted")'
    result = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True, timeout=20)
    assert result.returncode == 0 and "FAIL_CLOSED_BEFORE_ML" in result.stdout, result.stderr


@pytest.mark.parametrize("mode, page_status", [("server", 200), ("api-only", 404)])
def test_server_settings_control_routes_and_limits_before_retrieval(server, monkeypatch, mode, page_status):
    for name, value in {
        "LOCALRAG_MODE": mode, "LOCALRAG_UI_ENABLED": "1", "LOCALRAG_AUTH_ENABLED": "1",
        "LOCALRAG_ADMIN_ENABLED": "1", "LOCALRAG_DOCS_ENABLED": "1", "LOCALRAG_METRICS_ENABLED": "1",
        "LOCALRAG_MAX_BODY_BYTES": "4096", "LOCALRAG_MAX_QUESTION_CHARS": "250", "LOCALRAG_MAX_TOP_K": "3",
    }.items():
        monkeypatch.setenv(name, value)
    settings = ServerSettings.from_env()
    server.runtime.settings = settings
    server.app.user_middleware[0].kwargs["settings"] = settings
    assert server.client.get("/", headers=ADMIN).status_code == page_status
    for path in ("/openapi.json", "/metrics"):
        assert server.client.get(path).status_code == 401
        assert server.client.get(path, headers=QUERY).status_code == 403
        assert server.client.get(path, headers=ADMIN).status_code == 200
    for payload, expected in (({"question": "x" * 4096}, 413), ({"question": "x" * 251}, 422),
                              ({"question": "fixture", "top_k": 4}, 422)):
        assert server.client.post("/api/v1/query", headers=QUERY, json=payload).status_code == expected
    assert server.store.retrieval_calls == 0 and not server.prompts


def test_enabled_swagger_and_metrics_require_admin_and_admin_can_be_disabled(server):
    boundary_settings = replace(server.runtime.settings, docs_enabled=True, metrics_enabled=True)
    server.app.user_middleware[0].kwargs["settings"] = boundary_settings
    # Middleware has not been built yet for this fixture.
    assert_error(server.client.get("/openapi.json", headers=QUERY), 403, "forbidden")
    assert server.client.get("/openapi.json", headers=ADMIN).status_code == 200
    assert_error(server.client.get("/metrics", headers=QUERY), 403, "forbidden")
    assert server.client.get("/metrics", headers=ADMIN).status_code == 200
    # A second isolated app proves disabled admin is enforced at dispatch.
    app = FastAPI()
    install_api(app, server.runtime)
    app.add_middleware(ServerBoundary, settings=replace(boundary_settings, admin_enabled=False),
                       keys=server.keys, normalize_request_id=main.normalize_correlation_id)
    client = TestClient(app)
    assert_error(client.get("/api/v1/admin/config", headers=ADMIN), 403, "forbidden")
    assert client.get("/api/v1/index", headers=ADMIN).status_code == 200


def test_stopped_lifespan_is_not_ready(server):
    async def scenario():
        await server.runtime.start(skip=True)
        try:
            await asyncio.to_thread(server.runtime.refresh_inventory)
            assert server.runtime.ready()
        finally:
            await server.runtime.close()
        assert not server.runtime.ready()

    asyncio.run(scenario())


def test_restart_requires_inventory_from_the_new_lifespan(server, monkeypatch):
    started, release = threading.Event(), threading.Event()

    def offline():
        started.set()
        if not release.wait(5):
            raise RuntimeError("Test catalogue wait expired")
        raise RuntimeError("PRIVATE_PROVIDER_DETAIL")

    async def scenario():
        runtime = server.runtime
        # A previous successful sample is still younger than the cache TTL.
        await runtime.start(skip=True)
        try:
            await asyncio.to_thread(runtime.refresh_inventory)
            assert runtime.ready()
        finally:
            await runtime.close()

        inventory = Mock(side_effect=offline)
        monkeypatch.setattr(main, "get_ollama_models", inventory)
        monkeypatch.setattr(main, "ensure_index_ready_on_startup", lambda: None)
        await runtime.start()
        try:
            await asyncio.wait_for(runtime.background[0], timeout=2)
            assert await asyncio.to_thread(started.wait, 2)
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app), base_url="http://test") as client:
                live = await client.get("/health/live")
                assert (live.status_code, live.json()) == (200, {"status": "live"})
                ready = await client.get("/health/ready")
                assert (ready.status_code, ready.json()) == (503, {"status": "not_ready"})
                inventory.assert_called_once_with()
                # The foreground sample belongs to the new lifespan. It can
                # restore readiness while the earlier monitor is still waiting.
                monkeypatch.setattr(main, "get_ollama_models", lambda: [MODEL])
                response = await client.get("/api/v1/models", headers=QUERY)
                assert response.status_code == 200
                ready = await client.get("/health/ready")
                assert (ready.status_code, ready.json()) == (200, {"status": "ready"})
        finally:
            release.set()
            await runtime.close()

    asyncio.run(scenario())


def test_lifespan_restart_can_serve_after_graceful_shutdown(server):
    async def scenario():
        await server.runtime.start(skip=True)
        await server.runtime.close()
        await server.runtime.start(skip=True)
        try:
            from localrag.domain.models import QueryRequest
            result = await server.runtime.query(QueryRequest(question="report"), "req_restart")
            assert result.answer == "The report is due Friday."
        finally:
            await server.runtime.close()
    asyncio.run(scenario())


def assert_http_failure(caplog, request_id, status):
    events = [json.loads(rec.getMessage()) for rec in caplog.records if rec.name == main.STRUCTURED_LOGGER.name]
    event, = [e for e in events if e["event_domain"] == "http" and e["correlation_id"] == request_id]
    assert event["event_name"] == "http_request_completed" and event["event_outcome"] == "failure"
    assert event["http_status_code"] == status and event["http_status_class"] == "5xx"
    assert event["severity"] == "error"
    assert any(line.startswith("localrag_http_requests_total{") and 'status_class="5xx"' in line
               and 'route="/api/v1/query"' in line and line.endswith(" 1")
               for line in main.metrics().body.decode().splitlines())


def test_api_requires_structured_result_and_does_not_invent_provenance(observed_server, monkeypatch, caplog):
    monkeypatch.setattr(main, "rag_query", lambda *args, **kwargs: ("legacy answer", "unstructured source"))
    response = observed_server.client.post("/api/v1/query", json={"question": "report"}, headers=QUERY)
    error = assert_error(response, 500, "internal_error")
    assert_http_failure(caplog, error["request_id"], 500)
    assert "legacy answer" not in response.text and "unstructured source" not in response.text


def test_custom_role_policy_is_shared_with_web_and_prompt_is_not_exposed(server):
    role = {"id": "custom-editor", "name": "Editor", "prompt": "PRIVATE_ROLE_PROMPT",
            "answerLanguage": "ru", "defaultModel": "registry/team/model:small", "defaultStyle": "detailed"}
    web = TestClient(main.app)
    saved = web.post("/api/profile/custom-roles", json={"custom_roles": [role]})
    assert saved.status_code == 200
    exported = web.get("/api/profile/custom-roles/export").json()
    assert exported["custom_roles"] == exported["profile"]["custom_roles"] == saved.json()["custom_roles"]
    assert exported["custom_roles"][0]["default_model"] == role["defaultModel"]
    response = server.client.post("/api/v1/query", json={"question": "report", "role": "custom-editor"}, headers=QUERY)
    assert response.status_code == 200
    body = response.json()
    assert (body["role"], body["role_style"], body["answer_language"]) == ("custom-editor", "detailed", "ru")
    assert body["answer"] == "Отчёт нужно сдать к пятнице."
    policy = server.runtime.service.policy(role="custom-editor", ui_language="en")
    assert server.prompts[0]["role_prompt"] == policy.prompt
    assert "PRIVATE_ROLE_PROMPT" in policy.prompt
    # The Web default must never override the server allowlist.
    assert server.prompts[0]["model"] == body["model"] == MODEL
    config = server.client.patch("/api/v1/admin/config", headers=ADMIN,
                                 json={"allowed_models": [MODEL, role["defaultModel"]]})
    assert config.status_code == 200
    permitted = server.client.post("/api/v1/query", headers=QUERY,
                                   json={"question": "report", "role": "custom-editor"})
    assert permitted.status_code == 200
    assert server.prompts[1]["model"] == permitted.json()["model"] == role["defaultModel"]
    assert "PRIVATE_ROLE_PROMPT" not in permitted.text
    roles = server.client.get("/api/v1/roles", headers=QUERY)
    assert {"id": "custom-editor", "name": "Editor", "custom": True} in roles.json()["roles"]
    assert "PRIVATE_ROLE_PROMPT" not in roles.text and "PRIVATE_ROLE_PROMPT" not in response.text


@pytest.fixture
def server_ui(server, monkeypatch):
    settings = replace(server.runtime.settings, ui_enabled=True)
    monkeypatch.setattr(main, "server_runtime", server.runtime)
    monkeypatch.setattr(main, "server_settings", settings)
    monkeypatch.setattr(core, "SERVER_MODE", True)
    monkeypatch.setattr(main, "_history_store", {})
    monkeypatch.setattr(main, "get_embedding_runtime_info", lambda: {
        "device": "cpu", "cuda_device_name": "", "model_loaded": False, "model_device": "",
    })
    app = FastAPI()
    app.add_api_route("/", main.index, methods=["GET"])
    app.add_api_route("/api/lang_switch", main.api_lang_switch, methods=["POST"])
    app.add_api_route("/api/ask", main.api_ask, methods=["POST"])
    app.add_api_route("/api/profile/custom-roles", main.api_profile_custom_roles, methods=["GET"])
    app.add_api_route("/api/profile/custom-roles/export", main.api_profile_custom_roles_export, methods=["GET"])
    app.add_api_route("/api/profile/custom-roles", main.api_profile_custom_roles_save, methods=["POST"])
    app.mount("/static", main.StaticFiles(directory=str(main.STATIC_DIR)), name="static")
    app.add_middleware(ServerBoundary, settings=settings, keys=server.keys,
                       normalize_request_id=main.normalize_correlation_id)
    return TestClient(app)


@pytest.mark.parametrize("headers", [QUERY, ADMIN], ids=["query", "admin"])
@pytest.mark.parametrize("method, suffix", [("GET", ""), ("GET", "/export"), ("POST", "")])
def test_server_profile_routes_stay_web_only(server, server_ui, headers, method, suffix):
    main.set_server_custom_roles([{"id": "custom-owner", "name": "Owner", "prompt": "PRIVATE_ROLE_PROMPT"}])
    before = main.SERVER_PROFILE_FILE.read_bytes()
    for client in (server.client, server_ui):
        response = client.request(method, "/api/profile/custom-roles" + suffix, headers=headers,
                                  json={"custom_roles": []} if method == "POST" else None)
        if headers == QUERY:
            assert_error(response, 403, "forbidden")
        else:
            assert_error(response, 404, "not_found")
        assert "PRIVATE_ROLE_PROMPT" not in response.text
        assert main.SERVER_PROFILE_FILE.read_bytes() == before
    assert not server.touched


class ServerPage(HTMLParser):
    """Inspect actual form attributes and successful controls, including defaults."""

    def __init__(self, content):
        super().__init__()
        self.ids = {}
        self.urls = set()
        self.options = {}
        self.form = {}
        self.select = None
        self.in_form = False
        self.feed(content)

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if "id" in attrs:
            self.ids[attrs["id"]] = attrs
        for key in ("hx-get", "hx-post", "hx-delete", "action", "src", "href"):
            if attrs.get(key):
                self.urls.add(urlsplit(attrs[key]).path)
        if tag == "form":
            self.in_form = attrs.get("id") == "ask-form"
        if not self.in_form:
            return
        name = attrs.get("name")
        if tag == "select":
            self.select = name
            self.options[name] = []
        if tag == "option" and self.select is not None:
            self.options[self.select].append(attrs["value"])
            if self.select not in self.form or "selected" in attrs:
                self.form[self.select] = attrs["value"]
        if tag in {"input", "textarea"} and name and "disabled" not in attrs:
            if attrs.get("type") != "checkbox" or "checked" in attrs:
                self.form[name] = attrs.get("value", "")

    def handle_endtag(self, tag):
        if tag == "select":
            self.select = None
        if tag == "form":
            self.in_form = False


@pytest.mark.parametrize("lang", ["en", "ru", "nl", "zh", "he"])
def test_server_page_uses_only_enabled_routes_and_real_controls(server, server_ui, lang, monkeypatch):
    settings = replace(main.server_settings, max_top_k=3, max_question_chars=180)
    monkeypatch.setattr(main, "server_settings", settings)
    monkeypatch.setattr(server.runtime, "settings", settings)
    monkeypatch.setattr(main, "get_ollama_models", lambda: pytest.fail("Rendering must not poll the provider"))
    assert server_ui.get("/").status_code == 401
    assert server_ui.get("/", headers=QUERY).status_code == 403
    page = server_ui.get("/", headers=ADMIN)
    switched = server_ui.post("/api/lang_switch", data={"lang": lang}, headers=ADMIN)
    for response in (page, switched):
        assert response.status_code == 200
        parsed = ServerPage(response.text)
        assert all(path in {"/api/ask", "/api/lang_switch"} or path.startswith("/static/")
                   for path in parsed.urls), sorted(parsed.urls)
        assert "/api/lang_switch" in parsed.urls
        assert parsed.ids["ask-form"]["method"].lower() == "post"
        assert parsed.ids["ask-form"]["action"] == parsed.ids["ask-form"]["hx-post"] == "/api/ask"
        assert parsed.ids["question"]["maxlength"] == "180"
        assert parsed.ids["topk"]["max"] == "3"
        assert parsed.form == {"question": "", "role": "analyst", "model": "", "role_style": "",
                               "answer_language": "", "topk": "3"}
        assert parsed.options["model"] == ["", MODEL]
        assert set(parsed.options["role"]) == set(main.ROLE_PRESETS)
        assert parsed.options["role_style"] == ["", *main.ROLE_STYLE_PRESETS]
        assert parsed.options["answer_language"] == ["", *main.LANGS]
        assert main.HISTORY_COOKIE_NAME not in response.cookies
        assert "no-store" in response.headers["cache-control"]
    assert parsed.ids["app"]["lang"] == lang
    assert parsed.ids["app"]["dir"] == ("rtl" if lang == "he" else "ltr")
    assert main.translate("question_label", lang) in switched.text
    assert "js/main.js" not in page.text
    for path in ServerPage(page.text).urls:
        if path.startswith("/static/"):
            assert server_ui.get(path, headers=QUERY).status_code == 403
            assert server_ui.get(path, headers=ADMIN).status_code == 200
    for path in ("/api/models", "/api/status", "/api/history", "/api/runtime-config"):
        assert server_ui.get(path, headers=ADMIN).status_code == 404
    assert not server.prompts and server.store.retrieval_calls == 0


def test_server_page_keeps_private_profile_out_of_both_views_and_inherits_role(server, server_ui, monkeypatch):
    role = {"id": "custom-reviewer", "name": "Reviewer <A>", "prompt": "PRIVATE_ROLE_INSTRUCTION",
            "description": "PRIVATE_ROLE_DETAIL", "default_model": "registry/team/model:small",
            "default_style": "concise", "answer_language": "en"}
    main.SERVER_PROFILE_FILE.write_text(json.dumps({"custom_roles": [role]}), encoding="utf-8")
    monkeypatch.setattr(main, "get_docs_path_display", lambda: "PRIVATE_FIXTURE_ROOT")
    monkeypatch.setattr(main, "get_default_docs_path_display", lambda: "PRIVATE_FIXTURE_DEFAULT")
    data = {"allowed_models": [MODEL, role["default_model"]]}
    assert server.client.patch("/api/v1/admin/config", headers=ADMIN, json=data).status_code == 200
    for response in (server_ui.get("/", headers=ADMIN),
                     server_ui.post("/api/lang_switch", json={"lang": "ru"}, headers=ADMIN)):
        assert response.status_code == 200
        assert not any(token in response.text for token in (
            "PRIVATE_", "role-prompt-defaults", "server-profile-data", str(server.root), "settings-modal",
            "custom_role_prompt", "history-card", ADMIN_KEY, QUERY_KEY))
        assert "Reviewer &lt;A&gt;" in response.text
        parsed = ServerPage(response.text)
        assert parsed.options["model"] == ["", *data["allowed_models"]]
        assert role["id"] in parsed.options["role"]
    payload = dict(parsed.form, role=role["id"], question="report")
    answer = server_ui.post("/api/ask", headers=QUERY, data=payload)
    assert answer.status_code == 200 and "The report is due Friday." in answer.text
    assert "contracts/agreement.pdf" in answer.text and "PRIVATE_" not in answer.text
    assert len(server.prompts) == server.store.retrieval_calls == 1
    assert server.prompts[0]["model"] == role["default_model"]
    assert server.prompts[0]["role_prompt"] == main.build_role_prompt("en", role["id"], "concise", role["prompt"])


@pytest.mark.parametrize("extra", [{}, {"topk": "0"}, {"model": "unlisted"}, {"role": "unknown"}])
def test_server_page_no_local_session_or_history(server, server_ui, extra):
    server_ui.cookies.set(main.HISTORY_COOKIE_NAME, "legacy-session")
    response = server_ui.post("/api/ask", headers=QUERY, data={"question": "report", **extra})
    assert response.status_code == 200
    assert ('class="error"' in response.text) == bool(extra)
    assert main.HISTORY_COOKIE_NAME not in response.cookies
    assert not main._history_store and "<script" not in response.text
    assert "no-store" in response.headers["cache-control"]
    assert server.store.retrieval_calls == (0 if extra else 1)


def test_server_page_invalid_fields_do_not_enter_metrics_or_logs(server, server_ui, monkeypatch, caplog):
    monkeypatch.setattr(main, "METRICS", main.MetricsRegistry())
    caplog.set_level("INFO", logger=main.STRUCTURED_LOGGER.name)
    for extra in ({"model": "PRIVATE_MODEL"}, {"topk": "PRIVATE_LIMIT"}, {"role": "custom-private-role"}):
        form = server_ui.post("/api/ask", headers=QUERY, data={"question": "PRIVATE_QUESTION", **extra})
        assert 'class="error"' in form.text
        assert "PRIVATE_" not in form.text
    metrics = main.METRICS.render_prometheus()
    assert "localrag_rag_queries_total" in metrics and "rag_query_completed" in caplog.text
    assert "PRIVATE_" not in metrics + caplog.text
    assert "custom-private-role" not in metrics + caplog.text
    assert server.store.retrieval_calls == 0


def test_optional_server_web_ask_uses_relative_sources_and_query_key_has_no_debug(server, server_ui):
    client = server_ui
    response = client.post("/api/ask", data={"question": "report", "model": MODEL, "topk": "8",
        "debug_mode": "1"}, headers=QUERY)
    assert response.status_code == 200
    assert "The report is due Friday." in response.text and "contracts/agreement.pdf" in response.text
    assert str(server.root) not in response.text
    assert "Debug metadata" not in response.text
    assert f'<bdi dir="ltr">{MODEL}</bdi>' in response.text
    assert "Server time " in response.text
    assert server.store.retrieval_calls == 1
    response = client.post("/api/ask", data={"question": "report", "model": MODEL, "topk": "8",
        "debug_mode": "1"}, headers=ADMIN)
    assert "Debug metadata" in response.text and str(server.root) not in response.text
    assert server.store.retrieval_calls == 2


def test_server_form_and_v1_apply_the_same_role_and_retrieve_once_each(server, server_ui):
    payload = {"question": "report", "role": "engineer", "role_style": "concise", "answer_language": "en"}
    api = server.client.post("/api/v1/query", json=payload, headers=QUERY)
    assert api.status_code == 200 and server.store.retrieval_calls == 1
    data = api.json()
    # Older clients may send a hidden copy of a local prompt. The server owns role definitions.
    form = server_ui.post("/api/ask", data={**payload, "custom_role_prompt": "Local preferences."},
                          headers=QUERY)
    assert form.status_code == 200
    assert data["answer"] in form.text and data["sources"][0]["file"] in form.text
    assert data["sources"][0]["excerpt"] in form.text
    assert server.store.retrieval_calls == len(server.prompts) == 2
    assert server.prompts[1] == server.prompts[0]


@pytest.mark.parametrize(("filename", "body", "question", "language", "reply"), [
    ("Мосты (И.С. Серов).txt", "Редактор — И. С. Серов. Сведений об авторе нет.",
     "Кто автор справочника «Мосты»?", "ru", "Автор не указан. И. С. Серов — редактор."),
    ("Парус.txt", "Авторы: П. В. Дроздов и К. Е. Белова. Редактор И. С. Серов.",
     "Кто авторы «Паруса»?", "ru", "П. В. Дроздов и К. Е. Белова — соавторы.\n\nРедактор — И. С. Серов."),
    ("Рейки.txt", "Автор: Р. А. Котов.", "Кто автор книги «Рейки»?", "en", "R. A. Kotov wrote the book."),
    ("Практикум 6 класс.txt", "Испытания прошли в 6 классе. Помещение закрыто на ремонт.",
     "Почему закрыли кабинет 6 класса?", "ru", "Помещение закрыли на ремонт."),
    ("Моторы для вузов.txt", "Пособие для вузов. Курс рассчитан на механиков по ремонту дизелей.",
     "Для кого составлено пособие по моторам?", "ru", "Для механиков по ремонту дизелей."),
    ("Море.txt", "Глава II. Маяки и навигация\nСравниваются линзы Френеля и зеркала.",
     "О чем глава II в пособии «Море»?", "ru", "Во второй главе сравниваются линзы Френеля и зеркала."),
], ids=["editor", "coauthors", "language", "classroom", "audience", "chapter"])
def test_answer_preserved_in_query_and_both_forms(
        server, server_ui, dependency, monkeypatch, filename, body, question, language, reply):
    path = server.root / filename
    path.write_text(body, encoding="utf-8")
    document = Document(page_content=body, metadata={"source": str(path), "line_start": 1,
                                                     "line_end": len(body.splitlines())})
    store = FixtureStore([document, core.build_source_header_document(path)])
    monkeypatch.setattr(core, "vectordb", store)
    dependency.replies["/api/generate"] = {"done": True, "model": MODEL, "response": reply}
    payload = {"question": question, "model": MODEL, "answer_language": language}

    visible, hidden = [
        server.client.post("/api/v1/query", headers=QUERY, json={**payload, "include_sources": flag})
        for flag in (True, False)
    ]
    form = server_ui.post("/api/ask", headers=QUERY, data=payload)
    assert not main._history_store
    monkeypatch.setattr(main, "server_settings", replace(main.server_settings, mode="web"))
    monkeypatch.setattr(core, "SERVER_MODE", False)
    web = TestClient(main.app).post("/api/ask", data=payload)
    assert visible.status_code == hidden.status_code == form.status_code == web.status_code == 200
    prompts = [data["prompt"] for _, route, data in dependency.calls if route == "/api/generate"]
    assert store.retrieval_calls == len(prompts) == 4
    assert len(set(prompts)) == 1 and body in prompts[0] and "filename metadata" in prompts[0]
    assert {s["synthetic"] for s in visible.json()["sources"]} == {True, False}
    assert hidden.json()["sources"] == []
    assert visible.json()["index_revision"] == hidden.json()["index_revision"] == store._localrag_revision
    assert visible.json()["answer_language"] == hidden.json()["answer_language"] == language
    assert visible.json()["answer"] == hidden.json()["answer"] == reply
    excerpts = {source["excerpt"] for source in visible.json()["sources"]}
    assert body in excerpts
    for response in (form, web):
        assert f'<textarea id="answer" rows="6" readonly>{html.escape(reply)}</textarea>' in response.text
        assert all(html.escape(text) in response.text.split('id="context-content"', 1)[1] for text in excerpts)
    assert main.list_history_entries(web.cookies[main.HISTORY_COOKIE_NAME])[-1]["answer"] == reply


@pytest.mark.parametrize(("language", "corrected"), [
    ("ru", "Отчёт нужно сдать к пятнице."),
    ("zh", "报告最迟须在星期五提交。"),
    ("he", "יש להגיש את הדוח עד יום שישי."),
], ids=["ru", "zh", "he"])
def test_latin_draft_repaired_once_in_query_cli_and_both_forms(
        server, server_ui, dependency, api_opener, monkeypatch, language, corrected):
    from scripts.web_response import parse_web_response

    question = "When is the report due?"
    draft = "The report is due Friday."
    payload = {"question": question, "model": MODEL, "answer_language": language}
    dependency.replies["/api/generate"] = iter([
        {"done": True, "model": MODEL, "response": draft},
        {"done": True, "model": MODEL, "response": corrected},
    ] * 4).__next__
    api = server.client.post("/api/v1/query", headers=QUERY, json=payload)
    assert api.status_code == 200 and api.json()["answer"] == corrected
    args = cli.parser().parse_args(["ask", question, "--language", language, "--no-sources"])
    hidden = cli.execute(args, dict(server="http://testserver", api_key=QUERY_KEY, timeout=1,
                                    request_id="hidden"), api_opener)
    assert hidden["answer"] == corrected and hidden["sources"] == []
    assert hidden["answer_language"] == api.json()["answer_language"] == language
    assert hidden["index_revision"] == api.json()["index_revision"] == "idx_fixture_v1"
    source, = api.json()["sources"]
    assert source["excerpt"] == server.store.docstore._dict["0"].page_content
    form = server_ui.post("/api/ask", headers=QUERY, data=payload)
    assert not main._history_store
    monkeypatch.setattr(main, "server_settings", replace(main.server_settings, mode="web"))
    monkeypatch.setattr(core, "SERVER_MODE", False)
    web = TestClient(main.app).post("/api/ask", data=payload)
    for response in (form, web):
        assert response.status_code == 200 and draft not in response.text
        answer, blocks = parse_web_response(response.text)
        assert answer == corrected and len(blocks) == 1 and source["excerpt"] in blocks[0]
    assert main.list_history_entries(web.cookies[main.HISTORY_COOKIE_NAME])[-1]["answer"] == corrected

    prompts = [data["prompt"] for _, route, data in dependency.calls if route == "/api/generate"]
    assert server.store.retrieval_calls == 4 and len(prompts) == 8
    for initial, repair in zip(prompts[::2], prompts[1::2]):
        assert draft not in initial and f"Draft answer:\n{draft}" in repair
        for expected in (question, source["excerpt"], core.PROMPT_LANGUAGE_RULES[language]):
            assert expected in initial and expected in repair


@pytest.mark.parametrize("reason", ["stop", "length"])
def test_private_evidence_hashes_the_delivered_answer_after_language_repair(server, dependency, reason):
    draft = "The report is due Friday."
    corrected = "Отчёт нужно сдать к пятнице."
    dependency.replies["/api/generate"] = iter([
        {"done": True, "model": MODEL, "response": draft},
        {"done": True, "model": MODEL, "response": corrected, "done_reason": reason},
    ]).__next__
    service = server.runtime.service
    result = service.run("When is the report due?", MODEL, 1, service.policy(answer_language="ru"),
                         "req_repair", require_structured=True, include_sources=False, capture_evidence=True)
    expected = corrected if reason == "stop" else draft
    assert result.answer == expected and result.sources == []
    assert server.store.retrieval_calls == 1
    assert [route for _, route, _ in dependency.calls] == ["/api/generate"] * 2
    evidence = result._query_evidence
    assert evidence.status == "captured" and evidence.index_revision == result.index_revision
    assert evidence.answer_sha256 == hashlib.sha256(expected.encode()).hexdigest()
    assert "answer_sha256" not in result.model_dump_json()


def test_repaired_answer_preserved_with_legacy_filename_header(server, dependency):
    header = server.store.docstore._dict["0"]
    header.metadata["synthetic_source_header"] = True
    header.page_content = "Автор или редактор: И. С. Серов."
    answer = "The filename does not establish authorship."
    dependency.replies["/api/generate"] = iter([
        {"done": True, "model": MODEL, "response": "Нет сведений об авторе."},
        {"done": True, "model": MODEL, "response": answer},
    ]).__next__
    response = server.client.post("/api/v1/query", headers=QUERY,
                                  json={"question": "Кто автор книги?", "answer_language": "en"})
    assert response.status_code == 200 and server.store.retrieval_calls == 1
    assert response.json()["answer"] == answer
    initial, repair = [data["prompt"] for _, route, data in dependency.calls if route == "/api/generate"]
    assert "Draft answer:\nНет сведений об авторе." in repair
    for prompt in (initial, repair):
        assert "filename metadata" in prompt and header.page_content in prompt
        assert "authors, co-authors, editors and compilers" in prompt


@pytest.mark.parametrize("language", ["en", "ru", "nl", "zh", "he"])
def test_resolved_language_precedes_languages_mentioned_by_role(language):
    role = "Compare English, Hebrew and Dutch terminology with sources на русском языке."
    prompt = main.build_role_prompt(language, "analyst", "balanced", role)
    assert core.infer_answer_language(prompt) == language


def test_concise_fact_prompt_reaches_provider_without_section_template(server, server_ui, dependency, monkeypatch):
    fact = "Приём заявок завершается 8 июня в 14:15 по местному времени."
    server.store.docstore._dict["0"].page_content = fact
    dependency.replies["/api/generate"] = {"done": True, "model": MODEL, "response": fact}
    payload = {"question": "В какой день и во сколько заканчивается приём заявок?",
               "answer_language": "ru", "role_style": "concise"}
    response = server.client.post("/api/v1/query", headers=QUERY, json=payload)
    assert response.status_code == 200 and response.json()["answer"] == fact

    monkeypatch.setattr(main, "server_settings", replace(main.server_settings, mode="web"))
    monkeypatch.setattr(core, "SERVER_MODE", False)
    default = main.get_role_prompt_defaults("ru")["analyst"].replace("\n", "\r\n")
    web = TestClient(main.app).post("/api/ask", data={**payload, "custom_role_prompt": default})
    assert web.status_code == 200 and fact in web.text
    prompt, web_prompt = [data["prompt"] for _, route, data in dependency.calls if route == "/api/generate"]
    assert prompt == web_prompt
    assert fact in prompt and "Роль: Аналитик." in prompt
    assert prompt.count("date, time and time zone as stated in the context") == 1
    assert "без заголовков и повторов" in prompt and "Краткий вывод:" not in prompt
    assert "Then provide a short structured explanation" not in prompt


def test_concise_language_repair_keeps_the_complete_deadline_rule(server, dependency):
    fact = "Приём заявок завершается 8 июня в 14:15 по местному времени."
    server.store.docstore._dict["0"].page_content = fact
    draft = "Applications close on June 8 at 14:15 local time."
    dependency.replies["/api/generate"] = iter([
        {"done": True, "model": MODEL, "response": draft},
        {"done": True, "model": MODEL, "response": fact},
    ]).__next__
    payload = {"question": "Когда заканчивается приём заявок?", "answer_language": "ru",
               "role_style": "concise"}
    response = server.client.post("/api/v1/query", headers=QUERY, json=payload)
    assert response.status_code == 200 and response.json()["answer"] == fact
    assert server.store.retrieval_calls == 1
    initial, repair = [data["prompt"] for _, route, data in dependency.calls if route == "/api/generate"]
    assert draft in repair and draft not in initial
    for prompt in (initial, repair):
        assert fact in prompt and payload["question"] in prompt
        assert prompt.count("date, time and time zone as stated in the context") == 1
        assert "first sentence" in prompt and "без заголовков и повторов" in prompt


@pytest.mark.parametrize("language", ["ru", "en"])
def test_concise_web_defaults_skip_only_builtin_layouts(language):
    for role, default in main.get_role_prompt_defaults(language).items():
        concise = main.build_role_prompt(language, role, "concise")
        assert main.build_role_prompt(language, role, "concise", default) == concise
        assert default.splitlines()[0] in concise and default.splitlines()[-1] not in concise
        assert default in main.build_role_prompt(language, role, "balanced")
        assert default in main.build_role_prompt(language, role, "detailed")
        custom = default + "\nUse the supplied table."
        assert custom in main.build_role_prompt(language, role, "concise", custom)
        assert default in main.build_role_prompt(language, "custom-writer", "concise", default)


def test_language_override_reaches_generator_and_repair_policy(server, dependency):
    role = {"id": "custom-reviewer", "name": "Reviewer", "answer_language": "en",
            "prompt": "Compare English terms in sources на русском языке."}
    main.SERVER_PROFILE_FILE.write_text(json.dumps({"custom_roles": [role]}), encoding="utf-8")
    answer = "Het verslag moet vrijdag klaar zijn."
    dependency.replies["/api/generate"] = {"done": True, "model": MODEL, "response": answer}
    response = server.client.post("/api/v1/query", headers=QUERY, json={
        "question": "Wanneer moet het verslag klaar zijn?", "role": role["id"], "answer_language": "nl",
    })
    assert response.status_code == 200 and response.json()["answer_language"] == "nl"
    assert response.json()["answer"] == answer
    [prompt] = [data["prompt"] for _, route, data in dependency.calls if route == "/api/generate"]
    assert role["prompt"] in prompt and core.build_output_language_guard("nl") in prompt
    assert core.build_output_language_guard("ru") not in prompt


def test_server_form_shows_the_actual_model_and_request_time(server, server_ui, monkeypatch):
    server_ui.cookies.set("lang", "ru")
    original = server.runtime.query

    async def timed_result(*args, **kwargs):
        result = await original(*args, **kwargs)
        return result.model_copy(update={"duration_ms": 12004})

    monkeypatch.setattr(server.runtime, "query", timed_result)
    alternative = "registry/team/model:small"
    server.runtime.allowed_models.append(alternative)
    server.runtime.default_model = alternative
    response = server_ui.post("/api/ask", data={"question": "report", "answer_language": "en"}, headers=QUERY)
    assert "The report is due Friday." in response.text
    assert f'<bdi dir="ltr">{alternative}</bdi>' in response.text
    assert "Время на сервере 12,004 с" in response.text
    assert server.store.retrieval_calls == len(server.prompts) == 1


def test_server_form_respects_interface_language_and_server_role_defaults(server, server_ui):
    server_ui.cookies.set("lang", "ru")
    form = server_ui.post("/api/ask", data={"question": "report", "answer_language": "interface"}, headers=QUERY)
    assert form.status_code == 200
    assert "Отчёт нужно сдать к пятнице." in form.text
    assert server.prompts[0]["role_prompt"] == main.build_role_prompt("ru", "analyst", "balanced")

    role = {"id": "custom-reviewer", "name": "Reviewer", "prompt": "SERVER_ROLE",
            "answer_language": "en", "default_style": "detailed"}
    main.SERVER_PROFILE_FILE.write_text(json.dumps({"custom_roles": [role]}), encoding="utf-8")
    form = server_ui.post("/api/ask", data={"question": "report", "role": role["id"],
                          "custom_role_prompt": "Local preferences."}, headers=QUERY)
    assert form.status_code == 200 and role["prompt"] not in form.text
    assert server.prompts[1]["role_prompt"] == main.build_role_prompt("en", role["id"], "detailed", role["prompt"])


@pytest.mark.parametrize("extra", [
    {"role": "unknown"}, {"role": "custom-unknown"}, {"role_style": "unknown"},
    {"answer_language": "unknown"}, {"model": "bad model"}, {"model": "other:small"},
])
def test_server_form_rejects_invalid_policy_before_retrieval(server, server_ui, extra):
    form = server_ui.post("/api/ask", data={"question": "report", **extra}, headers=QUERY)
    assert 'class="error"' in form.text
    assert "answer-summary" not in form.text
    assert not server.prompts and server.store.retrieval_calls == 0


def test_server_form_obeys_admission_before_polling_and_updates_readiness(server, server_ui, monkeypatch):
    polls = []

    def offline():
        polls.append(True)
        return []

    monkeypatch.setattr(main, "get_ollama_models", offline)
    with server.runtime.gate.administration():
        blocked = server_ui.post("/api/ask", data={"question": "report"}, headers=QUERY)
        assert 'class="error"' in blocked.text
        assert main.translate("server_updating", main.DEFAULT_LANG) in blocked.text
        assert not polls
    assert server.client.get("/health/ready").status_code == 200
    failed = server_ui.post("/api/ask", data={"question": "report"}, headers=QUERY)
    assert 'class="error"' in failed.text
    assert server.client.get("/health/ready").status_code == 503
    assert len(polls) == 1 and not server.prompts
    monkeypatch.setattr(main, "get_ollama_models", lambda: [MODEL])
    assert "The report is due Friday." in server_ui.post("/api/ask", data={"question": "report"}, headers=QUERY).text
    assert server.client.get("/health/ready").status_code == 200


def test_server_form_explains_waits_and_model_failures(server, server_ui, monkeypatch):
    server_ui.cookies.set("lang", "ru")

    def ask():
        return server_ui.post("/api/ask", data={"question": "report"}, headers=QUERY).text

    gate = server.runtime.gate
    gate.max_queue_size = 0
    gate.admit_query()
    try:
        assert "Очередь заполнена" in ask()
    finally:
        gate.release_query()
    monkeypatch.setattr(main, "get_ollama_models", Mock(side_effect=RuntimeError("PRIVATE_PROVIDER_DETAIL")))
    error = ask()
    assert "проверить Ollama" in error and "PRIVATE_PROVIDER_DETAIL" not in error

    async def timeout(*args, **kwargs):
        raise ServiceError("query_timeout", "PRIVATE_TIMEOUT_DETAIL", 504, True)

    monkeypatch.setattr(server.runtime, "query", timeout)
    error = ask()
    assert "Время ожидания ответа истекло" in error and "PRIVATE_TIMEOUT_DETAIL" not in error
    assert not server.prompts


@pytest.mark.parametrize(("default", "limit", "expected"), [(8, 3, 3), (2, 5, 2)])
def test_web_search_control_and_omitted_topk_use_the_active_limit(server, monkeypatch, default, limit, expected):
    monkeypatch.setattr(main, "DEFAULT_TOP_K", default)
    monkeypatch.setattr(main, "server_settings", replace(main.server_settings, mode="web", max_top_k=limit))
    monkeypatch.setattr(main, "server_runtime", server.runtime)
    monkeypatch.setattr(main, "_history_store", {})
    client = TestClient(main.app)
    for response in (client.get("/"), client.post("/api/lang_switch", data={"lang": "ru"})):
        assert response.status_code == 200
        page = ServerPage(response.text)
        assert page.ids["topk-slider"]["max"] == str(limit)
        assert page.ids["topk-slider"]["value"] == page.form["topk"] == str(expected)
    assert "Сколько фрагментов найти" in response.text
    data = {"question": "report", "model": MODEL, "answer_language": "en"}
    invalid = client.post("/api/ask", data=dict(data, topk=limit + 1))
    assert f"от 1 до {limit}." in invalid.text and not server.prompts
    for payload in (dict(page.form, **data), data):
        answer = client.post("/api/ask", data=payload)
        assert "The report is due Friday." in answer.text
    assert len(server.prompts) == server.store.retrieval_calls == 2


def test_web_distinguishes_long_and_empty_questions(server, monkeypatch):
    monkeypatch.setattr(main, "server_settings", replace(main.server_settings, mode="web", max_question_chars=12))
    monkeypatch.setattr(main, "_history_store", {})
    client = TestClient(main.app)
    client.cookies.set("lang", "ru")
    for question, message in (("  ", "Введите вопрос"), ("Слишком длинный вопрос", "Допустимое число символов — 12.")):
        response = client.post("/api/ask", data={"question": question})
        assert message in response.text
        assert ("Введите вопрос" in response.text) == (not question.strip())
    assert not server.prompts and not server.store.retrieval_calls


def test_local_web_explains_timeout_in_interface_language(server, monkeypatch):
    async def timeout(*args, **kwargs):
        raise ServiceError("query_timeout", "PRIVATE_TIMEOUT_DETAIL", 504, True)

    monkeypatch.setattr(main, "server_settings", replace(main.server_settings, mode="web"))
    monkeypatch.setattr(main, "_history_store", {})
    monkeypatch.setattr(main.server_runtime.executor, "run", timeout)
    client = TestClient(main.app)
    client.cookies.set("lang", "nl")
    response = client.post("/api/ask", data={"question": "report"})
    assert "De wachttijd voor het antwoord is verstreken" in response.text
    assert "PRIVATE_TIMEOUT_DETAIL" not in response.text


def test_server_form_waits_for_startup_and_requires_a_structured_result(server, server_ui, monkeypatch):
    server.runtime.startup_done = False
    response = server_ui.post("/api/ask", data={"question": "report"}, headers=QUERY)
    assert 'class="error"' in response.text and not server.prompts
    server.runtime.startup_done = True
    monkeypatch.setattr(main, "rag_query", lambda *a, **k: ("legacy answer", "PRIVATE_PREVIEW"))
    response = server_ui.post("/api/ask", data={"question": "report"}, headers=QUERY)
    assert 'class="error"' in response.text
    assert "legacy answer" not in response.text and "PRIVATE_PREVIEW" not in response.text


def test_real_uvicorn_startup_health_and_auth_on_isolated_loopback_port(tmp_path):
    from fixture_python import start_python

    root = tmp_path / "http-corpus"
    root.mkdir()
    keyfile = tmp_path / "http-keys.json"
    keyfile.write_text(json.dumps({"keys": [
        {"id": "query", "role": "query", "sha256": hashlib.sha256(QUERY_KEY.encode()).hexdigest()},
        {"id": "admin", "role": "admin", "sha256": hashlib.sha256(ADMIN_KEY.encode()).hexdigest()},
    ]}), encoding="utf-8")
    keyfile.chmod(0o600)
    with socket.socket() as reserved:
        reserved.bind(("127.0.0.1", 0))
        port = reserved.getsockname()[1]
    env = {**os.environ, "LOCALRAG_MODE": "api-only", "LOCALRAG_AUTH_ENABLED": "1",
           "LOCALRAG_API_KEYS_FILE": str(keyfile), "LOCALRAG_DOCS_ROOT": str(root),
           "INDEX_PATH": str(tmp_path / "http-index"), "LOCALRAG_SKIP_STARTUP": "1",
           "OLLAMA_BASE_URL": "http://127.0.0.1:9", "LOCALRAG_HOST": "127.0.0.1", "PORT": str(port)}
    process = start_python("main.py", env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        with httpx.Client(base_url=f"http://127.0.0.1:{port}", timeout=2) as client:
            deadline = time.monotonic() + 30
            while time.monotonic() < deadline:
                if process.poll() is not None:
                    raise AssertionError("Isolated server exited during startup.")
                try:
                    if client.get("/health/live").status_code == 200:
                        break
                except httpx.TransportError:
                    pass
                time.sleep(0.1)
            else:
                raise AssertionError("Isolated server did not become live.")
            assert client.get("/health/ready").json() == {"status": "not_ready"}
            assert_error(client.get("/api/v1/index"), 401, "unauthorized")
            assert client.get("/api/v1/index", headers=QUERY).status_code == 200
            assert_error(client.get("/api/v1/admin/config", headers=QUERY), 403, "forbidden")
            assert client.get("/api/v1/admin/config", headers=ADMIN).json()["mode"] == "api-only"
            response = client.post("/api/v1/query", json={"question": "fixture only"},
                                   headers={**QUERY, "X-Request-ID": "req_real_http"})
            assert_error(response, 503, "index_not_ready")
            assert response.json()["error"]["request_id"] == "req_real_http"
            assert_error(client.post("/api/runtime-config", json={"docs_path": "C:/outside"}, headers=QUERY),
                         403, "forbidden")
            assert_error(client.post("/api/runtime-config", json={"docs_path": "C:/outside"}, headers=ADMIN),
                         404, "not_found")
            assert_error(client.get("/openapi.json", headers=ADMIN), 404, "not_found")
    finally:
        process.terminate()
        process.communicate(timeout=15)


def test_isolated_web_acceptance_uses_only_the_answer_retrieval(server, rebuild_corpus, monkeypatch, caplog):
    from scripts import assert_eval_gate as gate
    from scripts.web_acceptance import WebAcceptance, create_app

    monkeypatch.setattr(core, "SERVER_MODE", False)
    monkeypatch.setattr(main, "server_settings", replace(main.server_settings, mode="web"))
    monkeypatch.setattr(main, "server_runtime", server.runtime)
    monkeypatch.setattr(main, "APP_RELEASE", "c" * 40)
    monkeypatch.setattr(core, "get_default_model", lambda models: MODEL)
    row = {"name": MODEL, "digest": "sha256:" + "d" * 64}
    monkeypatch.setattr(main, "fetch_model_inventory", lambda: [row])
    monkeypatch.setattr(main, "get_retrieval_debug_snapshot", lambda *args: pytest.fail("second retrieval"))
    monkeypatch.setattr(main, "get_embedding_runtime_info", lambda: {})
    monkeypatch.setattr(core, "MAX_CONTEXT_DISPLAY_CHARS", 2000)
    retrieve = Mock(wraps=core.retrieve_relevant_docs_with_debug)
    monkeypatch.setattr(core, "retrieve_relevant_docs_with_debug", retrieve)
    caplog.set_level(logging.INFO)
    acceptance = WebAcceptance(main, core, image_sha256="b" * 64, model=MODEL, top_k=6)
    app = create_app(main, acceptance, 7862)
    assert not hasattr(main.app.state, "web_acceptance")
    web = TestClient(app, base_url="http://127.0.0.1:7862", client=("127.0.0.1", 12500))
    assert web.get("/api/meta", headers={"Host": "example.org"}).status_code == 403
    assert web.post("/api/reindex").status_code == 404
    expected = acceptance.binding
    meta = web.get("/api/meta").json()
    assert "web_eval_binding" not in meta and "model_sha256" not in meta
    gate.verify_app_metadata(meta, expected)
    with pytest.raises(gate.WebEvidenceError):
        gate.verify_app_metadata(meta, dict(expected, model_sha256="a" * 64))
    form = {"question": "Когда нужно сдать отчёт?", "model": MODEL, "require_selected_model": "1",
            "role": "archivist", "role_style": "balanced", "answer_language": "ru", "topk": "6", "debug_mode": "1"}
    response = web.post("/api/ask", data=form, headers={"X-Request-ID": "eval-ask-1"})
    assert response.headers["X-Request-ID"] == "eval-ask-1"
    assert response.headers.get("X-LocalRAG-Web-Eval-Binding-SHA256") == gate.sha(gate.canonical(expected))
    assert response.headers["X-LocalRAG-Index-Revision"] == expected["index_revision"]
    assert response.headers["X-LocalRAG-Evidence-Truncated"] == "false"
    answer, contexts, files = gate.extract_evidence(response.text, topk=6, expected_sources=["report.txt"])
    assert answer == "Отчёт нужно сдать к пятнице." and set(files) == {"report.txt"}
    assert any("[source: report.txt | lines 1-2]" in block for block in contexts)
    assert main.HISTORY_COOKIE_NAME not in response.cookies and "debug-card" not in response.text
    for private in (form["question"], answer, "The report is due Friday.", "source_sha256"):
        assert private not in caplog.text
    assert retrieve.call_count == len(server.prompts) == 1

    monkeypatch.setattr(core, "MAX_CONTEXT_DISPLAY_CHARS", 15)
    cut = web.post("/api/ask", data=form)
    assert cut.headers["X-LocalRAG-Evidence-Truncated"] == "true"
    for change in ({"role": "analyst"}, {"model": "other"}, {"topk": "5"}):
        assert "X-LocalRAG-Web-Eval-Binding-SHA256" not in web.post("/api/ask", data=form | change).headers
    row["digest"] = "a" * 64
    assert web.get("/api/meta").status_code == 503
    assert "X-LocalRAG-Evidence-Truncated" not in web.post("/api/ask", data=form).headers
    row["digest"] = expected["model_sha256"]
    core.vectordb._localrag_revision = "idx_changed"
    assert web.get("/api/meta").status_code == 503
    assert "X-LocalRAG-Evidence-Truncated" not in web.post("/api/ask", data=form).headers
    assert retrieve.call_count == len(server.prompts) == 2
