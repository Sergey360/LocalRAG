"""Exercise Web and restored Server checks with no live service."""
from http.client import HTTPMessage
import hashlib
from io import BytesIO
import json
import sys
from types import SimpleNamespace
from urllib.parse import parse_qs

import pytest

from scripts import release_check as smoke
from scripts import server_eval


BASE = "http://smoke.invalid/instance"
PATH = "/srv/Books"
MODEL = "fixture:1"
MARKER = "PRIVATE-CONTENT"
ANSWER = "Айболит поехал в Африку."
FIELD = '<textarea id="answer" rows="6" readonly>{}</textarea>'


@pytest.fixture
def run(monkeypatch, capsys):
    session = smoke.requests.Session()
    session.trust_env = False
    monkeypatch.setattr(smoke.requests, "Session", lambda: session)
    seen = []

    def invoke(*args, index=None, health_app=None, meta=None, models=None, body=None, fault=None, phase="health",
               after=None, answer_headers=None):
        def send(adapter, request, **kwargs):
            step = ("models" if request.path_url.endswith("/api/models/data")
                    else request.path_url.rsplit("/", 1)[-1])
            seen.append(request)
            assert len(seen) <= 6, "unexpected retry"
            response = smoke.requests.Response()
            response.request = request
            response.url = request.url
            response.headers["X-Request-ID"] = request.headers["X-Request-ID"]
            response.status_code = 200
            if step == "ask":
                content = FIELD.format(ANSWER) if body is None else body
                response.headers["Content-Type"] = "text/html; charset=utf-8"
                response.headers.update(answer_headers or {})
            elif step == "models":
                content = json.dumps({
                    "ok": True, "default_model": MODEL,
                    "installed": [{"name": "other:1"}, {"name": MODEL, "digest": MARKER}],
                    "recommended": [{"name": MODEL}], "pull": {"status": "idle"},
                    **(models or {}),
                })
                response.headers["Content-Type"] = "application/json"
            else:
                app = {"docs_path": PATH, "default_model": MODEL, "workspace_files_path": MARKER,
                       "app_instance_id": "instance-a", "version": "1", "app_release": "v1"}
                health = {"ok": True, "app": {**app, **(health_app or {})}, "index": {
                    "ready": True, "status": "ready_loaded", "documents": 1, **(index or {}),
                }}
                if fault == "health_false":
                    health["ok"] = False
                if fault == "no_app":
                    del health["app"]
                changes = after if any(r.method == "POST" for r in seen) else meta
                content = json.dumps(health if step == "health" else {**app, **(changes or {})})
                response.headers["Content-Type"] = "application/json"
            if step == phase and request.url.startswith(BASE + "/"):
                if fault == "redirect":
                    response.status_code = 307
                    response.headers["Location"] = "http://elsewhere.invalid/api/" + step
                elif fault == "partial":
                    response.status_code = 206
                elif fault == "id":
                    response.headers["X-Request-ID"] = MARKER
                elif fault == "missing-id":
                    del response.headers["X-Request-ID"]
                elif fault == "timeout":
                    raise smoke.requests.Timeout(MARKER)
                elif fault == "connection":
                    raise smoke.requests.ConnectionError(MARKER)
                elif fault == "array":
                    content = "[]"
                elif fault == "duplicate":
                    content = content.replace('"default_model":', '"default_model":"other","default_model":')
                elif fault == "overflow":
                    content = '{"nested":[1e999],' + content[1:]
            response._content = content.encode()
            return response

        monkeypatch.setattr(smoke.requests.adapters.HTTPAdapter, "send", send)
        monkeypatch.setattr(sys, "argv", ["release_check.py", "--base-url", BASE,
                            "--expected-model", MODEL, "--expected-docs-path", PATH, *args])
        status = smoke.main()
        captured = capsys.readouterr()
        report = json.loads(captured.out)
        assert not captured.err
        assert report["ok"] is (status == 0)
        return status, report, seen, captured.out

    return invoke


@pytest.mark.parametrize("index", [
    {"ready": False}, {"ready": "false"}, {"status": "changes_detected"},
    {"documents": 0}, {"documents": True},
])
def test_unready_index_stops_before_meta_and_ask(run, index):
    status, _, calls, _ = run(index=index)
    assert (status, len(calls)) == (1, 1)


@pytest.mark.parametrize("meta", [
    {"default_model": "different"}, {"docs_path": "/srv/Other"}, {"docs_path": "/srv/books"},
])
def test_wrong_target_never_receives_question(run, meta):
    status, report, calls, _ = run(meta=meta)
    assert (status, len(calls)) == (1, 2)
    assert report["checks"][-1]["name"] == "meta"


@pytest.mark.parametrize("app", [
    {"default_model": "different"}, {"docs_path": "/srv/books"}, {"docs_path": None},
])
def test_wrong_health_target_stops_before_meta(run, app):
    status, report, calls, output = run(health_app=app)
    assert (status, [r.method for r in calls]) == (1, ["GET"])
    assert report["checks"][-1]["name"] == "health"
    assert MARKER not in output


@pytest.mark.parametrize("field", ["app_instance_id", "version", "app_release", "embedding_model", "build_date_utc"])
def test_changed_application_stops_before_ask(run, field):
    status, report, calls, output = run(meta={field: MARKER})
    assert (status, [r.method for r in calls]) == (1, ["GET", "GET"])
    assert report["checks"][-1]["name"] == "meta"
    assert MARKER not in output


@pytest.mark.parametrize("role", ["answer", "embedding"])
def test_changed_model_api_stops_before_ask(run, role):
    hosts = {"answer": "chat.invalid:8070", "embedding": ""}
    status, _, calls, output = run(health_app={"model_apis": hosts}, meta={"model_apis": {**hosts, role: MARKER}})
    assert (status, [r.method for r in calls]) == (1, ["GET", "GET"])
    assert MARKER not in output and hosts["answer"] not in output


def test_matching_model_apis_allow_ask(run):
    app = {"model_apis": {"answer": MARKER, "embedding": ""}}
    status, _, calls, output = run(health_app=app, meta=app)
    assert status == 0 and calls[-1].method == "POST"
    assert MARKER not in output


@pytest.mark.parametrize("models", [
    {"ok": False}, {"ok": 1}, {"default_model": "other:1"},
    {"installed": []}, {"installed": [{"name": "other:1"}]},
    {"installed": [{"name": MODEL.upper()}]}, {"installed": [{"name": MODEL + "0"}]},
    {"installed": {MODEL: True}}, {"installed": [MODEL]},
    {"installed": [{"name": MODEL}, {"name": MODEL}]},
    {"installed": [{"name": MODEL}, {"name": None}]},
])
def test_unavailable_or_ambiguous_installed_model_stops_before_ask(run, models):
    status, report, calls, output = run(models=models)
    assert status == 1
    assert [(r.method, r.url) for r in calls] == [
        ("GET", BASE + "/api/" + p) for p in ("health", "meta", "models/data")
    ]
    assert report["checks"][-1]["name"] == "models"
    assert all(v not in output for v in (MODEL, MARKER, "other:1", BASE))


@pytest.mark.parametrize("phase", ["health", "meta", "models"])
@pytest.mark.parametrize("fault", ["duplicate", "overflow"])
def test_ambiguous_target_stops_on_first_invalid_response(run, phase, fault):
    status, report, calls, output = run(phase=phase, fault=fault)
    assert status == 1 and report["checks"][-1]["name"] == phase
    assert len(calls) == ("health", "meta", "models").index(phase) + 1
    assert MARKER not in output


@pytest.mark.parametrize("phase", ["health", "meta", "models", "ask"])
@pytest.mark.parametrize("fault", ["redirect", "partial", "id", "missing-id", "timeout", "connection"])
def test_failed_exchange_stops_at_original_target(run, phase, fault):
    status, report, calls, output = run(fault=fault, phase=phase)
    assert status == 1
    steps = ["health", "meta", "models", "ask"]
    expected = steps[:steps.index(phase) + 1]
    routes = {"models": "models/data"}
    assert [r.url for r in calls] == [BASE + "/api/" + routes.get(p, p) for p in expected]
    assert report["checks"][-1]["name"] == phase
    assert report["correlation_ids"] == [r.headers["X-Request-ID"] for r in calls]
    assert MARKER not in output


@pytest.mark.parametrize("phase,fault", [
    ("health", "health_false"), ("health", "no_app"), ("health", "array"), ("meta", "array"),
    ("models", "array"),
])
def test_bad_public_status_produces_failure_report(run, phase, fault):
    status, report, calls, _ = run(phase=phase, fault=fault)
    assert status == 1 and report["checks"][-1]["name"] == phase
    assert all(c.method == "GET" for c in calls)


@pytest.mark.parametrize("body", [
    FIELD.format("Другой ответ") + "<pre>" + ANSWER + "</pre>",
    FIELD.replace("readonly", 'readonly class="error"').format(ANSWER),
    FIELD.format(ANSWER) + FIELD.format("Другой ответ"),
    "<script>" + FIELD.format(ANSWER) + "</script>",
    FIELD.format("Другой ответ. " + ANSWER),
    FIELD.format(ANSWER)[:-11],
], ids=["source", "error", "duplicate", "script", "wrong-prefix", "incomplete"])
def test_smoke_checks_only_a_single_successful_answer(run, body):
    status, report, calls, _ = run(body=body)
    assert (status, len(calls)) == (1, 4)
    assert report["checks"][-1]["name"] == "ask"


@pytest.mark.parametrize("attrs", ['id="other" id="answer"', 'id="answer" class="error" class="field"'])
def test_ambiguous_attributes_do_not_pass_smoke(run, attrs):
    status, report, calls, output = run(body=f'<textarea {attrs}>{ANSWER} {MARKER}</textarea>')
    assert (status, len(calls)) == (1, 4)
    assert report["checks"][-1]["name"] == "ask"
    assert MARKER not in output


def test_custom_substring_uses_decoded_answer_and_windows_paths(run):
    status, _, calls, _ = run("--answer-substring", "A & B", "--expected-docs-path", r"C:\Books",
                              health_app={"docs_path": r"C:\Books", "embedding_runtime": {"loaded": False}},
                              meta={"docs_path": "c:/books/"}, index={"status": "ready_ask"},
                              body=FIELD.format("For example, A &amp; B."))
    assert (status, len(calls)) == (0, 4)


@pytest.mark.parametrize("flag,value", [
    ("--answer-substring", ""), ("--expected-docs-path", " "), ("--expected-model", ""),
    ("--question", "   "), ("--topk", "0"),
])
def test_invalid_smoke_configuration_never_sends_a_question(run, flag, value):
    status, report, calls, _ = run(flag, value)
    assert status == 1 and not calls
    assert report["checks"][0]["name"] == "settings"


def test_one_complete_smoke_keeps_data_out_of_job_log(run):
    body = ('<div class="field"><label for="answer">Ответ</label>'
            + FIELD.format(ANSWER + " " + MARKER)
            + '</div><details id="context-panel"><pre>Источник</pre></details>')
    status, report, calls, output = run(body=body)
    assert status == 0
    assert [r.method for r in calls] == ["GET", "GET", "GET", "POST"]
    assert all(r.headers.get("Cache-Control") == "no-cache, no-store" for r in calls if r.method == "GET")
    assert [r.url for r in calls] == [BASE + "/api/" + p for p in ("health", "meta", "models/data", "ask")]
    assert [r["name"] for r in report["checks"]] == ["health", "meta", "models", "ask"]
    assert report["correlation_ids"] == [r.headers["X-Request-ID"] for r in calls]
    assert len(set(report["correlation_ids"])) == 4
    assert all(value not in output for value in (PATH, MARKER, ANSWER, BASE))
    assert report["base_url"] is None and all(row["payload"] is None for row in report["checks"])
    form = parse_qs(calls[-1].body)
    assert form["model"] == [MODEL] and form["role"] == ["analyst"]
    assert form.get("require_selected_model") == ["1"]


@pytest.fixture
def bound(run, tmp_path):
    binding = {"schema_version": "localrag.web-runtime-binding.v1", "candidate": "a" * 40,
               "model": MODEL, "model_sha256": "b" * 64, "corpus_sha256": "c" * 64,
               "index_revision": MARKER, "index_policy_sha256": "d" * 64}
    digest = hashlib.sha256(json.dumps(binding, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    gate = {"quality": "passed", "model": MODEL, "model_sha256": binding["model_sha256"],
            "candidate": binding["candidate"], "binding_sha256": digest,
            "report_sha256": "1" * 64, "review_sha256": "2" * 64, "topk": 6, "topk_explicit": True,
            "benchmark": {"seed_sha256": "3" * 64, "manifest_sha256": "4" * 64, "source_packet_sha256": "5" * 64},
            "summary": {"total": 30, "strict_passed": 30, "loose_passed": 30, "strict_pass_rate": 1.0,
                        "loose_pass_rate": 1.0, "avg_answer_hit_ratio": 1.0, "avg_latency_ms": 3.5}}
    headers = {"X-LocalRAG-Web-Eval-Binding-SHA256": digest, "X-LocalRAG-Index-Revision": MARKER,
               "X-LocalRAG-Evidence-Truncated": "false"}
    gate_path = tmp_path / "gate.json"
    binding_path = tmp_path / "binding.json"

    def invoke(*, change=None, expected=None, missing=None, live=None, after=None, answer=None, topk=6,
               extra=(), **options):
        result = {**gate, **(change or {})}
        gate_path.write_text(json.dumps(result, indent=2), encoding="utf-8")
        binding_path.write_text(json.dumps({**binding, **(expected or {})}), encoding="utf-8")
        args = {"--candidate": binding["candidate"], "--topk": str(topk),
                "--web-gate-result": str(gate_path), "--runtime-binding": str(binding_path)}
        if missing:
            del args[missing]
        metadata = {"web_eval_binding": binding}
        options.setdefault("body", FIELD.format(ANSWER) + "<pre>[source: sample.txt | line 1]\nText</pre>")
        status, report, calls, output = run(*(v for pair in args.items() for v in pair), *extra,
            meta=metadata if live is None else live, after=metadata if after is None else after,
            answer_headers=headers if answer is None else answer, **options)
        assert all(v not in output for v in (MARKER, MODEL, BASE, PATH, ANSWER, str(tmp_path), gate["review_sha256"]))
        return status, report, calls

    return SimpleNamespace(run=invoke, binding=binding, gate=gate, headers=headers, path=gate_path)


@pytest.mark.parametrize("missing", ["--candidate", "--web-gate-result", "--runtime-binding", "--topk"])
def test_bound_smoke_cannot_fall_back_to_standalone(bound, missing):
    status, report, calls = bound.run(missing=missing)
    assert status == 1 and not calls and report["checks"][0]["name"] == "settings"


@pytest.mark.parametrize("change", [
    {"quality": "unknown"}, {"candidate": "9" * 40}, {"model": MARKER}, {"model_sha256": "9" * 64},
    {"binding_sha256": "0" * 64}, {"topk": 7}, {"topk": 6.0}, {"topk_explicit": False},
    {"report_sha256": None}, {"review_sha256": "bad"}, {"benchmark": {}}, {"summary": {"total": 0}},
])
def test_bound_smoke_rejects_unrelated_or_incomplete_gate_before_http(bound, change):
    status, report, calls = bound.run(change=change)
    assert status == 1 and not calls and report["checks"][0]["name"] == "settings"


def test_bound_smoke_checks_the_binding_file_against_the_gate_before_http(bound):
    status, report, calls = bound.run(expected={"index_revision": "new-revision"})
    assert status == 1 and not calls and report["checks"][0]["name"] == "settings"


def test_bound_smoke_rejects_unselectable_model_before_http(bound):
    model = "fixture bad tag"
    binding = dict(bound.binding, model=model)
    digest = hashlib.sha256(json.dumps(binding, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    status, report, calls = bound.run(
        expected=binding, change={"model": model, "binding_sha256": digest},
        extra=("--expected-model", model))
    assert status == 1 and not calls and report["checks"][0]["name"] == "settings"
    assert model not in json.dumps(report)


@pytest.mark.parametrize("flag,value", [
    ("--answer-substring", "A"), ("--question", MARKER), ("--candidate", "0" * 40),
    ("--expected-model", MARKER), ("--topk", "7"),
])
def test_bound_smoke_cannot_use_another_command_or_weaker_answer_check(bound, flag, value):
    status, report, calls = bound.run(extra=(flag, value))
    assert status == 1 and not calls and report["checks"][0]["name"] == "settings"


def test_bound_smoke_does_not_ignore_contradictory_health_binding(bound):
    status, report, calls = bound.run(health_app={"web_eval_binding": {**bound.binding, "model": "other"}})
    assert status == 1 and report["checks"][-1]["name"] == "health"
    assert [r.method for r in calls] == ["GET"]


@pytest.mark.parametrize("field", [None, "candidate", "model", "model_sha256", "corpus_sha256",
                                   "index_revision", "index_policy_sha256"])
def test_bound_smoke_stops_on_missing_or_changed_live_binding(bound, field):
    value = "9" * (40 if field == "candidate" else 64)
    live = {"web_eval_binding": {**bound.binding, field: value}} if field else {}
    status, report, calls = bound.run(live=live)
    assert status == 1 and report["checks"][-1]["name"] == "meta"
    assert [r.method for r in calls] == ["GET", "GET"]


@pytest.mark.parametrize("header", ["X-LocalRAG-Web-Eval-Binding-SHA256", "X-LocalRAG-Index-Revision",
                                    "X-LocalRAG-Evidence-Truncated"])
@pytest.mark.parametrize("omit", [True, False])
def test_bound_smoke_rejects_a_foreign_or_incomplete_answer(bound, header, omit):
    headers = bound.headers.copy()
    if omit:
        del headers[header]
    else:
        headers[header] = "true" if header.endswith("Truncated") else "0" * 64
    status, report, calls = bound.run(answer=headers)
    assert status == 1 and report["checks"][-1]["name"] == "ask"
    assert [r.method for r in calls] == ["GET", "GET", "GET", "POST"]


@pytest.mark.parametrize("limit, count", [(1, 1), (1, 2), (6, 6), (6, 7), (7, 7)])
def test_bound_smoke_checks_returned_blocks_against_recorded_topk(bound, limit, count):
    # Each passage from the same file and the filename record occupy one slot.
    passage = f"<pre class='source'>[source: sample.txt | line 2]\n{MARKER} &lt;pre&gt;</pre>"
    body = (FIELD.format(ANSWER) + passage * (count - 1)
            + "<pre>[source: sample.txt | filename metadata]</pre>"
            + "<pre> \t</pre><!--<pre>ignored</pre>-->")
    status, report, calls = bound.run(body=body, change={"topk": limit}, topk=limit)
    assert parse_qs(calls[3].body)["topk"] == [str(limit)]
    assert report["web_gate"]["topk"] == limit
    assert report["correlation_ids"] == [r.headers["X-Request-ID"] for r in calls]
    assert "sample.txt" not in json.dumps(report)
    if count > limit:
        assert status == 1 and report["checks"][-1]["name"] == "ask"
        assert [r.method for r in calls] == ["GET", "GET", "GET", "POST"]
    else:
        assert status == 0 and report["checks"][-1]["name"] == "meta_after"
        assert [r.method for r in calls] == ["GET", "GET", "GET", "POST", "GET"]


@pytest.mark.parametrize("sources", [
    "", "<pre> \n</pre><!--<pre>ignored</pre>-->",
    f"<pre>[source: {MARKER} | line 2 | filename metadata]</pre>",
    f"<pre>[source: sample.txt | line 1]\nText</pre><pre>{MARKER}\n[source: sample.txt | line 1]</pre>",
    f"<pre>[source: sample.txt | page 1]\n{MARKER}</pre>",
    f"<pre>[source: sample.pdf | lines 3-4]\n{MARKER}</pre>",
], ids=["absent", "blank", "conflicting-metadata", "invalid-second-header", "source_locator_txt", "source_locator_pdf"])
def test_bound_smoke_requires_web_v2_sources_even_with_matching_headers(bound, sources):
    status, report, calls = bound.run(body=FIELD.format(ANSWER) + sources)
    assert status == 1 and report["checks"][-1]["name"] == "ask"
    assert [r.method for r in calls] == ["GET", "GET", "GET", "POST"]


@pytest.mark.parametrize("change", ["binding", "instance", "missing"])
def test_bound_smoke_rechecks_metadata_after_the_only_question(bound, change):
    after = {"web_eval_binding": {**bound.binding, "index_revision": "changed"}}
    if change == "instance":
        after = {"web_eval_binding": bound.binding, "app_instance_id": MARKER}
    if change == "missing":
        after = {}
    status, report, calls = bound.run(after=after)
    assert status == 1 and report["checks"][-1]["name"] == "meta_after"
    assert [r.method for r in calls] == ["GET", "GET", "GET", "POST", "GET"]


def test_bound_smoke_keeps_the_exact_gate_and_request_ids(bound, monkeypatch):
    # Even if the path is reused later, report only the bytes that authorized the check.
    read = type(bound.path).read_bytes
    loaded = []

    def replace_after_read(path):
        raw = read(path)
        if path == bound.path:
            loaded.append(hashlib.sha256(raw).hexdigest())
            bound.path.write_bytes(b"{}")
        return raw

    monkeypatch.setattr(type(bound.path), "read_bytes", replace_after_read)
    status, report, calls = bound.run()
    assert status == 0 and len(loaded) == 1 and read(bound.path) == b"{}"
    assert [r.url for r in calls] == [BASE + "/api/" + p for p in ("health", "meta", "models/data", "ask", "meta")]
    assert len(set(report["correlation_ids"])) == 5
    assert all(r.headers.get("Cache-Control") == "no-cache, no-store" for r in calls if r.method == "GET")
    assert report["correlation_ids"] == [r.headers["X-Request-ID"] for r in calls]
    form = parse_qs(calls[3].body)
    assert form.get("require_selected_model") == ["1"]
    assert (form["model"], form["topk"], form["role"], form["role_style"], form["answer_language"]) == (
        [MODEL], ["6"], ["archivist"], ["balanced"], ["ru"])
    assert report["web_gate"] == {"candidate": bound.binding["candidate"], "topk": 6,
        "binding_sha256": bound.gate["binding_sha256"], "result_sha256": loaded[0]}


@pytest.fixture
def restore(tmp_path, monkeypatch, capsys):
    key = "test-only-private-query-key-123456"
    key_file = tmp_path / "query.key"
    key_file.write_text(key, encoding="utf-8")
    key_file.chmod(0o600)
    control = {
        "index_revision": "idx_saved", "indexed_file_count": 2, "model": MODEL,
        "role": "custom-check", "answer_language": "en", "question": "When is the report due?",
        "answer_contains": "Friday", "source_file": "contracts/report.txt", "excerpt_contains": "due Friday",
    }
    control_file = tmp_path / "saved.json"
    seen = []

    def invoke(phase=None, change=None, *, settings=None, fault=None, pin=False, replace=None):
        saved = json.dumps({**control, **(settings or {})}).encode("utf-8")
        control_file.write_bytes(saved if replace is None else replace(saved))

        def respond(request, timeout):
            step = request.selector.rsplit("/", 1)[-1]
            if step == "index" and len(seen) > 3:
                step = "after"
            rid = request.get_header("X-request-id")
            seen.append((step, rid))
            assert request.host == "restore.invalid" and timeout == 360
            assert request.get_header("Authorization") == (None if step in ("live", "ready") else "Bearer " + key)
            assert request.get_method() == ("POST" if step == "query" else "GET")
            index = dict(status="ready_loaded", ready=True, needs_reindex=False, indexed_file_count=2,
                         index_revision="idx_saved")
            source = dict(file="contracts/report.txt", synthetic=False, page=None, line_start=1, line_end=2,
                          excerpt="The report is due Friday. " + MARKER, score=1.5, score_kind="hybrid_rank")
            role = (settings or {}).get("role", "custom-check")
            value = {
                "live": {"status": "live"}, "ready": {"status": "ready"}, "index": index, "after": index,
                "models": dict(default_model=MODEL, models=[dict(name=MODEL, available=True)]),
                "roles": dict(default_role="analyst", languages=["en"], styles=["balanced"],
                              roles=[dict(id="custom-check", name="Reviewer", custom=True),
                                     dict(id="analyst", name="Analyst", custom=False)]),
                "query": dict(answer="Friday. " + MARKER, model=MODEL, role=role, role_style="balanced",
                              answer_language="en", sources=[source], request_id=rid, duration_ms=14,
                              index_revision="idx_saved"),
            }[step]
            if step == "query":
                assert json.loads(request.data) == dict(question=control["question"], model=MODEL, role=role,
                                                        role_style="balanced", answer_language="en", include_sources=True)
            headers = HTTPMessage()
            headers["X-Request-ID"] = rid
            if step == phase:
                if fault == "timeout":
                    raise TimeoutError(MARKER)
                if fault == "duplicate":
                    headers["X-Request-ID"] = key
                if change:
                    change(value)
            body = BytesIO(json.dumps(value).encode())
            body.headers, body.status = headers, 200
            return body

        monkeypatch.setattr(server_eval, "build_opener", lambda *_: SimpleNamespace(open=respond))
        monkeypatch.setattr(server_eval, "load_seed", lambda *_: pytest.fail("unexpected benchmark"))
        monkeypatch.setattr(server_eval, "load_v2_bundle", lambda *_: pytest.fail("unexpected benchmark"))
        args = ["check-restored", "--base-url", "http://restore.invalid",
                "--control-file", str(control_file), "--key-file", str(key_file)]
        if pin:
            args.extend(["--control-sha256", hashlib.sha256(saved).hexdigest()])
        rc = server_eval.main(args)
        output = capsys.readouterr()
        assert not output.err
        assert all(token not in output.out for token in (key, MARKER, "restore.invalid", str(tmp_path),
                   "idx_saved", MODEL, "custom-check", control["question"], "Friday", "report.txt"))
        result = json.loads(output.out)
        assert result["qualification_eligible"] is False
        assert result["ok"] is (rc == 0)
        assert result["correlation_ids"] == [rid for _, rid in seen]
        assert len(set(result["correlation_ids"])) == len(seen)
        return rc, result, [name for name, _ in seen]

    return invoke


RESTORE_STEPS = ["live", "ready", "index", "models", "roles", "query", "after"]


@pytest.mark.parametrize("role", ["custom-check", "analyst"])
def test_restored_server_requires_one_question_and_second_index_read(restore, role):
    rc, result, steps = restore(settings={"role": role})
    assert rc == 0 and result["step"] == "complete"
    assert steps == RESTORE_STEPS


@pytest.mark.parametrize("pin", [False, True])
def test_restored_server_identifies_exact_control_after_path_changes(restore, tmp_path, pin):
    path = tmp_path / "saved.json"
    original = []

    def replace_after_read(_):
        original.append(hashlib.sha256(path.read_bytes()).hexdigest())
        path.write_bytes(b"{}")

    rc, result, steps = restore("live", replace_after_read, pin=pin)
    assert rc == 0 and steps == RESTORE_STEPS and path.read_bytes() == b"{}"
    assert result["control_sha256"] == original[0]
    assert result["control_sha256_verified"] is pin


@pytest.mark.parametrize("replace", [
    lambda raw: raw.replace(b'"Friday"', b'"day"'),
    lambda raw: raw + b"\r\n",
])
def test_restored_server_rejects_replaced_control_before_key_or_network(restore, monkeypatch, replace):
    monkeypatch.setattr(server_eval, "load_key", lambda *_: pytest.fail("unexpected key read"))
    monkeypatch.setattr(server_eval, "V1Client", lambda *_: pytest.fail("unexpected network setup"))
    rc, result, steps = restore(pin=True, replace=replace)
    assert rc == 1 and not steps
    assert result == {"ok": False, "step": "settings", "error": "control_sha256_mismatch",
                      "correlation_ids": [], "qualification_eligible": False}


@pytest.mark.parametrize("value", ["", "a" * 63, "A" * 64, "z" * 64, MARKER])
def test_restore_digest_argument_fails_without_echo(value, capsys):
    with pytest.raises(SystemExit) as exc:
        server_eval.main(["check-restored", "--base-url", "http://restore.invalid", "--control-file", "saved",
                          "--key-file", "key", "--control-sha256", value])
    assert exc.value.code == 2
    console = capsys.readouterr()
    assert not console.out and console.err == "Invalid arguments; use --help.\n"


@pytest.mark.parametrize("settings", [
    {"indexed_file_count": True}, {"question": "  "}, {"index_revision": ""},
    {"source_file": "../report.txt"}, {"excerpt_contains": ""}, {"answer_contains": " "},
    {"model": "bad model"}, {"role": "unknown role"}, {"extra": "unexpected"},
    {"question": "test-only-private-query-key-123456"},
])
def test_restored_server_invalid_control_makes_no_request(restore, settings):
    rc, result, steps = restore(settings=settings)
    assert rc != 0 and result["step"] == "settings" and not steps


@pytest.mark.parametrize("count", [8, 9])
def test_restored_server_limits_sources_when_top_k_is_omitted(restore, count):
    rc, result, steps = restore("query", lambda v: v.update(sources=v["sources"] * count))
    if count == 8:
        assert rc == 0 and steps == RESTORE_STEPS
    else:
        assert rc != 0 and result["error"] == "source_count_exceeds_top_k"
        assert steps == RESTORE_STEPS[:-1]


def split_evidence(value):
    # Neither source alone contains both the saved path and the expected text.
    original = value["sources"][0]
    value["sources"] = [dict(original, file="old/report.txt"), dict(original, excerpt="different passage")]


@pytest.mark.parametrize("step,change", [
    ("live", lambda v: v.update(status="loading")),
    ("ready", lambda v: v.update(status="not_ready")),
    ("index", lambda v: v.update(status="ready_ask")),
    ("index", lambda v: v.update(index_revision="idx_new")),
    ("index", lambda v: v.update(indexed_file_count=1)),
    ("index", lambda v: v.update(needs_reindex=True)),
    ("models", lambda v: v.update(default_model="another")),
    ("models", lambda v: v["models"][0].update(available=False)),
    ("roles", lambda v: v.update(roles=[])),
    ("roles", lambda v: v["roles"][0].update(custom=False)),
    ("query", lambda v: v.update(answer="No answer.")),
    ("query", lambda v: v.update(model="other:1")),
    ("query", lambda v: v.update(index_revision="idx_another")),
    ("query", lambda v: v.update(role="analyst")),
    ("query", lambda v: v.update(request_id="other")),
    ("query", lambda v: v.update(answer="Friday. test-only-private-query-key-123456")),
    ("query", lambda v: v["sources"][0].update(file="old/report.txt")),
    ("query", lambda v: v["sources"][0].update(excerpt="wrong passage")),
    ("query", split_evidence),
    ("query", lambda v: v["sources"][0].update(synthetic=True, line_start=None, line_end=None)),
    ("after", lambda v: v.update(indexed_file_count=3)),
    ("after", lambda v: v.update(index_revision="idx_new")),
    ("after", lambda v: v.update(status="ready_ask")),
])
def test_restored_server_rejects_mismatch_and_stops(restore, step, change):
    rc, result, steps = restore(step, change)
    assert rc != 0 and result["step"] == step
    assert steps == RESTORE_STEPS[:RESTORE_STEPS.index(step) + 1]


@pytest.mark.parametrize("step", RESTORE_STEPS)
@pytest.mark.parametrize("fault", ["timeout", "duplicate"])
def test_restored_server_uses_one_id_per_attempt_without_retry(restore, step, fault):
    rc, result, steps = restore(step, fault=fault)
    assert rc != 0 and result["step"] == step
    assert steps == RESTORE_STEPS[:RESTORE_STEPS.index(step) + 1]


def test_restored_server_ignores_environment_keys_without_a_readable_current_key(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("LOCALRAG_API_KEY", "fixture-key-must-never-be-used")
    monkeypatch.setattr(server_eval, "build_opener", lambda *_: pytest.fail("unexpected network setup"))
    control = tmp_path / "saved.json"
    control.write_text(json.dumps({
        "index_revision": "idx_saved", "indexed_file_count": 1, "model": MODEL, "role": "analyst",
        "answer_language": "en", "question": MARKER, "answer_contains": "Friday",
        "source_file": "report.txt", "excerpt_contains": "due Friday",
    }), encoding="utf-8")
    code = server_eval.main(["check-restored", "--base-url", "http://restore.invalid",
                             "--control-file", str(control), "--key-file", str(tmp_path / "missing.key")])
    assert code == 1
    result = json.loads(capsys.readouterr().out)
    assert result == {"ok": False, "step": "settings", "error": "unreadable_key_file",
                      "correlation_ids": [], "qualification_eligible": False}
