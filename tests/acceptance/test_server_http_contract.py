"""Black-box API acceptance. Run only against the documented disposable fixture.

The fixture must serve real candidate routes, use fixture/qa-model:latest, and
index contracts/evidence.txt containing "The fixture operator stores backups in
the Cedar vault.". Inference/embeddings may be deterministic substitutes; those
checks are never evidence of live Ollama quality or deployment.
"""

import json
import math
from pathlib import PurePosixPath, PureWindowsPath
from urllib.parse import quote

import pytest


@pytest.mark.parametrize("fault", ["missing", "stale", "duplicate", "key", "digest"])
def test_contract_client_only_records_matching_public_responses(monkeypatch, fault):
    import hashlib
    from requests import Response
    from requests.adapters import HTTPAdapter
    from managed import ContractClient

    keys = {"query": "private-query-key", "admin": "private-admin-key"}
    client = ContractClient("http://fixture.invalid", keys)
    sent = []

    def send(adapter, request, **kwargs):
        result = Response()
        result.request = request
        result.status_code = 200
        result._content = b"{}"
        rid = request.headers["X-Request-ID"]
        result.headers["X-Request-ID"] = rid
        sent.append(rid)
        if len(sent) == 2:
            if fault == "missing":
                del result.headers["X-Request-ID"]
            elif fault == "stale":
                result.headers["X-Request-ID"] = sent[0]
            elif fault == "duplicate":
                result.headers["X-Request-ID"] = rid + ", " + rid
            elif fault == "key":
                result._content = keys["admin"].encode()
            else:
                result.headers["X-Test"] = hashlib.sha256(keys["query"].encode()).hexdigest().upper()
        return result

    monkeypatch.setattr(HTTPAdapter, "send", send)
    client.request("GET", "/private-test-url", key_transport="query")
    with pytest.raises(AssertionError, match="^Response ") as error:
        client.request("GET", "/private-test-url")
    assert len(set(sent)) == len(sent) == 2
    assert client.exchanges == [{"request_id": sent[0], "method": "GET", "status": 200}]
    assert "private" not in str(error.value)


def test_contract_client_checks_only_fresh_matching_http_events(tmp_path):
    from managed import ContractClient

    path = tmp_path / "structured.jsonl"
    client = ContractClient("http://fixture.invalid", {"query": "private-query-key"}, path)
    event = dict(event_domain="http", event_name="http_request_completed", correlation_id="contract-1",
                 http_method="GET", http_status_code=401)

    def line(**changes):
        return (json.dumps({**event, **changes}) + "\n").encode()

    old = line()
    path.write_bytes(old + line(event_domain="job") + line())
    client._check_log(len(old), "contract-1", "GET", 401)
    for data in (b"", old.rstrip(), old + old, line(event_domain="job"), line(correlation_id="contract-2"),
                 line(event_name="http_request_cancelled"), line(http_method="POST"), line(http_status_code=403),
                 line(message="private-query-key")):
        path.write_bytes(old + data)
        with pytest.raises(AssertionError, match="Expected one new|disclosed a fixture") as failure:
            client._check_log(len(old), "contract-1", "GET", 401)
        assert "private" not in str(failure.value)
    for data in (b"private-invalid-json\n", b"[]\n"):
        path.write_bytes(old + data)
        with pytest.raises(AssertionError, match="Invalid structured log entry"):
            client._check_log(len(old), "contract-1", "GET", 401)


def test_contract_client_can_start_during_another_log_write(tmp_path):
    from managed import ContractClient

    path = tmp_path / "structured.jsonl"
    client = ContractClient("http://fixture.invalid", {}, path)
    event = dict(event_domain="http", event_name="http_request_completed", correlation_id="probe",
                 http_method="GET", http_status_code=200)
    line = (json.dumps(event) + "\n").encode()
    # A previous HTTP event straddles the instant the next caller takes its offset.
    path.write_bytes(line + line)
    client._check_log(len(line) // 2, "probe", "GET", 200)
    with pytest.raises(AssertionError, match="Expected one new"):
        client._check_log(len(line) + 1, "probe", "GET", 200)
    path.write_bytes(line + b"bad record\n" + line)
    with pytest.raises(AssertionError, match="Invalid structured"):
        client._check_log(len(line) // 2, "probe", "GET", 200)
    path.write_bytes(b'{"detail":"PRIVATE_KEY"}\n' + line)
    private = ContractClient("http://fixture.invalid", {"query": "PRIVATE_KEY"}, path)
    with pytest.raises(AssertionError, match="disclosed a fixture"):
        private._check_log(2, "probe", "GET", 200)


def test_load_probe_records_only_measurements_for_the_matching_route(tmp_path, monkeypatch):
    from managed import ContractClient
    from requests import Response
    from requests.adapters import HTTPAdapter

    log = tmp_path / "structured.jsonl"
    log.touch()
    client = ContractClient("http://fixture.invalid", {}, log)
    timings = dict(duration_ms=14, queue_wait_ns=0, corpus_filter_ns=23, retrieval_ns=456)
    event = dict(event_domain="http", event_name="http_request_completed", http_status_code=200,
                 http_method="POST", http_route="/api/v1/query", other="PRIVATE_LOG", **timings)

    def send(adapter, request, **kwargs):
        response = Response()
        response.status_code = 200
        response.headers["X-Request-ID"] = rid = request.headers["X-Request-ID"]
        response._content = b"PRIVATE_BODY"
        with log.open("ab") as stream:
            stream.write(json.dumps(dict(event, correlation_id=rid)).encode() + b"\n")
        return response

    monkeypatch.setattr(HTTPAdapter, "send", send)
    response = client.request("POST", "/api/v1/query", role=None, probe="active")
    row, = client.exchanges
    assert row["client_elapsed_ns"] >= 0
    assert row == dict(probe="active", method="POST", status=200, request_id=response.headers["X-Request-ID"],
                       client_elapsed_ns=row["client_elapsed_ns"], **timings)
    for field, invalid in (("http_route", "/PRIVATE_ROUTE"), ("duration_ms", None),
                           ("queue_wait_ns", True), ("corpus_filter_ns", -1), ("retrieval_ns", "PRIVATE")):
        with monkeypatch.context() as patch:
            patch.setitem(event, field, invalid)
            with pytest.raises(AssertionError, match="load probe") as error:
                client.request("POST", "/api/v1/query", role=None, probe="waiting")
            assert "PRIVATE" not in str(error.value)
    assert client.exchanges == [row]


def assert_error(response, status, code=None):
    assert response.status_code == status
    assert response.headers["content-type"].startswith("application/json")
    body = response.json()
    assert set(body) == {"error"}
    error = body["error"]
    assert set(error) == {"code", "message", "request_id", "retryable"}
    assert isinstance(error["message"], str) and error["message"]
    assert isinstance(error["retryable"], bool)
    assert error["request_id"] == response.headers["X-Request-ID"]
    if code:
        assert error["code"] == code


@pytest.mark.parametrize(
    "path", ["/api/v1/index", "/api/v1/models", "/api/v1/roles", "/api/v1/admin/config"]
)
def test_missing_key_is_401(candidate, path):
    response = candidate.request("GET", path, role=None)
    assert_error(response, 401, "unauthorized")
    assert response.headers["WWW-Authenticate"].lower() == "bearer"
    assert response.headers["Cache-Control"] == "no-store"


@pytest.mark.parametrize("authorization", ["Bearer invalid-fixture-key", "Basic invalid", "Bearer"])
def test_invalid_authorization_is_401(candidate, authorization):
    response = candidate.request(
        "GET", "/api/v1/index", role=None, headers={"Authorization": authorization}
    )
    assert_error(response, 401, "unauthorized")


@pytest.mark.parametrize("transport", ["query", "cookie"])
def test_valid_key_in_query_string_or_cookie_does_not_authenticate(candidate, transport):
    response = candidate.request(
        "GET", "/api/v1/index", key_transport=transport,
    )
    assert_error(response, 401, "unauthorized")


@pytest.mark.parametrize(
    "method,path,payload",
    [
        ("GET", "/api/v1/admin/config", None),
        ("PATCH", "/api/v1/admin/config", {"default_model": "fixture/other:latest"}),
        ("POST", "/api/v1/index/rebuild", {}),
        ("GET", "/api/v1/jobs/nonexistent-fixture-job", None),
        ("POST", "/api/v1/admin/models/pull", {"model": "fixture/other:latest"}),
        ("DELETE", "/api/v1/admin/models/fixture%2Fother%3Alatest", None),
    ],
)
def test_query_key_cannot_administer(candidate, method, path, payload):
    assert_error(candidate.request(method, path, json=payload), 403)


@pytest.mark.parametrize(
    "method,path,payload",
    [
        ("POST", "/api/reindex", {}),
        ("POST", "/api/docs-path", {"docs_path": "../outside-corpus"}),
        ("POST", "/api/embedding-model", {"embedding_model": "fixture/embedding"}),
        ("POST", "/api/runtime-config", {"docs_path": "../outside-corpus"}),
        ("GET", "/api/fs/dirs?path=..", None),
        ("POST", "/api/models/pull", {"model": "fixture/other:latest"}),
        ("POST", "/api/models/delete", {"model": "fixture/other:latest"}),
        ("POST", "/api/embedding-models/pull", {"embedding_model": "fixture/embedding"}),
        ("POST", "/api/profile/custom-roles", {"custom_roles": []}),
    ],
)
def test_legacy_admin_routes_cannot_bypass_server_policy(candidate, method, path, payload):
    for role in ("query", "admin"):
        response = candidate.request(method, path, role=role, json=payload)
        assert response.status_code in (403, 404)


@pytest.mark.parametrize(
    "path", ["/", "/docs", "/redoc", "/openapi.json", "/metrics", "/api/meta", "/api/health"]
)
def test_server_default_disables_sensitive_legacy_surfaces(candidate, path):
    response = candidate.request("GET", path, role="admin")
    assert response.status_code == 404


@pytest.mark.parametrize(
    "payload",
    [
        {},
        {"question": " "},
        {"question": "private-validation-canary", "top_k": 0},
        {"question": "private-validation-canary", "top_k": 51},
        {"question": "private-validation-canary", "role": "nonexistent-fixture-role"},
        {"question": "private-validation-canary", "answer_language": "xx"},
        {"question": "private-validation-canary", "debug_mode": True},
        {"question": "private-validation-canary", "custom_role_prompt": "private-prompt-canary"},
        {"question": "private-validation-canary" * 400},
    ],
)
def test_schema_errors_do_not_echo_private_input(candidate, payload):
    response = candidate.request("POST", "/api/v1/query", json=payload)
    assert_error(response, 422, "validation_error")
    assert "private-validation-canary" not in response.text
    assert "private-prompt-canary" not in response.text


def test_disallowed_model_is_forbidden(candidate):
    response = candidate.request(
        "POST", "/api/v1/query",
        json={"question": candidate.question, "model": "fixture/not-allowed:latest"},
    )
    assert_error(response, 403, "model_forbidden")


@pytest.mark.parametrize("data", [
    b'{"question":"private-json-canary",',
    br'{"question":"private-json-canary","qu\u0065stion":"other"}',
    b'{"question":"private-json-canary","include_sources":false,"include_sources":true}',
    b'{"question":"private-json-canary\xff"}',
], ids=["syntax", "duplicate-question", "duplicate-source-setting", "encoding"])
def test_malformed_json_has_safe_error(candidate, data):
    response = candidate.request(
        "POST", "/api/v1/query", data=data,
        headers={"Content-Type": "application/json"},
    )
    assert_error(response, 422, "validation_error")
    assert "private-json-canary" not in response.text


def test_repeated_config_field_does_not_change_effective_policy(candidate):
    path = "/api/v1/admin/config"
    before = candidate.request("GET", path, role="admin")
    assert before.status_code == 200
    # Keep both values unchanged even if the implementation silently picks one.
    model = json.dumps(before.json()["default_model"])
    data = f'{{"default_model":{model},"default_model":{model}}}'
    response = candidate.request("PATCH", path, role="admin", data=data, headers={"Content-Type": "application/json"})
    assert_error(response, 422, "validation_error")
    assert model not in response.text
    after = candidate.request("GET", path, role="admin")
    assert after.status_code == 200 and after.json() == before.json()


def test_body_limit_has_safe_error(candidate):
    response = candidate.request(
        "POST", "/api/v1/query", json={"question": "private-body-canary" * 5000}
    )
    assert_error(response, 413, "body_too_large")
    assert "private-body-canary" not in response.text


def test_index_status_does_not_expose_storage_details(candidate):
    response = candidate.request("GET", "/api/v1/index")
    assert response.status_code == 200
    assert response.headers["Cache-Control"] == "no-store"
    body = response.json()
    assert set(body) == {
        "status", "ready", "indexed_file_count", "index_revision", "needs_reindex"
    }
    assert body["ready"] is True
    assert body["indexed_file_count"] >= 1
    assert body["index_revision"]


def test_models_and_roles_are_machine_readable(candidate):
    models = candidate.request("GET", "/api/v1/models")
    roles = candidate.request("GET", "/api/v1/roles")
    assert models.status_code == roles.status_code == 200
    assert {"name": candidate.model, "available": True} in models.json()["models"]
    body = roles.json()
    assert body["default_role"] == "analyst"
    assert {"analyst", "engineer", "archivist"} <= {r["id"] for r in body["roles"]}
    assert all(set(role) == {"id", "name", "custom"} for role in body["roles"])


def test_sources_are_structured_and_corpus_relative(candidate):
    policy = {"model": candidate.model, "role": "engineer", "role_style": "concise", "answer_language": "en"}
    top_k = 8
    response = candidate.request(
        "POST", "/api/v1/query",
        json={"question": candidate.question, "top_k": top_k, **policy},
    )
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("application/json")
    answer = response.json()
    assert answer["request_id"] == response.headers["X-Request-ID"]
    assert {k: answer[k] for k in policy} == policy
    assert "Cedar vault" in answer["answer"]
    index = candidate.request("GET", "/api/v1/index")
    assert index.status_code == 200
    assert answer["index_revision"] and answer["index_revision"] == index.json()["index_revision"]
    assert type(answer["duration_ms"]) is int and answer["duration_ms"] >= 0
    assert 1 <= len(answer["sources"]) <= top_k
    assert any(source["file"] == "contracts/evidence.txt" and not source["synthetic"]
               and "The fixture operator stores backups in the Cedar vault." in source["excerpt"]
               for source in answer["sources"])
    for source in answer["sources"]:
        file = source["file"]
        assert file and "\\" not in file
        assert not PurePosixPath(file).is_absolute()
        assert not PureWindowsPath(file).is_absolute()
        assert not PureWindowsPath(file).drive
        assert ".." not in PurePosixPath(file).parts
        assert isinstance(source["excerpt"], str) and len(source["excerpt"]) <= 2000
        assert isinstance(source["synthetic"], bool)
        if source["synthetic"]:
            assert source["page"] is None
            assert source["line_start"] is None and source["line_end"] is None
        else:
            assert "Cedar vault" in source["excerpt"]
            if file == "contracts/evidence.txt":
                assert source["page"] is None
            assert type(source["line_start"]) is int and type(source["line_end"]) is int
            assert source["line_start"] >= 1
            assert source["line_end"] >= source["line_start"]
        if source["score"] is not None:
            assert type(source["score"]) in (float, int) and math.isfinite(source["score"])
            assert source["score_kind"] == "hybrid_rank"
        else:
            assert source["score_kind"] is None


def test_include_sources_false_preserves_answer_and_revision(candidate):
    payload = {"question": candidate.question, "model": candidate.model}
    with_sources = candidate.request("POST", "/api/v1/query", json=payload)
    without_sources = candidate.request(
        "POST", "/api/v1/query", json={**payload, "include_sources": False}
    )
    assert with_sources.status_code == without_sources.status_code == 200
    first, second = with_sources.json(), without_sources.json()
    assert first["request_id"] == with_sources.headers["X-Request-ID"]
    assert second["request_id"] == without_sources.headers["X-Request-ID"]
    assert first["request_id"] != second["request_id"]
    assert first["sources"]
    assert second["sources"] == []
    assert first["answer"] == second["answer"] and "Cedar vault" in first["answer"]
    assert first["index_revision"] and first["index_revision"] == second["index_revision"]


def test_health_is_public_and_minimal(candidate):
    live = candidate.request("GET", "/health/live", role=None)
    ready = candidate.request("GET", "/health/ready", role=None)
    assert live.status_code == ready.status_code == 200
    assert live.headers["Cache-Control"] == ready.headers["Cache-Control"] == "no-store"
    assert live.json() == {"status": "live"}
    assert ready.json() == {"status": "ready"}


def test_admin_config_excludes_server_paths_and_credentials(candidate):
    response = candidate.request("GET", "/api/v1/admin/config", role="admin")
    assert response.status_code == 200
    assert response.headers["Cache-Control"] == "no-store"
    config = response.json()
    assert config["mode"] == "server"
    assert config["jobs_lifecycle"] == "process_memory"
    assert config["concurrent_queries"] == 1
    for forbidden in (
        "sha256", "api_keys", "key_ids", "secret_file", "docs_path", "index_path",
        "ollama_base_url", "custom_prompt"
    ):
        assert forbidden not in response.text.lower()


@pytest.mark.parametrize(
    "patch",
    [
        {"persistent": True},
        {"default_model": "fixture/qa-model:latest", "persist": True},
        {"docs_path": "private-corpus-canary"},
        {"embedding_model": "private-embedding-canary"},
    ],
)
def test_config_patch_rejects_persistence_and_corpus_changes(candidate, patch):
    before = candidate.request("GET", "/api/v1/admin/config", role="admin")
    assert before.status_code == 200
    response = candidate.request("PATCH", "/api/v1/admin/config", role="admin", json=patch)
    assert_error(response, 422, "validation_error")
    assert "private-corpus-canary" not in response.text
    assert "private-embedding-canary" not in response.text
    after = candidate.request("GET", "/api/v1/admin/config", role="admin")
    assert after.status_code == 200
    assert after.json() == before.json()


def test_config_patch_is_visible_until_explicitly_restored(candidate):
    # A fresh-process restart is a separate lifecycle scenario, not proven here.
    before = candidate.request("GET", "/api/v1/admin/config", role="admin")
    assert before.status_code == 200
    original = before.json()
    restore = {key: original[key] for key in ("default_model", "allowed_models")}
    transient = "fixture/transient:latest"
    assert transient not in restore["allowed_models"], "Fixture already contains the temporary model"
    transient_models = [*restore["allowed_models"], transient]
    try:
        response = candidate.request(
            "PATCH", "/api/v1/admin/config", role="admin",
            json={"allowed_models": transient_models},
        )
        assert response.status_code == 200
        assert response.json() == {**original, "allowed_models": transient_models}
        observed = candidate.request("GET", "/api/v1/admin/config", role="admin")
        assert observed.status_code == 200
        assert observed.json() == response.json()
    finally:
        restored = candidate.request("PATCH", "/api/v1/admin/config", role="admin", json=restore)
        assert restored.status_code == 200
        assert restored.json() == original
        # A restore acknowledgement alone does not establish effective state.
        after = candidate.request("GET", "/api/v1/admin/config", role="admin")
        assert after.status_code == 200 and after.json() == original


def test_model_name_slash_and_colon_reaches_delete_guard(candidate):
    # The active model must be refused by policy; a broken path converter gives 404.
    for model in (candidate.model, candidate.model.removesuffix(":latest")):
        path = "/api/v1/admin/models/" + quote(model, safe="")
        response = candidate.request("DELETE", path, role="admin")
        assert_error(response, 409, "operation_conflict")
