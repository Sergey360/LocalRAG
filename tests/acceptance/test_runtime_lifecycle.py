"""Actual HTTP/process lifecycle with deterministic dependencies, not live models."""
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
from pathlib import Path
import secrets
import signal
import subprocess
import socket
import stat
import time
from types import SimpleNamespace
from unittest.mock import Mock
from urllib.parse import quote

import pytest


@pytest.fixture
def managed(candidate_process):
    if candidate_process is None:
        pytest.skip("managed disposable candidate required for lifecycle")
    yield candidate_process
    for marker in ("hold-query", "hold-rebuild", "hold-embedding", "hold-model",
                   "fail-query", "fail-rebuild", "dependency-down"):
        candidate_process.marker(marker, False)


def job_done(server, receipt, *, candidate=None):
    identity = ("job_id", "request_id", "kind", "created_at")
    fields = {*identity, "status", "started_at", "finished_at", "result", "error"}
    assert set(receipt) == fields and receipt["status"] == "queued"
    assert all(isinstance(receipt[k], str) and receipt[k] for k in identity)
    assert all(receipt[k] is None for k in ("started_at", "finished_at", "result", "error"))
    request = candidate.request if candidate is not None else server.http
    seen = {receipt["request_id"]}
    job = receipt

    def finished():
        nonlocal job
        response = request("GET", "/api/v1/jobs/" + receipt["job_id"], role="admin")
        assert response.status_code == 200
        poll_id = response.headers["X-Request-ID"]
        assert poll_id and poll_id not in seen
        seen.add(poll_id)
        # Each response must stand alone. Never fill gaps from an earlier poll.
        try:
            previous, job = job, response.json()
        except ValueError:
            # requests' JSONDecodeError also inherits RequestException, which
            # the process readiness loop treats as a transient connection error.
            raise AssertionError("Invalid job response") from None
        assert set(job) == fields and all(job[k] == receipt[k] for k in identity)
        if previous["status"] == "running":
            assert job["started_at"] == previous["started_at"]
        if job["status"] == "queued":
            assert job == receipt
            return False
        assert isinstance(job["started_at"], str) and job["started_at"]
        if job["status"] == "running":
            assert job["finished_at"] is job["result"] is job["error"] is None
            return False
        assert isinstance(job["finished_at"], str) and job["finished_at"]
        if job["status"] == "succeeded":
            assert isinstance(job["result"], dict) and job["error"] is None
        else:
            assert job["status"] == "failed" and job["result"] is None
            error = job["error"]
            assert isinstance(error, dict) and set(error) == {"code", "message", "request_id", "retryable"}
            assert error["request_id"] == receipt["request_id"]
        return True

    server.wait(finished)
    return job


def query(server, *, timeout=5, **payload):
    return server.http("POST", "/api/v1/query", timeout=timeout,
                       json={"question": "Where must the fixture operator store backups?", **payload})


def test_fixture_answer_requires_retrieved_policy_text():
    from fixture_server import fixture_answer

    cedar = "The fixture operator stores backups in the Cedar vault."
    maple = "The fixture operator stores backups in the Maple vault."
    for policy in (cedar, maple):
        assert fixture_answer(f"[source: example.txt | lines 1-3]\nPolicy\n{policy}\nChecks") == policy
    for invalid in ("", "[source: Maple vault | filename metadata]\nCedar vault", cedar + "\n---\n" + maple):
        with pytest.raises(AssertionError, match="backup policy"):
            fixture_answer(invalid)


def test_fixture_events_keep_only_generated_request_ids(process_double):
    from fixture_server import fixture_controls

    public = "contract-" + "0" * 32
    ids = iter([public, "PRIVATE_VALUE", public + "-PRIVATE", "contract-" + "x" * 32])
    event, _ = fixture_controls(process_double.state, ids.__next__)
    for name in ("retrieval_started", "query_started", "query_finished", "query_started", "inventory_request_online"):
        event(name, model_name="PRIVATE_MODEL")
    records = process_double.read_events()
    assert [row.get("request_id") for row in records] == [public, None, None, None, None]
    assert [row.get("fixture_model") for row in records] == [None, "other", None, "other", None]
    assert "PRIVATE" not in json.dumps(records)


@pytest.fixture
def process_double(tmp_path):
    from managed import CandidateProcess

    # No socket, real process or key file. Exercise the same stop/restart path.
    server = CandidateProcess.__new__(CandidateProcess)
    server.state = tmp_path
    server.log = Mock()
    server.start = Mock()
    server.event_offset = 0
    server.process = Mock(pid=42)
    server.process.poll.return_value = None
    server.process.wait.return_value = 0
    return server


@pytest.mark.parametrize("fault", [
    "missing_identity", "wrong_job", "wrong_submission", "wrong_kind", "wrong_creation",
    "changed_start", "back_to_queued", "stale_header", "wrong_error_id", "missing_result", "invalid_json",
])
def test_job_poll_rejects_inconsistent_snapshots(process_double, fault):
    receipt = dict(job_id="job", request_id="submit", kind="model_pull", status="queued",
                   created_at="2026-01-01T00:00:00Z", started_at=None, finished_at=None, result=None, error=None)
    running = dict(receipt, status="running", started_at="2026-01-01T00:00:01Z")
    terminal = dict(running, status="succeeded", finished_at="2026-01-01T00:00:02Z", result={"model": "a/b:c"})
    if fault == "missing_identity":
        for field in ("job_id", "request_id", "kind", "created_at"):
            del terminal[field]
    elif fault == "missing_result":
        del terminal["result"]
    elif fault == "back_to_queued":
        terminal = receipt
    elif fault == "wrong_error_id":
        terminal.update(status="failed", result=None,
                        error=dict(request_id="poll2", code="operation_failed", message="Failed", retryable=True))
    elif fault not in {"stale_header", "invalid_json"}:
        field = {"wrong_job": "job_id", "wrong_submission": "request_id", "wrong_kind": "kind",
                 "wrong_creation": "created_at", "changed_start": "started_at"}[fault]
        terminal[field] = "changed"
    def final_body():
        if fault == "invalid_json":
            from requests.exceptions import JSONDecodeError
            raise JSONDecodeError("Invalid", "{", 1)
        return terminal

    process_double.http = Mock(side_effect=[
        SimpleNamespace(status_code=200, headers={"X-Request-ID": "poll1"}, json=lambda: running),
        SimpleNamespace(status_code=200, headers={"X-Request-ID": "poll1" if fault == "stale_header" else "poll2"},
                        json=final_body),
    ])
    with pytest.raises(AssertionError):
        job_done(process_double, receipt)
    assert process_double.http.call_count == 2


@pytest.mark.parametrize("stale", [False, True])
def test_managed_http_checks_fresh_ids(process_double, monkeypatch, stale):
    from requests import Response
    from requests.adapters import HTTPAdapter

    ids = []

    def send(adapter, request, **kwargs):
        ids.append(request.headers["X-Request-ID"])
        response = Response()
        response.status_code = 200
        response.headers["X-Request-ID"] = ids[0] if stale else ids[-1]
        response._content = b"{}"
        return response

    monkeypatch.setattr(HTTPAdapter, "send", send)
    process_double.url = "http://fixture.invalid"
    process_double.http("GET", "/health/live", role=None)
    if stale:
        with pytest.raises(AssertionError, match="lifecycle request"):
            process_double.http("GET", "/health/live", role=None)
    else:
        process_double.http("GET", "/health/live", role=None)
        process_double.http("GET", "/health/live", role=None, request_id="installed-reference")
        assert ids[-1] == "installed-reference"
    assert ids[0] != ids[1]


def test_managed_start_tracks_only_new_events(process_double, monkeypatch):
    from managed import CandidateProcess
    import fixture_python

    server = process_double
    server.log_paths = []
    server.port, server.env, server.process = 12345, {}, None
    server.marker("stop-server")
    path = server.state / "events.jsonl"
    path.write_bytes(b'{"pid":42,"event":"shutdown_complete"}\n')
    offset = path.stat().st_size
    process = Mock(pid=42)
    process.poll.return_value = None
    process.wait.return_value = 0
    monkeypatch.setattr(fixture_python, "start_python", Mock(return_value=process))
    server.http = Mock(return_value=SimpleNamespace(status_code=200))
    CandidateProcess.start(server)
    try:
        assert server.event_offset == offset
        assert not (server.state / "stop-server").exists()
        with pytest.raises(AssertionError, match="shutdown"):
            CandidateProcess.start(server)
        fixture_python.start_python.assert_called_once()
        with path.open("ab") as file:
            file.write(b'{"pid":42,"event":"shutdown_started"}\n{"pid":42,')
        assert server.read_events(offset) == [{"pid": 42, "event": "shutdown_started"}]
    finally:
        with path.open("ab") as file:
            file.write(b'"event":"shutdown_complete"}\n')
        server.stop()
    assert server.log.closed


@pytest.mark.parametrize("reason", ["timeout", "exited", "failed", "missing", "other_pid", "old", "reversed"])
def test_managed_restart_rejects_abnormal_shutdown(tmp_path, process_double, reason):
    server = process_double
    process = server.process
    process.poll.return_value = 1 if reason == "exited" else None
    process.wait.return_value = 1 if reason == "failed" else 0
    if reason == "timeout":
        process.wait.side_effect = [subprocess.TimeoutExpired("fixture", 20), 1]
    events = ["shutdown_started", "shutdown_complete"]
    if reason == "missing":
        events.pop()
    if reason == "reversed":
        events.reverse()
    path = tmp_path / "events.jsonl"
    path.write_text("".join(json.dumps({"pid": 41 if reason == "other_pid" else 42, "event": event}) + "\n"
                            for event in events), encoding="utf-8")
    server.event_offset = path.stat().st_size if reason == "old" else 0
    with pytest.raises(AssertionError, match="shutdown"):
        server.restart()
    server.start.assert_not_called()
    server.log.close.assert_called_once()
    if reason == "timeout":
        process.kill.assert_called_once()
        assert process.wait.call_count == 2


@pytest.mark.parametrize("platform,code,complete", [
    ("nt", 0, True), ("posix", 0, True), ("posix", -signal.SIGTERM, True),
    ("posix", -signal.SIGTERM, False), ("posix", -9, True), ("nt", -signal.SIGTERM, True),
])
def test_managed_shutdown_requires_exit_and_asgi(process_double, monkeypatch, platform, code, complete):
    import asyncio
    import managed as controller
    from fixture_server import observe_lifespan

    server = process_double
    process = server.process
    monkeypatch.setattr(controller, "os", SimpleNamespace(name=platform))
    path = server.state / "events.jsonl"

    def event(name):
        with path.open("a", encoding="utf-8") as file:
            file.write(json.dumps({"pid": process.pid, "event": name}) + "\n")

    async def app(scope, receive, send):
        assert await receive() == {"type": "lifespan.shutdown"}
        await send({"type": "lifespan.shutdown.complete" if complete else "lifespan.shutdown.failed"})

    async def receive():
        return {"type": "lifespan.shutdown"}

    async def send(message):
        assert message["type"] == ("lifespan.shutdown.complete" if complete else "lifespan.shutdown.failed")

    def wait(timeout):
        assert (server.state / "stop-server").exists() == (platform == "nt")
        assert process.terminate.call_count == (platform == "posix")
        asyncio.run(observe_lifespan(app, event)({"type": "lifespan"}, receive, send))
        return code

    process.wait.side_effect = wait
    if not complete or code == -9 or (platform == "nt" and code):
        with pytest.raises(AssertionError, match="shutdown"):
            server.restart()
        server.start.assert_not_called()
    else:
        result = server.restart()
        assert result == {"pid": 42, "exit_code": code, "method": "marker" if platform == "nt" else "SIGTERM"}
        server.start.assert_called_once_with(ready=True)
    process.kill.assert_not_called()


def test_pdf_pages_and_lines_survive_restart(managed, candidate, policy_pdf, tmp_path, request):
    server, pdf = managed, policy_pdf
    previous_revision, previous_files = saved_index(server)
    index = tmp_path / "pdf-index"
    original = {key: server.env[key] for key in ("LOCALRAG_DOCS_ROOT", "INDEX_PATH")}
    phases = []
    references = {}
    try:
        server.env.update(LOCALRAG_DOCS_ROOT=str(pdf.root), INDEX_PATH=str(index))
        for status in ("ready_ask", "ready_loaded"):
            stopped = server.restart()
            pid = server.process.pid
            assert stopped["pid"] != pid
            state = candidate.request("GET", "/api/v1/index")
            assert state.status_code == 200
            info = state.json()
            assert info["status"] == status and info["ready"] and info["indexed_file_count"] == 2
            saved = {name: (index / name).read_bytes() for name in previous_files}
            if status == "ready_ask":
                revision, built = info["index_revision"], saved
                assert revision and revision != previous_revision
            else:
                assert stopped["pid"] == phases[0]["pid"] and info["index_revision"] == revision
                assert all(saved[name] == data for name, data in built.items())

            queries = []
            for top_k, visible in ((1, True), (3, True), (3, False)):
                offset = (server.state / "events.jsonl").stat().st_size
                response = candidate.request("POST", "/api/v1/query", json={
                    "question": pdf.question, "answer_language": "en", "top_k": top_k, "include_sources": visible,
                })
                assert response.status_code == 200
                reply = response.json()
                assert reply["request_id"] == response.headers["X-Request-ID"]
                pdf.check(reply, revision, top_k if visible else 0)
                events = [row["event"] for row in server.read_events(offset) if row["pid"] == pid]
                searches, generations = events.count("retrieval_started"), events.count("query_started")
                assert searches == generations == 1
                rows = reply["sources"]
                if status == "ready_ask":
                    references[top_k, visible] = rows
                else:
                    assert rows == references[top_k, visible]
                encoded = json.dumps(rows, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
                queries.append({
                    "request_id": reply["request_id"], "top_k": top_k, "include_sources": visible,
                    "retrievals": searches, "generations": generations,
                    "coordinates": [[r["page"], r["line_start"], r["line_end"], r["synthetic"]] for r in rows],
                    "answer_sha256": hashlib.sha256(reply["answer"].encode()).hexdigest(),
                    "sources_sha256": hashlib.sha256(encoded).hexdigest(),
                })
            events = [row["event"] for row in server.read_events(server.event_offset) if row["pid"] == pid]
            builds, loads = events.count("rebuild_started"), events.count("index_load")
            assert (builds, loads) == ((1, 0) if status == "ready_ask" else (0, 1))
            phases.append(dict(stop=stopped, pid=pid, status=status, builds=builds, loads=loads, queries=queries))
        assert len({exchange["request_id"] for exchange in candidate.exchanges}) == 8
    finally:
        server.env.update(original)
        if server.process is not None:
            stopped = server.restart()
    assert stopped["pid"] == phases[-1]["pid"] and server.process.pid != stopped["pid"]
    restored, files = saved_index(server)
    assert restored == previous_revision and all(files[name] == data for name, data in previous_files.items())
    request.node.user_properties.append(("pdf_source", json.dumps({
        "revision": revision, "phases": phases, "final_stop": stopped, "restored_pid": server.process.pid,
    })))


def test_hidden_sources_use_one_retrieval_per_request(managed):
    server = managed
    revision = server.http("GET", "/api/v1/index").json()["index_revision"]
    assert revision
    for visible in (True, False):
        retrievals = server.events("retrieval_started")
        generations = server.events("query_started")
        response = query(server, include_sources=visible)
        assert response.status_code == 200
        assert server.events("retrieval_started") == retrievals + 1
        assert server.events("query_started") == generations + 1
        result = response.json()
        assert result["index_revision"] == revision
        assert result["answer"] == "The fixture operator stores backups in the Cedar vault."
        if visible:
            assert any(s["file"] == "contracts/evidence.txt" and not s["synthetic"]
                       and result["answer"] in s["excerpt"] for s in result["sources"])
        else:
            assert result["sources"] == []


def check_model_policy(server, candidate, revision, *, restricted, reloaded=False):
    """Match the process policy to both the public answer and the fixture worker."""
    first, second = candidate.model, "fixture/second:latest"
    default, allowed = (second, [second]) if restricted else (first, [first, second])
    config = read_ok(candidate, "/api/v1/admin/config", role="admin")
    assert config["default_model"] == default and config["allowed_models"] == allowed
    catalogue = read_ok(candidate, "/api/v1/models")
    assert catalogue == {"default_model": default, "models": [
        {"name": name, "available": True} for name in allowed]}
    pid = server.process.pid
    offset = len(server.read_events(server.event_offset))
    calls = []

    def ask(**options):
        return candidate.request("POST", "/api/v1/query", json={"question": candidate.question, **options})

    def answered(response, model, label):
        rid = check_corpus_reply(response, revision)
        assert response.json()["model"] == model
        calls.append((rid, label))
        return rid

    automatic = answered(ask(), default, "second" if restricted else "primary")
    if restricted:
        response = ask(model=first)
        check_rejection(response, 403, "model_forbidden", retryable=False)
        explicit = response.headers["X-Request-ID"]
    else:
        explicit = answered(ask(model=second), second, "second")

    state = read_ok(candidate, "/api/v1/index")
    assert state["index_revision"] == revision and state["ready"] and not state["needs_reindex"]
    assert state["indexed_file_count"] == 1
    events = server.read_events(server.event_offset)
    if reloaded:
        assert state["status"] == "ready_loaded"
        assert [(e["pid"], e["event"]) for e in events if e["event"] in {"index_load", "rebuild_started"}] == [
            (pid, "index_load")]
    # A rejected request must not reach either retrieval or the worker.
    stages = ("retrieval_started", "query_started", "query_finished")
    observed = [(e["pid"], e.get("request_id"), e["event"], e.get("fixture_model"))
                for e in events[offset:] if e["event"] in stages]
    assert observed == [(pid, rid, step, label if step == "query_started" else None)
                        for rid, label in calls for step in stages]
    return {"pid": pid, "default_id": automatic, "explicit_id": explicit,
            "workers": [row[-1] for row in observed if row[2] == "query_started"]}


def exercise_model_policy(server, candidate, index, restart):
    original = {k: server.env[k] for k in ("LLM_MODEL", "LOCALRAG_ALLOWED_MODELS")}
    second = "fixture/second:latest"
    assert original == {"LLM_MODEL": candidate.model, "LOCALRAG_ALLOWED_MODELS": f"{candidate.model},{second}"}
    files = [server.secret, server.state / "profile.json", index / "index.meta.json",
             index / "index.faiss", index / "index.pkl"]
    before = [path.read_bytes() for path in files]
    metadata = json.loads(before[2])
    revision = metadata["index_revision"]
    assert revision and metadata["index_snapshot_sha256"] == fixture_snapshot(index, metadata)
    phases = {}

    def check(phase, restricted, *, reloaded=False):
        phases[phase] = check_model_policy(server, candidate, revision, restricted=restricted, reloaded=reloaded)
        for path, content in zip(files, before):
            unchanged = path.read_bytes() == content
            assert unchanged, f"Unexpected changes in {path.name}"

    check("initial", False)
    try:
        patch = {"default_model": second, "allowed_models": [second]}
        changed = candidate.request("PATCH", "/api/v1/admin/config", role="admin", json=patch)
        assert changed.status_code == 200
        assert all(changed.json()[name] == value for name, value in patch.items())
        check("patched", True)
        restart("same_environment")
        check("same_environment", False, reloaded=True)
        server.env["LLM_MODEL"] = second
        server.env.pop("LOCALRAG_ALLOWED_MODELS")
        restart("changed_environment")
        check("changed_environment", True, reloaded=True)
    finally:
        server.env.update(original)
        if server.process is not None:
            restart("original_environment")
    check("original_environment", False, reloaded=True)
    assert len({e["request_id"] for e in candidate.exchanges}) == len(candidate.exchanges) == 26
    return {"revision": revision, "patch_id": changed.headers["X-Request-ID"], "phases": phases}


def test_patch_resets_on_fresh_process_and_profile_index_persist(managed, candidate, request):
    def restart(phase):
        pid = managed.process.pid
        stopped = managed.restart()
        assert stopped["pid"] == pid and managed.process.pid != pid
        request.node.user_properties.append((phase, json.dumps({**stopped, "next_pid": managed.process.pid})))

    record = exercise_model_policy(managed, candidate, managed.state / "index", restart)
    request.node.user_properties.append(("model_policy", json.dumps(record)))


def check_rejection(response, status, code, *, retryable=True):
    assert response.status_code == status
    body = response.json()
    assert set(body) == {"error"}
    error = body["error"]
    assert set(error) == {"code", "message", "request_id", "retryable"}
    assert error["request_id"] == response.headers["X-Request-ID"]
    assert error["code"] == code and error["retryable"] is retryable


def check_busy_writes(candidate):
    # Use a non-default model so 409 cannot be the active-model guard.
    for probe, method, path, kwargs in (
        ("rebuild", "POST", "/api/v1/index/rebuild", {"json": {}}),
        ("configure", "PATCH", "/api/v1/admin/config", {"json": {"default_model": "fixture/second:latest"}}),
        ("pull", "POST", "/api/v1/admin/models/pull", {"json": {"model": "fixture/transient:small"}}),
        ("delete", "DELETE", "/api/v1/admin/models/" + quote("fixture/second:latest", safe=""), {}),
    ):
        response = candidate.request(method, path, probe=probe, role="admin", **kwargs)
        check_rejection(response, 409, "operation_conflict")


def read_ok(candidate, path, role="query"):
    response = candidate.request("GET", path, role=role)
    assert response.status_code == 200
    return response.json()


def check_rebuild_admission(server, candidate):
    index = "/api/v1/index"
    config = "/api/v1/admin/config"
    original = read_ok(candidate, config, role="admin")
    assert original["default_model"] == candidate.model and "fixture/second:latest" in original["allowed_models"]
    previous = read_ok(candidate, index)["index_revision"]
    assert previous
    ready = "/health/ready"
    assert candidate.request("GET", ready, role=None).status_code == 200
    starts = server.events("rebuild_started")
    other_work = ("model_started", "retrieval_started", "query_started")
    counts = [server.events(name) for name in other_work]
    polls = []

    def poll():
        response = candidate.request("GET", "/api/v1/jobs/" + receipt["job_id"], role="admin")
        assert response.status_code == 200
        job = response.json()
        assert all(job[field] == receipt[field] for field in ("job_id", "request_id", "kind", "created_at"))
        polls.append(response.headers["X-Request-ID"])
        return job

    server.marker("hold-rebuild")
    try:
        response = candidate.request("POST", index + "/rebuild", role="admin", json={}, probe="submit")
        assert response.status_code == 202
        receipt = response.json()
        assert receipt["request_id"] == response.headers["X-Request-ID"]
        assert receipt["kind"] == "index_rebuild" and receipt["status"] == "queued"
        assert receipt["started_at"] is None and receipt["finished_at"] is None
        server.wait(lambda: server.events("rebuild_started") > starts)
        running = poll()
        assert running["status"] == "running" and running["started_at"] and running["finished_at"] is None
        assert running["result"] is None and running["error"] is None
        assert candidate.request("GET", "/health/live", role=None, probe="live", timeout=1).status_code == 200
        assert candidate.request("GET", ready, role=None, probe="unready").status_code == 503
        query_response = candidate.request("POST", "/api/v1/query", probe="blocked", json={"question": candidate.question})
        check_rejection(query_response, 409, "operation_conflict")
        check_busy_writes(candidate)
        assert poll() == running
    finally:
        server.marker("hold-rebuild", False)

    job = None

    def complete():
        nonlocal job
        job = poll()
        assert job["started_at"] == running["started_at"]
        assert job["status"] in {"running", "succeeded"}
        return job["status"] == "succeeded"

    server.wait(complete)
    assert job["finished_at"] and job["error"] is None
    current = job["result"]["index_revision"]
    assert current and current != previous
    assert read_ok(candidate, index) == job["result"]
    assert candidate.request("GET", ready, role=None, probe="ready").status_code == 200
    assert read_ok(candidate, config, role="admin") == original
    assert server.events("rebuild_started") == starts + 1
    assert [server.events(name) for name in other_work] == counts
    assert len({e["request_id"] for e in candidate.exchanges}) == len(candidate.exchanges)
    return {"job_id": job["job_id"], "request_id": job["request_id"], "poll_ids": polls,
            "states": [receipt["status"], running["status"], job["status"]],
            "before": previous, "after": current}


def test_http_rebuild_conflicts_readiness_and_revision_reload(managed, candidate, request):
    result = check_rebuild_admission(managed, candidate)
    loads = managed.events("index_load")
    starts = managed.events("rebuild_started")
    stopped = managed.restart()
    assert managed.process.pid != stopped["pid"]
    restored = read_ok(candidate, "/api/v1/index")
    assert restored["status"] == "ready_loaded" and restored["index_revision"] == result["after"]
    assert managed.events("index_load") == loads + 1 and managed.events("rebuild_started") == starts
    lost = candidate.request("GET", "/api/v1/jobs/" + result["job_id"], role="admin")
    assert lost.status_code == 404 and lost.json()["error"]["code"] == "not_found"
    assert lost.json()["error"]["request_id"] == lost.headers["X-Request-ID"]
    assert len({e["request_id"] for e in candidate.exchanges}) == len(candidate.exchanges)
    request.node.user_properties.append(("rebuild_admission", json.dumps({
        **result, "stop": stopped, "restored_pid": managed.process.pid, "missing_job": lost.headers["X-Request-ID"],
    })))


def fixture_snapshot(index, metadata):
    """Independently check the tiny disposable snapshot, without importing the server."""
    identity = {k: metadata[k] for k in ("index_revision", "docs_root", "embedding_model", "embedding_adapter_version")}
    for key in ("corpus_bind_sha256", "pdf_ocr"):
        if key in metadata:
            identity[key] = metadata[key]
    check = hashlib.sha256(json.dumps(identity, sort_keys=True, separators=(",", ":")).encode())
    for name in ("index.faiss", "index.pkl"):
        data = (index / name).read_bytes()
        assert data
        check.update(hashlib.sha256(data).digest())
    return check.hexdigest()


def prepare_mismatch(index, mismatch):
    path = index / "index.meta.json"
    original = json.loads(path.read_bytes())
    assert original["index_snapshot_sha256"] == fixture_snapshot(index, original)
    metadata = original.copy()
    if mismatch == "docs_root":
        # A legacy index predates both the root and the digest covering it.
        del metadata["docs_root"], metadata["index_snapshot_sha256"]
    elif mismatch == "index_snapshot_sha256":
        del metadata[mismatch]
    else:
        assert mismatch in {"embedding_model", "embedding_adapter_version"}
        metadata[mismatch] = "fixture/old-embeddings" if mismatch == "embedding_model" else original[mismatch] + 1
        assert metadata[mismatch] != original[mismatch]
        # A stale digest would reject this fixture even without the config check.
        metadata["index_snapshot_sha256"] = fixture_snapshot(index, metadata)
    path.write_text(json.dumps(metadata), encoding="utf-8")
    return original


def check_corpus_blocked(server, candidate):
    assert candidate.request("GET", "/health/live", role=None).status_code == 200
    assert candidate.request("GET", "/health/ready", role=None).status_code == 503
    denied = candidate.request("POST", "/api/v1/query", json={"question": candidate.question})
    check_rejection(denied, 503, "index_not_ready")
    assert "Cedar vault" not in denied.text and "Maple vault" not in denied.text
    activity = [e["event"] for e in server.read_events(server.event_offset)
                if e["event"] in {"rebuild_started", "embeddings_requested", "index_load",
                                  "retrieval_started", "query_started"}]
    assert activity == ["rebuild_started"]
    return denied.headers["X-Request-ID"]


def check_corpus_reply(response, revision, alternate=None):
    assert response.status_code == 200
    reply = response.json()
    assert reply["request_id"] == response.headers["X-Request-ID"]
    assert reply["index_revision"] == revision
    vault, excluded = ("Maple", "Cedar") if alternate else ("Cedar", "Maple")
    assert reply["answer"] == f"The fixture operator stores backups in the {vault} vault."
    assert excluded + " vault" not in json.dumps(reply)
    assert {s["file"] for s in reply["sources"]} == {alternate or "contracts/evidence.txt"}
    assert any(not s["synthetic"] and reply["answer"] in s["excerpt"] for s in reply["sources"])
    return reply["request_id"]


@pytest.mark.parametrize("fault", ["return_b_revision", "return_b_text", "missing_b_revision"])
def test_corpus_reply_rejects_stale_evidence(fault):
    a = "The fixture operator stores backups in the Cedar vault."
    b = "The fixture operator stores backups in the Maple vault."
    alternate = "alternate.txt" if fault == "missing_b_revision" else None
    revision, answer = ("idx_b", b) if alternate else ("idx_restored", a)
    row = dict(file=alternate or "contracts/evidence.txt", synthetic=False, excerpt=answer)
    body = dict(request_id="query", index_revision=revision, answer=answer, sources=[row])
    response = SimpleNamespace(status_code=200, headers={"X-Request-ID": "query"}, json=lambda: body)
    assert check_corpus_reply(response, revision, alternate) == "query"
    if fault == "return_b_text":
        row["excerpt"] = b
    else:
        body["index_revision"] = None if alternate else "idx_b"
    with pytest.raises(AssertionError):
        check_corpus_reply(response, revision, alternate)


def check_corpus_phase(server, candidate, index, root, config, previous, *, reload, alternate=None):
    state = read_ok(candidate, "/api/v1/index")
    assert state["status"] == ("ready_loaded" if reload else "ready_ask")
    assert state["ready"] and not state["needs_reindex"] and state["indexed_file_count"] == 1
    revision = state["index_revision"]
    assert isinstance(revision, str) and revision
    assert (revision == previous) == reload
    metadata = json.loads((index / "index.meta.json").read_bytes())
    assert metadata["docs_root"] == str(root.resolve()) and metadata["index_revision"] == revision
    for field in ("embedding_model", "embedding_adapter_version"):
        assert metadata[field] == config[field]
    checksum = fixture_snapshot(index, metadata)
    assert checksum == metadata["index_snapshot_sha256"]
    response = candidate.request("POST", "/api/v1/query", json={"question": candidate.question})
    request_id = check_corpus_reply(response, revision, alternate)
    events = server.read_events(server.event_offset)
    operations = ("index_load", "rebuild_started", "embeddings_requested")
    queries = ("retrieval_started", "query_started", "query_finished")
    activity = [e for e in events if e["event"] in operations + queries]
    assert all(e["pid"] == server.process.pid for e in activity)
    expected = ["embeddings_requested", "index_load"] if reload else ["rebuild_started", "embeddings_requested"]
    observed = [e["event"] for e in activity]
    assert observed == expected + list(queries)
    assert all(e.get("request_id") == request_id for e in activity if e["event"] in queries)
    return dict(revision=revision, snapshot_sha256=checksum, status=state["status"], request_id=request_id,
                loads=observed.count("index_load"), builds=observed.count("rebuild_started"))


@pytest.mark.parametrize("mismatch", [
    "docs_root", "embedding_model", "embedding_adapter_version", "index_snapshot_sha256",
])
def test_legacy_corpus_identity_forces_background_rebuild(managed, candidate, request, mismatch):
    server = managed
    index = server.state / "index"
    previous, snapshot = saved_index(server)
    initial = server.stop()
    try:
        config = prepare_mismatch(index, mismatch)
        assert config == json.loads(snapshot["index.meta.json"])
        assert config["index_revision"] == previous and config["docs_root"] == str(server.corpus.resolve())
        server.marker("hold-rebuild")
        server.start(ready=False)
        pid = server.process.pid
        assert pid != initial["pid"]
        server.wait(lambda: any(e["event"] == "rebuild_started" for e in server.read_events(server.event_offset)))
        blocked = check_corpus_blocked(server, candidate)
    finally:
        server.marker("hold-rebuild", False)
        if server.process is None:
            server.start()
    server.wait(lambda: server.http("GET", "/health/ready", role=None).status_code == 200)
    built = check_corpus_phase(server, candidate, index, server.corpus, config, previous, reload=False)
    saved = saved_index(server)
    stopped = server.restart()
    assert stopped["pid"] == pid and server.process.pid != pid
    loaded = check_corpus_phase(server, candidate, index, server.corpus, config, built["revision"], reload=True)
    assert saved_index(server) == saved
    assert len({item["request_id"] for item in candidate.exchanges}) == len(candidate.exchanges) == 7
    request.node.user_properties.append(("corpus_identity", json.dumps({
        "mismatch": mismatch, "initial_revision": previous, "blocked_request_id": blocked,
        "built": dict(built, stop=initial, pid=pid), "loaded": dict(loaded, stop=stopped, pid=server.process.pid),
    })))


@pytest.mark.parametrize("fault,status", [("missing", "build_failed"), ("empty", "no_documents")])
def test_unavailable_corpus_blocks_reload_until_restored(managed, request, fault, status):
    server = managed
    revision = server.http("GET", "/api/v1/index").json()["index_revision"]
    assert revision
    events = ("index_load", "rebuild_started", "retrieval_started", "query_started")
    loads, builds, retrievals, queries = (server.events(name) for name in events)
    index = server.state / "index"
    snapshot = {name: (index / name).read_bytes() for name in ("index.meta.json", "index.faiss", "index.pkl")}
    detached = server.state / "detached-corpus"
    original = server.stop()
    server.corpus.rename(detached)
    try:
        if fault == "empty":
            server.corpus.mkdir()
        server.start(ready=False)
        assert server.process.pid != original["pid"]
        server.wait(lambda: server.http("GET", "/api/v1/index").json()["status"] == status)
        state = server.http("GET", "/api/v1/index").json()
        assert not state["ready"] and state["index_revision"] is None and state["indexed_file_count"] == 0
        assert server.http("GET", "/health/live", role=None).status_code == 200
        assert server.http("GET", "/health/ready", role=None).status_code == 503
        denied = query(server)
        assert denied.status_code == 503 and denied.json()["error"]["code"] == "index_not_ready"
        assert "Cedar vault" not in denied.text
        assert [server.events(name) for name in events] == [loads, builds + 1, retrievals, queries]
    finally:
        try:
            unavailable = server.stop()
        finally:
            if fault == "empty":
                server.corpus.rmdir()
            detached.rename(server.corpus)
            server.start()

    assert server.process.pid != unavailable["pid"]
    state = server.http("GET", "/api/v1/index").json()
    assert state["status"] == "ready_loaded" and state["index_revision"] == revision
    assert server.events("index_load") == loads + 1 and server.events("rebuild_started") == builds + 1
    assert all((index / name).read_bytes() == saved for name, saved in snapshot.items())
    answer = query(server)
    assert answer.status_code == 200 and answer.json()["index_revision"] == revision
    assert any("Cedar vault" in row["excerpt"] for row in answer.json()["sources"] if not row["synthetic"])
    request.node.user_properties.append(("corpus_recovery", json.dumps({
        "root": fault, "status": status, "query_status": denied.status_code, "revision": revision,
        "initial_stop": original, "degraded_stop": unavailable, "restored_pid": server.process.pid,
    })))


def saved_index(server):
    initial = server.http("GET", "/api/v1/index").json()
    revision = initial["index_revision"]
    assert initial["ready"] and revision and initial["indexed_file_count"] == 1
    index = server.state / "index"
    snapshot = {name: (index / name).read_bytes() for name in ("index.meta.json", "index.faiss", "index.pkl")}
    return revision, snapshot


def test_disappearing_input_does_not_replace_persisted_index(managed, request):
    server = managed
    revision, snapshot = saved_index(server)
    starts = server.events("embedding_started")
    extra = server.corpus / "supplement.txt"
    with extra.open("x", encoding="utf-8") as file:
        file.write("Temporary backup supplement.")
    try:
        server.marker("hold-embedding")
        response = server.http("POST", "/api/v1/index/rebuild", role="admin", json={})
        assert response.status_code == 202
        server.wait(lambda: server.events("embedding_started") > starts)
        extra.unlink()
    finally:
        server.marker("hold-embedding", False)
        extra.unlink(missing_ok=True)

    job = job_done(server, response.json())
    check_failed_publication(server, request, revision, snapshot, job, fault="removed_file")


@pytest.mark.skipif(os.name != "posix" or os.geteuid() == 0, reason="nonroot POSIX directory access required")
def test_unreadable_subtree_does_not_replace_persisted_index(managed, request):
    server = managed
    revision, snapshot = saved_index(server)
    # CandidateProcess creates this private fixture and inherits the runner's UID.
    directory = server.corpus / "contracts"
    info = directory.lstat()
    assert stat.S_ISDIR(info.st_mode) and info.st_uid == os.geteuid()
    original = stat.S_IMODE(info.st_mode)
    assert "evidence.txt" in os.listdir(directory)
    starts = server.events("rebuild_started")
    try:
        # A known file can still be located, but the folder cannot be enumerated.
        directory.chmod(0o100)
        restricted = stat.S_IMODE(directory.stat().st_mode)
        assert restricted == 0o100 and (directory / "evidence.txt").is_file()
        with pytest.raises(PermissionError):
            os.listdir(directory)
        response = server.http("POST", "/api/v1/index/rebuild", role="admin", json={})
        assert response.status_code == 202
        job = job_done(server, response.json())
        assert server.events("rebuild_started") == starts + 1
    finally:
        directory.chmod(original)
    assert stat.S_IMODE(directory.stat().st_mode) == original and "evidence.txt" in os.listdir(directory)
    check_failed_publication(server, request, revision, snapshot, job, fault="denied_listing",
                             runner_uid=os.geteuid(), original_mode=oct(original), restricted_mode=oct(restricted))


def check_failed_publication(server, request, revision, snapshot, job, **observations):
    assert job["status"] == "failed" and job["result"] is None and job["error"]["code"] == "operation_failed"
    state = server.http("GET", "/api/v1/index").json()
    assert state["status"] == "build_failed" and state["needs_reindex"] and not state["ready"]
    assert state["index_revision"] == revision and state["indexed_file_count"] == 1
    assert server.http("GET", "/health/live", role=None).status_code == 200
    assert server.http("GET", "/health/ready", role=None).status_code == 503
    retrievals = server.events("retrieval_started")
    denied = query(server)
    assert denied.status_code == 503 and denied.json()["error"]["code"] == "index_not_ready"
    assert server.events("retrieval_started") == retrievals
    index = server.state / "index"
    assert all((index / name).read_bytes() == saved for name, saved in snapshot.items())

    loads, builds = server.events("index_load"), server.events("rebuild_started")
    stopped = server.restart()
    assert stopped["pid"] != server.process.pid
    restored = server.http("GET", "/api/v1/index").json()
    assert restored["status"] == "ready_loaded" and restored["index_revision"] == revision
    assert server.events("index_load") == loads + 1 and server.events("rebuild_started") == builds
    assert all((index / name).read_bytes() == saved for name, saved in snapshot.items())
    answer = query(server)
    assert answer.status_code == 200 and answer.json()["index_revision"] == revision
    assert any("Cedar vault" in row["excerpt"] for row in answer.json()["sources"] if not row["synthetic"])
    request.node.user_properties.append(("index_publication", json.dumps({
        **observations,
        "revision": revision, "job_error": job["error"]["code"], "status": state["status"],
        "query_status": denied.status_code, "stop": stopped, "restored_pid": server.process.pid,
        "loads_on_restart": server.events("index_load") - loads, "builds_on_restart": server.events("rebuild_started") - builds,
    })))


def equivalent_corpus_path(corpus):
    try:
        base = Path(os.path.relpath(corpus))
    except ValueError:  # Working and temporary directories on different Windows drives.
        base = corpus
    # Append after relpath, which would otherwise collapse the parent component.
    equivalent = base / "contracts" / ".."
    assert equivalent.resolve() == corpus.resolve()
    return equivalent


def alternate_corpus(corpus, other, filename):
    # The same-name case leaves the relative path, byte count and mtime identical.
    original = corpus / "contracts/evidence.txt"
    data = original.read_bytes()
    assert data.count(b"Cedar vault") == 1
    target = other / filename
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open("xb") as stream:
        stream.write(data.replace(b"Cedar vault", b"Maple vault"))
    info = original.stat()
    os.utime(target, ns=(info.st_atime_ns, info.st_mtime_ns))
    assert target.stat().st_size == info.st_size and target.stat().st_mtime_ns == info.st_mtime_ns
    assert other.resolve() != corpus.resolve()


@pytest.mark.parametrize("filename", ["alternate.txt", "contracts/evidence.txt"])
def test_other_corpus_path_rejects_reload_then_restores_fixture(managed, candidate, tmp_path, request, filename):
    server = managed
    original = server.env["LOCALRAG_DOCS_ROOT"]
    index = server.state / "index"
    initial, snapshot = saved_index(server)
    config = json.loads(snapshot["index.meta.json"])
    assert config["index_revision"] == initial and config["docs_root"] == str(server.corpus.resolve())
    assert config["index_snapshot_sha256"] == fixture_snapshot(index, config)
    other = tmp_path / "corpus-b"
    alternate_corpus(server.corpus, other, filename)
    equivalent = equivalent_corpus_path(server.corpus)
    phases = []

    def restart(root, label, previous, *, reload=False):
        server.env["LOCALRAG_DOCS_ROOT"] = str(root)
        stopped = server.restart()
        assert stopped["pid"] != server.process.pid
        if phases:
            assert stopped["pid"] == phases[-1]["pid"]
        phase = check_corpus_phase(server, candidate, index, root, config, previous, reload=reload,
                                  alternate=filename if label == "B" else None)
        phases.append(dict(phase, stop=stopped, pid=server.process.pid, corpus=label))
        return phase["revision"]

    try:
        restart(equivalent, "A", initial, reload=True)
        assert saved_index(server) == (initial, snapshot)
        second = restart(other, "B", initial)
    finally:
        server.env["LOCALRAG_DOCS_ROOT"] = original
        stopped = server.restart() if server.process is not None else None
    assert stopped is not None
    assert stopped["pid"] == phases[-1]["pid"] and stopped["pid"] != server.process.pid
    restored = check_corpus_phase(server, candidate, index, server.corpus, config, second, reload=False)
    assert restored["revision"] != initial
    phases.append(dict(restored, stop=stopped, pid=server.process.pid, corpus="A"))
    assert len({item["request_id"] for item in candidate.exchanges}) == len(candidate.exchanges) == 6
    request.node.user_properties.append(("corpus_switch", json.dumps({
        "same_name": filename == "contracts/evidence.txt", "relative": not equivalent.is_absolute(),
        "initial_revision": initial, "phases": phases,
    })))


def check_queue_admission(server, candidate, *, expired):
    """Observe exactly two admitted callers, with or without HTTP expiry."""
    def load():
        response = candidate.request("GET", "/metrics", role="admin")
        assert response.status_code == 200
        samples = []
        for field in ("slot_occupied", "queue_depth", "queue_capacity"):
            sample, = [line for line in response.text.splitlines() if line.startswith(f"localrag_query_{field}{{")]
            samples.append(int(sample.rsplit(" ", 1)[1]))
        return tuple(samples)

    samples = {}

    def sample(phase, expected, *, wait=False):
        def matches():
            samples[phase] = load()
            return samples[phase] == expected

        if wait:
            server.wait(matches, timeout=5)
        else:
            assert matches()

    def ask(name, visible=True):
        return candidate.request("POST", "/api/v1/query", probe=name, timeout=25,
                                 json={"question": candidate.question, "include_sources": visible})

    def answered(response, visible):
        assert response.status_code == 200
        body = response.json()
        assert body["request_id"] == response.headers["X-Request-ID"]
        assert body["index_revision"] == revision and body["model"] == candidate.model
        assert body["answer"] == "The fixture operator stores backups in the Cedar vault."
        if visible:
            assert any(row["file"] == "contracts/evidence.txt" and not row["synthetic"]
                       and body["answer"] in row["excerpt"] for row in body["sources"])
        else:
            assert body["sources"] == []

    def events():
        return [row for row in server.read_events(server.event_offset)[before:]
                if row["event"] in {"retrieval_started", "query_started", "query_finished",
                                    "model_started", "rebuild_started"}]

    config = "/api/v1/admin/config"
    original = read_ok(candidate, config, role="admin")
    assert original["default_model"] == candidate.model and "fixture/second:latest" in original["allowed_models"]
    assert original["query_timeout_seconds"] == (2 if expired else 20)
    revision = read_ok(candidate, "/api/v1/index")["index_revision"]
    assert revision
    before = len(server.read_events(server.event_offset))
    sample("idle", (0, 0, 1))
    with ThreadPoolExecutor(max_workers=2) as callers:
        server.marker("hold-query")
        try:
            first = callers.submit(ask, "active")
            server.wait(lambda: any(e["event"] == "query_started" for e in events()), timeout=5)
            sample("active", (1, 0, 1))
            second = callers.submit(ask, "waiting", False)
            sample("full", (1, 1, 1), wait=True)
            if expired:
                for future in (first, second):
                    check_rejection(future.result(timeout=5), 504, "query_timeout")
                sample("expired", (1, 1, 1))
            for i in range(5 if expired else 1):
                check_rejection(ask(f"overflow-{i}"), 429, "queue_full")

            check_busy_writes(candidate)
            live = candidate.request("GET", "/health/live", probe="live", role=None, timeout=1)
            assert live.status_code == 200 and live.json() == {"status": "live"}
            sample("held", (1, 1, 1))
            assert [e["event"] for e in events()] == ["retrieval_started", "query_started"]
            if not expired:
                assert not first.done() and not second.done()
        finally:
            server.marker("hold-query", False)
        if not expired:
            answered(first.result(timeout=5), True)
            answered(second.result(timeout=5), False)

    # Never submit additional questions as a polling mechanism.
    sample("drained", (0, 0, 1), wait=True)
    if expired:
        answered(ask("recovery"), True)
        sample("recovered", (0, 0, 1))
    assert read_ok(candidate, config, role="admin") == original
    assert len({e["request_id"] for e in candidate.exchanges}) == len(candidate.exchanges)
    probes = {e["probe"]: e for e in candidate.exchanges if "probe" in e}
    assert probes["live"]["client_elapsed_ns"] < 1_000_000_000
    if not expired:
        assert probes["waiting"]["queue_wait_ns"] > 0
    workers = ("active", "recovery" if expired else "waiting")
    stages = {"queue_wait_ns", "corpus_filter_ns", "retrieval_ns"}
    for name, row in probes.items():
        assert stages.intersection(row) == (stages if name in workers else set())
    sequence = [(e["pid"], e["event"], e.get("request_id")) for e in events()]
    assert sequence == [(server.process.pid, event, probes[name]["request_id"])
                        for name in workers for event in ("retrieval_started", "query_started", "query_finished")]
    worker_ids = [rid for _, event, rid in sequence if event == "query_started"]
    return {"pid": server.process.pid, "load": samples, "worker_request_ids": worker_ids}


def run_managed_queue(managed, candidate, request, monkeypatch, *, expired):
    try:
        with monkeypatch.context() as config:
            config.setitem(managed.env, "LOCALRAG_METRICS_ENABLED", "1")
            config.setitem(managed.env, "LOCALRAG_QUERY_TIMEOUT_SECONDS", "2" if expired else "20")
            managed.restart()
            result = check_queue_admission(managed, candidate, expired=expired)
    finally:
        if managed.process is not None:
            managed.restart()
    request.node.user_properties.append(("queue_admission", json.dumps(result)))


def test_admitted_waiter_completes_after_429_and_live_probe(managed, candidate, request, monkeypatch):
    run_managed_queue(managed, candidate, request, monkeypatch, expired=False)


def test_running_and_abandoned_waiting_queries_keep_admission(managed, candidate, request, monkeypatch):
    run_managed_queue(managed, candidate, request, monkeypatch, expired=True)


def test_shutdown_drains_a_timed_out_query_before_new_process(managed, request):
    server = managed
    process = server.process
    before = len(server.read_events())

    def trace():
        return [row for row in server.read_events()[before:]
                if row["event"] in {"query_started", "query_finished", "shutdown_started", "shutdown_complete"}]

    def lifecycle():
        return [(row["pid"], row["event"]) for row in trace()]

    held = [(process.pid, "query_started")]
    draining = held + [(process.pid, "shutdown_started")]
    drained = draining + [(process.pid, "query_finished"), (process.pid, "shutdown_complete")]
    with ThreadPoolExecutor(max_workers=1) as control:
        server.marker("hold-query")
        try:
            expired = query(server)
            assert expired.status_code == 504 and expired.json()["error"]["code"] == "query_timeout"
            assert lifecycle() == held
            stop = control.submit(server.stop, release_holds=False)
            server.wait(lambda: lifecycle() == draining, timeout=5)
            assert process.poll() is None and not stop.done()
        finally:
            server.marker("hold-query", False)
        stopped = stop.result(timeout=22)
    assert stopped["pid"] == process.pid and lifecycle() == drained
    server.start()
    pid = server.process.pid
    assert pid != process.pid
    assert query(server).status_code == 200
    assert lifecycle() == drained + [(pid, "query_started"), (pid, "query_finished")]
    request.node.user_properties.append(("query_drain", json.dumps({**stopped, "sequence": trace()})))


def check_admin_jobs(server, candidate):
    path = server.state / "structured.jsonl"
    start = path.read_bytes().rfind(b"\n") + 1
    inventory = server.state / "inventory.json"
    original = json.loads(inventory.read_bytes())
    starts = len(server.read_events())
    jobs = []

    def submit(method, route, kind, expected_status="succeeded", **kwargs):
        response = candidate.request(method, route, role="admin", **kwargs)
        assert response.status_code == 202
        receipt = response.json()
        assert receipt["request_id"] == response.headers["X-Request-ID"] and receipt["kind"] == kind
        first = len(candidate.exchanges)
        job = job_done(server, receipt, candidate=candidate)
        assert job["status"] == expected_status
        jobs.append({**{k: job[k] for k in ("kind", "job_id", "request_id", "status")},
                     "poll_ids": [e["request_id"] for e in candidate.exchanges[first:]]})
        return job

    catalogue = read_ok(candidate, "/api/v1/models")
    model = "fixture/namespace/model:small"
    assert catalogue["default_model"] == candidate.model and candidate.model in original
    assert model not in original and all(row["name"] != model for row in catalogue["models"])
    models = "/api/v1/admin/models/"
    protected = candidate.request("DELETE", models + quote(candidate.model, safe=""), role="admin")
    check_rejection(protected, 409, "operation_conflict", retryable=False)
    assert json.loads(inventory.read_bytes()) == original
    pull = submit("POST", models + "pull", "model_pull", json={"model": model})
    assert pull["result"] == {"model": model} and json.loads(inventory.read_bytes()) == original + [model]
    assert read_ok(candidate, "/api/v1/models") == catalogue
    delete = submit("DELETE", models + quote(model, safe=""), "model_delete")
    assert delete["result"] == {"model": model} and json.loads(inventory.read_bytes()) == original
    assert read_ok(candidate, "/api/v1/models") == catalogue

    index = "/api/v1/index"
    previous = read_ok(candidate, index)["index_revision"]
    assert previous
    server.marker("fail-query")
    try:
        failed = candidate.request("POST", "/api/v1/query", json={"question": candidate.question})
        check_rejection(failed, 500, "internal_error", retryable=False)
    finally:
        server.marker("fail-query", False)
    server.marker("fail-rebuild")
    try:
        rebuild = submit("POST", index + "/rebuild", "index_rebuild", "failed", json={})
        assert rebuild["error"]["code"] == "operation_failed" and rebuild["error"]["retryable"] is True
        state = read_ok(candidate, index)
        assert state["status"] == "build_failed" and state["index_revision"] == previous
        assert not state["ready"] and state["needs_reindex"]
    finally:
        server.marker("fail-rebuild", False)
    recovery = submit("POST", index + "/rebuild", "index_rebuild", json={})
    state = read_ok(candidate, index)
    assert recovery["result"] == state and state["ready"] and not state["needs_reindex"]
    assert state["index_revision"] and state["index_revision"] != previous
    assert candidate.request("GET", "/health/ready", role=None).status_code == 200
    response = candidate.request("POST", "/api/v1/query", json={"question": candidate.question, "model": candidate.model})
    assert response.status_code == 200
    reply = response.json()
    assert reply["request_id"] == response.headers["X-Request-ID"] and reply["model"] == candidate.model
    assert reply["index_revision"] == state["index_revision"]
    assert reply["answer"] == "The fixture operator stores backups in the Cedar vault."
    assert any(not row["synthetic"] and reply["answer"] in row["excerpt"] for row in reply["sources"])
    assert len({job["job_id"] for job in jobs}) == 4
    assert len({e["request_id"] for e in candidate.exchanges}) == len(candidate.exchanges)
    activity = server.read_events()[starts:]
    workers = [e for e in activity if e["event"] in {"model_started", "rebuild_started"}]
    assert [(e["event"], e["pid"], e.get("request_id")) for e in workers] == [
        ("rebuild_started" if job["kind"] == "index_rebuild" else "model_started",
         server.process.pid, job["request_id"]) for job in jobs]
    query_ids = [failed.headers["X-Request-ID"], reply["request_id"]]
    query_events = ("retrieval_started", "query_started", "query_finished")
    assert [(e["event"], e.get("request_id")) for e in activity if e["event"] in query_events] == [
        (name, rid) for rid in query_ids for name in query_events]

    def verified():
        # Completion is published to readers before logging. Ignore only
        # an unfinished final write while waiting for the last event.
        with path.open("rb") as stream:
            stream.seek(start)
            lines = stream.read().splitlines(keepends=True)
        records = [json.loads(line) for line in lines if line.endswith(b"\n")]
        for job in jobs:
            outcome = "success" if job["status"] == "succeeded" else "failure"
            events = [e for e in records if e.get("job_id") == job["job_id"]]
            terminal = [e for e in events if e["event_name"] == "admin_job_completed"]
            if not terminal:
                return False
            event, = terminal
            assert all(e["correlation_id"] == job["request_id"] for e in events)
            assert event["job_kind"] == job["kind"] and event["event_outcome"] == outcome
            assert event.get("error_code") == ("operation_failed" if outcome == "failure" else None)
            assert "result" not in event and "error" not in event and event["duration_ms"] >= 0
            if job["kind"] == "index_rebuild":
                reindex, = [e for e in events if e["event_name"] == "reindex_job_completed"]
                assert reindex["event_outcome"] == outcome
            else:
                call, = [e for e in events if e["event_name"] == "ollama_request_completed"]
                assert call["endpoint"] == "/api/" + job["kind"].removeprefix("model_")
                assert call["model_name"] == model and call["event_outcome"] == "success"
                if job["kind"] == "model_pull":
                    pulled, = [e for e in events if e["event_name"] == "model_pull_completed"]
                    assert pulled["model_name"] == model and pulled["event_outcome"] == "success"
        assert len([e for e in records if e["event_name"] == "admin_job_completed"]) == len(jobs)
        return True

    server.wait(verified)
    logs = "\n".join(p.read_text(encoding="utf-8") for p in [*server.log_paths, path])
    for canary in ["PRIVATE_BACKEND_CANARY", "PRIVATE_BUILD_CANARY", "/private/server/", *server.keys.values()]:
        if canary in logs or canary in failed.text or canary in json.dumps(rebuild):
            pytest.fail("Private data in job scenario", pytrace=False)
    return {"jobs": jobs, "before": previous, "after": state["index_revision"], "query_ids": query_ids}


def test_slash_colon_model_jobs_and_privacy_safe_failure(managed, candidate, request):
    result = check_admin_jobs(managed, candidate)
    request.node.user_properties.append(("admin_jobs", json.dumps(result)))


# The reference is a separate API request. Other direct control requests
# (liveness, draining the worker and waiting for jobs) use fresh lifecycle IDs.
INSTALLED_HTTP = [
    ("reference", "POST", "/api/v1/query", 200),
    ("visible", "POST", "/api/v1/query", 200),
    ("hidden", "POST", "/api/v1/query", 200),
    ("index", "GET", "/api/v1/index", 200),
    ("forbidden", "POST", "pre_dispatch", 403),
    ("unauthorized", "GET", "pre_dispatch", 401),
    ("catalog", "GET", "/api/v1/models", 503),
    ("offline", "GET", "/health/ready", 503),
    ("recovered", "GET", "/api/v1/models", 200),
    ("online", "GET", "/health/ready", 200),
    ("deadline", "POST", "/api/v1/query", 504),
    ("waiter", "POST", "/api/v1/query", 504),
    ("full", "POST", "/api/v1/query", 429),
    ("ready", "GET", "/health/ready", 200),
    ("busy", "POST", "/api/v1/index/rebuild", 409),
    ("protected", "DELETE", "/api/v1/admin/models/{model:path}", 409),
    ("pull", "POST", "/api/v1/admin/models/pull", 202),
    ("pull-poll", "GET", "/api/v1/jobs/{job_id}", 200),
    ("delete", "DELETE", "/api/v1/admin/models/{model:path}", 202),
    ("delete-poll", "GET", "/api/v1/jobs/{job_id}", 200),
]


def installed_http_events(path, offset, private):
    with path.open("rb") as stream:
        stream.seek(offset)
        data = stream.read()
    folded = data.lower()
    if any(secret.encode().lower() in folded for secret in private):
        pytest.fail("A14 server log disclosed a test credential")
    events = []
    for line in data.splitlines(keepends=True):
        if not line.endswith(b"\n"):
            continue
        try:
            row = json.loads(line)
        except ValueError:
            pytest.fail("A14 server log contains invalid JSON", pytrace=False)
        if not isinstance(row, dict) or not isinstance(row.get("correlation_id"), str):
            pytest.fail("A14 server log contains an event without a request ID")
        rid = row["correlation_id"]
        if row.get("event_domain") != "http" or not rid.startswith("installed-"):
            continue
        if row.get("event_name") != "http_request_completed" or type(row.get("http_status_code")) is not int:
            pytest.fail("A14 request has no completed HTTP response")
        if len(events) == len(INSTALLED_HTTP):
            pytest.fail("A14 recorded an extra HTTP request")
        name, method, route, status = INSTALLED_HTTP[len(events)]
        observed = rid, row.get("http_method"), row.get("http_route"), row["http_status_code"]
        if observed != ("installed-" + name, method, route, status):
            # A mismatched route or ID can itself contain private input.
            pytest.fail(f"A14 expected installed-{name} at position {len(events) + 1}")
        events.append(dict(zip(("request_id", "method", "route", "status"), observed)))
    if len(events) != len(INSTALLED_HTTP):
        pytest.fail(f"A14 recorded {len(events)} of {len(INSTALLED_HTTP)} HTTP requests")
    return events


def test_installed_http_events_require_fresh_ordered_responses(tmp_path):
    path = tmp_path / "structured.jsonl"
    records = [dict(event_domain="http", event_name="http_request_completed",
                    correlation_id="installed-" + name, http_method=method,
                    http_route=route, http_status_code=status, extra="PRIVATE_FIELD")
               for name, method, route, status in INSTALLED_HTTP]

    def encode(rows):
        return b"".join(json.dumps(row).encode() + b"\n" for row in rows)

    old = encode(records)
    control = dict(records[0], correlation_id="integration-lifecycle")
    job = dict(records[-2], event_domain="job", event_name="admin_job_completed")
    path.write_bytes(old + encode([control, job, *records]))
    events = installed_http_events(path, len(old), ["PRIVATE_KEY"])
    assert len(events) == len({row["request_id"] for row in events}) == 20
    assert events[0]["request_id"] == "installed-reference"
    assert events[-1]["request_id"] == "installed-delete-poll"
    assert "PRIVATE_FIELD" not in json.dumps(events)
    first, second, *rest = records
    for data in (
        b"", old.rstrip(), encode(records[1:]), encode([*records, first]), encode([second, first, *rest]),
        b"PRIVATE_BROKEN_JSON\n" + old, encode([dict(first, correlation_id=None), second, *rest]),
        encode([first, dict(second, correlation_id=first["correlation_id"]), *rest]),
        encode([dict(first, event_name="http_request_cancelled"), second, *rest]),
        encode([dict(first, http_status_code=503), second, *rest]),
        encode([dict(first, http_method="GET"), second, *rest]),
        encode([dict(first, http_route="/PRIVATE_ROUTE"), second, *rest]),
        encode([dict(first, extra="PRIVATE_KEY"), second, *rest]),
    ):
        path.write_bytes(old + data)
        with pytest.raises(pytest.fail.Exception, match="A14") as failure:
            installed_http_events(path, len(old), ["PRIVATE_KEY"])
        assert "PRIVATE" not in str(failure.value)


def test_installed_cli_talks_to_actual_http_and_imports_no_models(managed, tmp_path, request):
    python = os.environ.get("LOCALRAG_INSTALLED_CLIENT_PYTHON")
    if not python:
        pytest.skip("clean installed client interpreter not supplied")
    server = managed
    key_file = tmp_path / "query.key"
    key_file.write_text(server.keys["query"], encoding="utf-8")
    key_file.chmod(0o600)
    env = {k: v for k, v in os.environ.items()
           if not k.upper().startswith(("LOCALRAG_", "PYTHON")) and not k.upper().endswith("_PROXY")}
    env.update({"LOCALRAG_SERVER": server.url, "LOCALRAG_API_KEY_FILE": str(key_file),
                "LOCALRAG_CLIENT_CONFIG": str(tmp_path / "client.json"), "NO_PROXY": "*",
                "PYTHONNOUSERSITE": "1", "PYTHONDONTWRITEBYTECODE": "1", "PYTHONUTF8": "1"})
    executable = Path(python).with_name("localrag.exe" if os.name == "nt" else "localrag")
    if os.environ.get("LOCALRAG_TEST_INSTALLED_CLI"):
        assert executable.samefile(os.environ["LOCALRAG_TEST_INSTALLED_CLI"])
    rejected_key = "invalid-key-for-installed-client-test"
    private = [*server.keys.values(), rejected_key]
    private += [hashlib.sha256(key.encode()).hexdigest() for key in private]
    path = server.state / "structured.jsonl"
    offset = path.stat().st_size
    exits = {}

    def cli(name, args, code=0):
        rid = "installed-" + name
        assert rid not in exits
        result = subprocess.run([executable, *args, "--request-id", rid, "--json"],
                                env=env, cwd=tmp_path, encoding="utf-8",
                                capture_output=True, timeout=20)
        disclosed = any(key in result.stderr or key in result.stdout for key in private)
        assert not disclosed, "CLI exposed a test credential"
        assert result.returncode == code and not result.stderr
        exits[rid] = result.returncode
        reply = json.loads(result.stdout)
        if code:
            assert reply["error"]["request_id"] == rid
        return reply

    model = "fixture/qa-model:latest"
    policy = {"model": model, "role": "engineer", "role_style": "concise", "answer_language": "en"}
    question = "Where must the fixture operator store backups?"
    retrievals = server.events("retrieval_started")
    initial_starts = server.events("query_started")

    def check_counts(n):
        assert server.events("retrieval_started") == retrievals + n
        assert server.events("query_started") == initial_starts + n

    expected = server.http("POST", "/api/v1/query", request_id="installed-reference",
                           json={"question": question, **policy})
    assert expected.status_code == 200
    reference = expected.json()
    assert reference["request_id"] == expected.headers["X-Request-ID"] == "installed-reference"
    assert {k: reference[k] for k in policy} == policy
    assert reference["index_revision"]
    assert reference["answer"] == "The fixture operator stores backups in the Cedar vault."
    assert any(s["file"] == "contracts/evidence.txt" and not s["synthetic"]
               and reference["answer"] in s["excerpt"] for s in reference["sources"])
    check_counts(1)
    ask = ["ask", question, "--model", model,
           "--role", "engineer", "--role-style", "concise", "--language", "en"]
    answer = cli("visible", ask)
    assert answer["request_id"] == "installed-visible"
    for field in ("answer", "sources", "index_revision", *policy):
        assert answer[field] == reference[field]
    check_counts(2)
    hidden = cli("hidden", ask + ["--no-sources"])
    assert hidden["request_id"] == "installed-hidden" and hidden["sources"] == []
    assert "contracts/evidence.txt" not in json.dumps(hidden)
    for field in ("answer", "index_revision", *policy):
        assert hidden[field] == answer[field]
    for reply in (reference, answer, hidden):
        assert type(reply["duration_ms"]) is int and reply["duration_ms"] >= 0
    check_counts(3)
    index = cli("index", ["index", "status"])
    assert index["ready"] and index["index_revision"] == answer["index_revision"]
    assert cli("forbidden", ["index", "rebuild"], 3)["error"]["code"] == "forbidden"
    key_file.write_text(rejected_key, encoding="utf-8")
    assert cli("unauthorized", ["index", "status"], 3)["error"]["code"] == "unauthorized"
    key_file.write_text(server.keys["query"], encoding="utf-8")
    # Force the inventory refresh through the protected route. The separate
    # monitor test exercises recovery without an explicit refresh.
    server.marker("dependency-down")
    try:
        catalog = cli("catalog", ["models", "list"], 5)["error"]
        assert catalog["code"] == "dependency_unavailable"
        offline = cli("offline", ["status"], 5)["error"]
        assert offline["code"] == "not_ready" and offline["retryable"] is True
        assert server.http("GET", "/health/live", role=None).status_code == 200
    finally:
        server.marker("dependency-down", False)
    models = cli("recovered", ["models", "list"])["models"]
    assert any(row["name"] == model and row["available"] for row in models)
    assert cli("online", ["status"]) == {"status": "ready"}
    starts = server.events("query_started")
    server.marker("hold-query")
    try:
        for name in ("deadline", "waiter"):
            failure = cli(name, ask + ["--timeout", "10"], 5)["error"]
            assert failure["code"] == "query_timeout" and failure["retryable"] is True
        full = cli("full", ask, 5)["error"]
        assert full["code"] == "queue_full" and full["retryable"] is True
        assert cli("ready", ["status"]) == {"status": "ready"}
        assert server.events("query_started") == starts + 1
        # A timed-out caller leaves the held worker in place. The same 409
        # code also protects the active model, but only the busy slot clears.
        key_file.write_text(server.keys["admin"], encoding="utf-8")
        busy = cli("busy", ["index", "rebuild"], 4)["error"]
        assert busy["code"] == "operation_conflict" and busy["retryable"] is True
    finally:
        server.marker("hold-query", False)
    # A timed-out synchronous call can still hold the admin gate until it drains.
    server.wait(lambda: query(server).status_code == 200)
    assert server.events("query_started") == starts + 2
    protected = cli("protected", ["models", "delete", model], 4)["error"]
    assert protected["code"] == "operation_conflict" and protected["retryable"] is False
    disposable = "fixture/installed:small"
    for action in ("pull", "delete"):
        submission = f"installed-{action}"
        job = cli(action, ["models", action, disposable])
        assert job["request_id"] == submission and job["kind"] == f"model_{action}"
        terminal = job_done(server, job)
        assert terminal["status"] == "succeeded" and terminal["result"] == {"model": disposable}
        assert terminal["request_id"] == submission
        # A fresh poll uses its own HTTP request ID. The stored job must
        # still identify the submission, including the original timestamp.
        polled = cli(action + "-poll", ["jobs", "get", job["job_id"]])
        assert polled == terminal
        assert polled["created_at"] == job["created_at"]
    probe = ("import localrag.cli,sys,importlib.metadata\n"
             "assert importlib.metadata.requires('localrag') is None\n"
             "assert not any(n in sys.modules for n in ('torch','gradio','sentence_transformers','main','app'))")
    check = subprocess.run([python, "-I", "-c", probe], cwd=tmp_path, env=env, capture_output=True, timeout=20)
    assert check.returncode == 0

    def fingerprint(value):
        encoded = json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)
        return hashlib.sha256(encoded.encode()).hexdigest()

    events = installed_http_events(path, offset, private)
    assert list(exits) == [event["request_id"] for event in events[1:]]
    for event in events[1:]:
        event["cli_exit"] = exits[event["request_id"]]
    queries = [{"request_id": reply["request_id"], "source_count": len(reply["sources"]),
                "answer_sha256": fingerprint(reply["answer"]), "sources_sha256": fingerprint(reply["sources"]),
                "index_revision_sha256": fingerprint(reply["index_revision"])}
               for reply in (reference, answer, hidden)]
    request.node.user_properties.append(("installed_cli_http", json.dumps({"http": events, "queries": queries})))


def test_access_logs_never_disclose_url_credentials_or_private_payload(managed, request):
    server = managed
    path = server.state / "structured.jsonl"
    offset = path.read_bytes().rfind(b"\n") + 1
    access_path = server.log_paths[-1]
    access_offset = access_path.stat().st_size
    ids = []

    def check(method, route, expected, **kwargs):
        response = server.http(method, route, **kwargs)
        assert response.status_code == expected
        ids.append(response.headers["X-Request-ID"])

    check("GET", "/api/v1/index", 401, role=None, params={"api_key": server.keys["query"]})
    check("GET", "/api/v1/admin/config", 403)
    job_url = "/api/v1/jobs/PRIVATE_LOG_PATH_CANARY"
    check("GET", job_url, 403)
    check("GET", job_url, 404, role="admin")
    check("POST", "/api/v1/query", 413, json={"question": "PRIVATE_LOG_QUESTION_CANARY" * 3000})
    check("POST", "/api/v1/query", 422, json={"question": "PRIVATE_LOG_QUESTION_CANARY", "top_k": 99})
    with path.open("rb") as stream:
        stream.seek(offset)
        records = [json.loads(line) for line in stream if line.endswith(b"\n")]
    events = [e for e in records if e["event_name"] == "http_request_completed"]
    assert len(set(ids)) == 6 and [e["correlation_id"] for e in events] == ids
    request.node.user_properties.append(("access_log_ids", json.dumps(ids)))
    logs = "\n".join(p.read_text(encoding="utf-8") for p in [*server.log_paths, path])
    for canary in ["PRIVATE_LOG_QUESTION_CANARY", "PRIVATE_LOG_PATH_CANARY", *server.keys.values()]:
        disclosed = canary in logs
        assert not disclosed, "Server log disclosed private input"
    expected = [
        ("GET", "pre_dispatch", 401), ("GET", "pre_dispatch", 403), ("GET", "pre_dispatch", 403),
        ("GET", "/api/v1/jobs/{job_id}", 404), ("POST", "pre_dispatch", 413), ("POST", "/api/v1/query", 422),
    ]
    assert [(e["http_method"], e["http_route"], e["http_status_code"]) for e in events] == expected
    with access_path.open("rb") as stream:
        stream.seek(access_offset)
        lines = stream.read().decode("utf-8").splitlines()
    # An empty access log or evidence from a previous request must not pass.
    actual = [line.split(' - "', 1)[1].split()[:4] for line in lines if ' - "' in line and ' HTTP/' in line]
    assert actual == [[method, route, 'HTTP/1.1"', str(status)] for method, route, status in expected]


def test_managed_http_reports_redirect_without_following_it(process_double, monkeypatch):
    from requests import Response
    from requests.adapters import HTTPAdapter

    calls = []

    def send(adapter, request, **kwargs):
        calls.append(request.path_url)
        result = Response()
        result.request = request
        result.url = request.url
        result.status_code = 302 if len(calls) == 1 else 200
        result.headers["Location"] = "/fallback"
        result.headers["X-Request-ID"] = request.headers["X-Request-ID"]
        result._content = b""
        return result

    monkeypatch.setattr(HTTPAdapter, "send", send)
    process_double.url = "http://fixture.invalid"
    reply = process_double.http("GET", "/health/ready", role=None)
    assert reply.status_code == 302 and calls == ["/health/ready"]


def check_ui_answer(fragment, role):
    from scripts.web_response import parse_web_response

    answer, contexts = parse_web_response(fragment)
    assert answer == "The fixture operator stores backups in the Cedar vault."
    blocks = [block.splitlines() for block in contexts]
    extracted = "[contracts/evidence.txt | lines 1-3]"
    assert all(lines[0] in {extracted, "[contracts/evidence.txt | filename metadata]"} for lines in blocks)
    assert any(lines[0] == extracted and answer in lines[1:] for lines in blocks)
    for mark in ("debug-card", "Debug metadata"):
        assert (mark in fragment) == (role == "admin")


def test_ui_answer_requires_the_answer_and_its_relative_source_separately():
    from scripts.web_response import WebResponseError

    policy = "The fixture operator stores backups in the Cedar vault."
    answer = f'<textarea id="answer">{policy}</textarea>'
    source = f"<pre>[contracts/evidence.txt | lines 1-3]\n{policy}</pre>"
    check_ui_answer(answer + source, "query")
    with pytest.raises(WebResponseError):
        check_ui_answer('<textarea id="answer"></textarea>' + source, "query")
    with pytest.raises(AssertionError):
        check_ui_answer(answer + source.replace("contracts/", "/private/contracts/"), "query")
    with pytest.raises(AssertionError):
        check_ui_answer(answer + source + "<pre>[/private/other.txt]\nUnexpected</pre>", "query")
    with pytest.raises(AssertionError):
        check_ui_answer(answer + source + '<details class="debug-card"></details>', "query")


def check_ui_access(server, *, mode, ui, docs, metrics):
    profile = json.loads((server.state / "profile.json").read_bytes())
    auditor, = profile["custom_roles"]
    private = (profile["qa_sentinel"], auditor["prompt"], auditor["description"],
               str(server.corpus), server.corpus.as_posix(), "server-profile-data")
    statuses = {}
    events = ("retrieval_started", "query_started")
    before = {name: server.events(name) for name in events}
    activity = {name: [] for name in events}

    def check(method, path, enabled, *, query_allowed=False, **kwargs):
        ok = 200 if enabled else 404
        replies = {}
        codes = statuses[f"{method} {path}"] = []
        for role, expected in ((None, 401), ("query", ok if query_allowed else 403), ("admin", ok)):
            response = server.http(method, path, role=role, **kwargs)
            codes.append(response.status_code)
            assert response.status_code == expected, (mode, method, path, role, codes)
            body = response.text
            if any(value in body for value in private):
                pytest.fail(f"Private profile or corpus data in {method} {path}")
            assert "localrag_session_id" not in response.cookies
            if query_allowed:
                # Attribute each event to its POST, including rejected requests.
                for name in events:
                    current = server.events(name)
                    activity[name].append(current - before[name])
                    assert current - before[name] == int(expected == 200), (name, role)
                    before[name] = current
            if expected != 200:
                error = response.json()["error"]
                assert error["code"] == {401: "unauthorized", 403: "forbidden", 404: "not_found"}[expected]
                assert error["request_id"] == response.headers["X-Request-ID"]
            else:
                replies[role] = response
        return replies

    config = server.http("GET", "/api/v1/admin/config", role="admin")
    assert config.status_code == 200
    assert config.json()["mode"] == mode and config.json()["ui_enabled"] is ui
    inventories = server.events("inventory_request_online")
    page = check("GET", "/", ui)
    switch = check("POST", "/api/lang_switch", ui, data={"lang": "ru"})
    language = check("POST", "/api/lang?lang=ru", ui)
    if ui:
        for response in (page["admin"], switch["admin"]):
            assert 'hx-post="/api/ask"' in response.text and 'name="model"' in response.text
            assert "js/main.js" not in response.text and "/api/models" not in response.text
            assert f'value="{auditor["id"]}"' in response.text and auditor["name"] in response.text
            assert "no-store" in response.headers["Cache-Control"]
        assert 'lang="ru"' in switch["admin"].text
        assert language["admin"].json() == {"ok": True, "lang": "ru"}
        assert language["admin"].cookies.get("lang") == "ru"
    for asset in ("/static/server.css", "/app-static/style.css"):
        replies = check("GET", asset, ui)
        if ui:
            css = replies["admin"]
            assert css.headers["Content-Type"].split(";")[0] == "text/css" and css.content.strip()
    for path in ("/api/status", "/api/models", "/api/history", "/api/profile/custom-roles",
                 "/api/profile/custom-roles/export", "/api/meta", "/api/health", "/api/fs/dirs"):
        check("GET", path, False)
    check("POST", "/api/runtime-config", False, json={})
    check("POST", "/api/profile/custom-roles", False, json={})
    for path in ("/docs", "/docs/oauth2-redirect", "/openapi.json", "/redoc"):
        check("GET", path, docs)
    check("GET", "/metrics", metrics)
    assert server.events("inventory_request_online") == inventories
    assert {name: server.events(name) for name in events} == before

    form = {"question": "Where must the fixture operator store backups?", "role": auditor["id"],
            "model": "fixture/qa-model:latest", "topk": "8", "debug_mode": "1"}
    answers = check("POST", "/api/ask", ui, query_allowed=True, data=form)
    for role, html in answers.items():
        assert "no-store" in html.headers["Cache-Control"]
        check_ui_answer(html.text, role)
    return {"pid": server.process.pid, "mode": mode, "ui_enabled": ui, "docs": docs, "metrics": metrics,
            "statuses": statuses, "events": activity}


def test_optional_ui_is_an_allowlist_and_api_only_ignores_ui_flag(managed, request):
    server = managed
    original = server.env.copy()
    phases = []
    try:
        # Keep docs and metrics different for one phase to catch coupled flags.
        for mode, ui_flag, docs, metrics in (
            ("server", True, False, False),
            ("server", False, True, False),
            ("api-only", True, True, True),
        ):
            server.env.update(LOCALRAG_MODE=mode, LOCALRAG_UI_ENABLED=str(int(ui_flag)),
                              LOCALRAG_DOCS_ENABLED=str(int(docs)), LOCALRAG_METRICS_ENABLED=str(int(metrics)))
            pid = server.process.pid
            stopped = server.restart()
            assert stopped["pid"] == pid and server.process.pid != pid
            result = check_ui_access(server, mode=mode, ui=ui_flag and mode == "server", docs=docs, metrics=metrics)
            phases.append({"previous": stopped, "ui_requested": ui_flag, **result})
    finally:
        server.env = original
        restored = server.restart() if server.process is not None else None
    assert restored and restored["pid"] == phases[-1]["pid"] and restored["pid"] != server.process.pid
    request.node.user_properties.append(("ui_access", json.dumps({
        "role_order": ["anonymous", "query", "admin"], "phases": phases,
        "final_stop": restored, "restored_pid": server.process.pid,
    })))


def test_inventory_failure_and_recovery_reaches_public_readiness(managed, request):
    server = managed
    path = server.state / "events.jsonl"
    # Count completed records only. A concurrent write may be partially visible.
    with path.open("rb") as stream:
        offset = stream.read().rfind(b"\n") + 1

    def readiness(expected):
        response = server.http("GET", "/health/ready", role=None, timeout=2)
        assert response.status_code in (200, 503)
        assert response.json() == {"status": "ready" if response.status_code == 200 else "not_ready"}
        return response.status_code == expected

    assert readiness(200)
    server.marker("dependency-down")
    try:
        server.wait(lambda: readiness(503), timeout=20)
        live = server.http("GET", "/health/live", role=None, timeout=2)
        assert live.status_code == 200 and live.json() == {"status": "live"}
        for response in (server.http("GET", "/api/v1/models"), query(server)):
            assert response.status_code == 503
            assert response.json()["error"]["code"] == "dependency_unavailable"
    finally:
        server.marker("dependency-down", False)
    server.wait(lambda: readiness(200), timeout=20)

    # A successful monitor sample may race the creation of the failure marker.
    # Only the two authenticated controls should have initiated foreground I/O.
    with path.open("rb") as stream:
        stream.seek(offset)
        records = [json.loads(line) for line in stream if line.endswith(b"\n")]
    calls = [r for r in records if r["event"].startswith("inventory_")]
    if calls and calls[0]["event"] == "inventory_monitor_online":
        calls.pop(0)
    assert [r["event"] for r in calls] == [
        "inventory_monitor_offline", "inventory_request_offline",
        "inventory_request_offline", "inventory_monitor_online",
    ]
    elapsed = calls[-1]["at"] - calls[0]["at"]
    request.node.user_properties.append(("inventory_monitor_interval_seconds", elapsed))
    # Allow for timer granularity and scheduling on the target host.
    assert 14.9 <= elapsed <= 20


def test_secret_rotation_uses_new_process_and_rejects_old_key(managed, request):
    server = managed
    original = dict(server.keys)
    replacement = {role: secrets.token_urlsafe(32) for role in original}
    private = [*original.values(), *replacement.values()]
    private += [hashlib.sha256(key.encode()).hexdigest() for key in private]
    private += [item["id"] for item in json.loads(server.secret.read_bytes())["keys"]]
    path = server.state / "structured.jsonl"
    with path.open("rb") as stream:
        offset = stream.read().rfind(b"\n") + 1
    expected = {}
    index = "/api/v1/index"
    config = "/api/v1/admin/config"

    def check_private(text):
        # Do not let pytest include a sensitive value in assertion diagnostics.
        folded = text.lower()
        if any(value.lower() in folded for value in private):
            pytest.fail("Rotation disclosed fixture credentials")

    def check(role, endpoint, status, *, digest=False):
        # Only disposable keys from this managed process are used as canaries.
        key = server.keys[role]
        value = hashlib.sha256(key.encode()).hexdigest() if digest else key
        response = server.http("GET", endpoint, role=role, request_id="trace-" + value)
        check_private(response.text + str(dict(response.headers)))
        assert response.status_code == status
        public = response.headers["X-Request-ID"]
        assert public and public not in expected
        if status != 200:
            assert response.json()["error"]["request_id"] == public
        expected[public] = (status, endpoint if status == 200 else "pre_dispatch")

    pid = server.process.pid
    check("query", index, 200)
    check("admin", config, 200, digest=True)
    try:
        server.keys = replacement
        server.write_secret()
        # Replacing the file alone must leave the running process unchanged.
        check("query", index, 401)
        check("admin", config, 401)
        server.keys = original
        check("query", index, 200)
        check("admin", config, 200)
        stopped = server.restart()
        assert stopped["pid"] == pid and server.process.pid != pid
        next_pid = server.process.pid
        check("query", index, 401)
        check("admin", index, 401)
        check("admin", config, 401, digest=True)
        server.keys = replacement
        check("query", index, 200)
        check("query", config, 403, digest=True)
        check("admin", config, 200)
        check("admin", index, 200)
    finally:
        server.keys = original
        server.write_secret()
        if server.process is not None:
            server.restart()
    check("query", index, 200)
    check("admin", config, 200)
    for log in server.log_paths:
        check_private(log.read_text(encoding="utf-8"))
    with path.open("rb") as stream:
        stream.seek(offset)
        lines = stream.read().splitlines(keepends=True)
    check_private(b"".join(lines).decode("utf-8", errors="replace"))
    records = [json.loads(line) for line in lines if line.endswith(b"\n")]
    outcomes = [(e["correlation_id"], (e["http_status_code"], e["http_route"])) for e in records
                if e["event_name"] == "http_request_completed" and e["correlation_id"] in expected]
    assert outcomes == list(expected.items())
    request.node.user_properties.append(("secret_rotation", json.dumps({
        **stopped, "next_pid": next_pid, "restored_pid": server.process.pid,
        "http_statuses": [status for status, _ in expected.values()], "events": len(outcomes),
    })))


def test_real_socket_disconnect_cannot_open_second_inference_slot(managed, request):
    server = managed
    count = server.events("query_started")
    path = server.state / "structured.jsonl"
    offset = path.stat().st_size
    body = json.dumps({"question": "Where must the fixture operator store backups?"})
    wire = (f"POST /api/v1/query HTTP/1.1\r\nHost: 127.0.0.1\r\nAuthorization: Bearer {server.keys['query']}\r\n"
            f"X-Request-ID: socket-probe\r\nContent-Type: application/json\r\nContent-Length: {len(body)}\r\n\r\n{body}").encode()
    server.marker("hold-query")
    try:
        with socket.create_connection(("127.0.0.1", server.port), timeout=3) as client:
            client.sendall(wire)
            server.wait(lambda: server.events("query_started") == count + 1)
        # The socket is closed, but this host may leave its ASGI task running.
        assert query(server).status_code == 504
        assert query(server).status_code == 429
        assert server.events("query_started") == count + 1
        assert server.http("POST", "/api/v1/index/rebuild", role="admin", json={}).status_code == 409
    finally:
        server.marker("hold-query", False)
    server.wait(lambda: query(server).status_code == 200)
    assert server.events("query_started") == count + 2
    with path.open("rb") as stream:
        stream.seek(offset)
        records = [json.loads(line) for line in stream if line.endswith(b"\n")]
    event, = [e for e in records if e["event_domain"] == "http" and e["correlation_id"] == "socket-probe"]
    assert event["http_route"] == "/api/v1/query"
    if event["event_name"] == "http_request_cancelled":
        assert event["event_outcome"] == "skipped" and "http_status_code" not in event
        outcome = "task_cancelled"
    else:
        assert event["event_name"] == "http_request_completed" and event["http_status_code"] == 504
        outcome = "task_reached_deadline"
    request.node.user_properties.append(("socket_probe", outcome))


def test_poisoned_external_metadata_never_enters_answer_or_context(managed, request):
    server = managed
    try:
        server.env["LOCALRAG_QA_POISON"] = "1"
        server.restart()
        injections = server.events("external_sources_injected")
        rebuilt = server.http("POST", "/api/v1/index/rebuild", role="admin", json={})
        job = job_done(server, rebuilt.json())
        assert job["status"] == "succeeded" and job["result"]["indexed_file_count"] == 1
        assert server.events("external_sources_injected") == injections + 1
        revision = job["result"]["index_revision"]
        store = server.state / "index/index.pkl"
        snapshot = store.read_bytes()
        assert b"EXTERNAL_SOURCE_CANARY" not in snapshot
        loads, builds = server.events("index_load"), server.events("rebuild_started")
        for reload_index in (False, True):
            if reload_index:
                server.restart()
                assert server.events("index_load") == loads + 1 and server.events("rebuild_started") == builds
                assert store.read_bytes() == snapshot
            state = server.http("GET", "/api/v1/index").json()
            assert state["ready"] and state["indexed_file_count"] == 1 and state["index_revision"] == revision
            if reload_index:
                assert state["status"] == "ready_loaded"
            response = query(server)
            assert response.status_code == 200 and response.json()["index_revision"] == revision
            assert "EXTERNAL_SOURCE_CANARY" not in response.text
            assert {source["file"] for source in response.json()["sources"]} == {"contracts/evidence.txt"}
            extracted = [s for s in response.json()["sources"] if not s["synthetic"]]
            assert extracted and extracted[0]["page"] is None
            assert (extracted[0]["line_start"], extracted[0]["line_end"]) == (1, 3)
        request.node.user_properties.append(("index_membership", json.dumps({
            "revision": revision, "indexed_file_count": state["indexed_file_count"],
            "loads_after_build": server.events("index_load") - loads,
            "rebuilds_after_build": server.events("rebuild_started") - builds,
        })))
    finally:
        server.env.pop("LOCALRAG_QA_POISON", None)
        server.restart()
        rebuilt = server.http("POST", "/api/v1/index/rebuild", role="admin", json={})
        assert job_done(server, rebuilt.json())["status"] == "succeeded"
