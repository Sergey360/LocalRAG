"""Fixture evidence only: fake/local HTTP servers, no app/model/GPU imports."""
import copy
import json
import os
import socket
import stat
import subprocess
import sys
import threading
import time
import uuid
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from scripts import server_eval as evaluation


KEY = "fixture-client-secret-ONLY-for-test-12345"
MODEL = "registry/team/smollm2:135m-test"
REVISION = "idx_fixture_01"
CANDIDATE = "b27a966c669a80b315f8380ca2c1d6d8a80834b7"
SEED_PATH = evaluation.ROOT / "eval" / "rag_eval_extended.json"


def answer_payload(request_id, model=MODEL, answer="Айболит поехал в Африку."):
    return {"request_id": request_id, "answer": answer, "model": model, "role": "archivist",
            "role_style": "balanced", "answer_language": "ru", "duration_ms": 12,
            "index_revision": REVISION, "sources": [{"file": "books/Айболит.txt", "page": None,
                "line_start": 37, "line_end": 44, "excerpt": "Шакал привёз телеграмму. В Африку скорей!",
                "score": 27.4, "score_kind": "hybrid_rank", "synthetic": False}]}


@contextmanager
def fixture_server(state=None):
    state = state if state is not None else {}
    state.setdefault("requests", [])
    state.setdefault("payloads", [])

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            self.handle_api()

        def do_POST(self):
            self.handle_api()

        def handle_api(self):
            state["requests"].append((self.command, self.path, self.headers.get("Authorization")))
            request_id = self.headers.get("X-Request-ID", "")
            if self.path.startswith("/api/") and self.headers.get("Authorization") != "Bearer " + KEY:
                return self.reply(401, {"error": {"code": "unauthorized", "message": KEY}})
            override = state.get("overrides", {}).get(self.path)
            if override:
                status, value = override
                return self.reply(status, value)
            if self.path == "/health/live":
                return self.reply(200, {"status": "live"})
            if self.path == "/health/ready":
                return self.reply(200, {"status": "ready"})
            if self.path == "/api/v1/index":
                count = sum(path == "/api/v1/index" for _, path, _ in state["requests"])
                revision = "idx_changed" if state.get("change_postflight") and count > 1 else REVISION
                return self.reply(200, {"status": "ready_loaded", "ready": True, "indexed_file_count": 1,
                                        "index_revision": revision, "needs_reindex": False})
            if self.path == "/api/v1/models":
                return self.reply(200, {"default_model": MODEL, "models": [{"name": MODEL, "available": True}]})
            if self.path == "/api/v1/roles":
                return self.reply(200, {"roles": [{"id": "archivist"}], "languages": ["ru"], "styles": ["balanced"]})
            if self.path == "/api/v1/query":
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                state["payloads"].append(body)
                if state.get("delay"):
                    time.sleep(state["delay"])
                if state.get("query_error"):
                    return self.reply(*state["query_error"])
                value = answer_payload(request_id)
                if state.get("mutate"):
                    state["mutate"](value)
                return self.reply(200, value)
            return self.reply(404, {})

        def reply(self, status, value):
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("X-Request-ID", self.headers.get("X-Request-ID", ""))
            if status == 302:
                self.send_header("Location", state["redirect_to"])
            self.end_headers()
            raw = value if isinstance(value, bytes) else json.dumps(value, ensure_ascii=False).encode("utf-8")
            try:
                self.wfile.write(raw)
            except OSError:
                pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}", state
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def args_for(base_url="http://127.0.0.1:9", ids=None, gate="bounded", evidence="fixture"):
    argv = ["run", "--historical", "--base-url", base_url, "--model", MODEL, "--gate", gate,
            "--evidence-kind", evidence, "--candidate-ref", CANDIDATE]
    for case_id in ids or []:
        argv += ["--case-id", case_id]
    return evaluation.parse_args(argv)


def run_fixture(base_url, ids=None, gate="bounded", key=KEY, evidence="fixture"):
    seed, seed_hash = evaluation.load_seed(SEED_PATH)
    return evaluation.run_evaluation(args_for(base_url, ids, gate, evidence), seed, seed_hash, key)


def manual_review(report, raw):
    return {"schema_version": evaluation.REVIEW_SCHEMA, "report_sha256": evaluation.digest(raw),
            "reviewer": "fixture-reviewer-NOT-a-human-model-verification", "cases": [
        {"id": row["id"], "answer_sha256": row["answer_sha256"], "sources_sha256": row["sources_sha256"],
         "verdict": "pass", "evidence": [{"file": "Айболит.txt", "line_start": 37, "line_end": 44,
                                              "note": "Fixture attestation only."}]} for row in report["cases"]]}


def test_v1_fixture_subset_is_explicit_and_never_full_quality():
    with fixture_server() as (url, state):
        report = run_fixture(url, ["RAG-002"])
    assert report["exit_code"] == 0
    assert report["summary"] == {"total": 30, "selected": 1, "executed": 1, "omitted": 29,
        "not_executed": 0, "answered": 1, "failed": 0, "structural_passed": 1,
        "bounded_passed": 1, "factual_passed": 0, "factual_unknown": 1, "full_seed_executed": False}
    assert report["evidence"]["kind"] == "fixture"
    assert report["index_revision"] == REVISION
    row = report["cases"][0]
    assert row["result"]["model"] == MODEL and row["result"]["sources"][0]["score"] == 27.4
    assert row["factual_grounding"] == "unknown"
    assert all(path.startswith(("/health/", "/api/v1/")) for _, path, _ in state["requests"])
    assert state["payloads"][0]["model"] == MODEL  # Slash/colon unchanged in JSON.
    assert state["payloads"][0]["top_k"] == 6 and state["payloads"][0]["include_sources"] is True
    assert all(auth is None for _, path, auth in state["requests"] if path.startswith("/health/"))
    assert all(auth == "Bearer " + KEY for _, path, auth in state["requests"] if path.startswith("/api/v1/"))
    seed, seed_hash = evaluation.load_seed(SEED_PATH)
    raw = json.dumps(report).encode()
    outcome = evaluation.check_quality(report, raw, seed, seed_hash, manual_review(report, raw), MODEL)
    assert outcome["exit_code"] == 1 and "full_original_seed_required" in outcome["reasons"]
    assert "real_model_evidence_required" in outcome["reasons"]


def test_hallucinated_mare_detail_cannot_become_a_factual_pass():
    # Observed book: jackal on mare, lines 37–40; wolves offer to carry
    # Aybolit, lines 70–75. The old seed tests only Africa and filename.
    wrong = "Айболит поехал в Африку. Волки ехали на кобыле."
    with fixture_server({"mutate": lambda value: value.update(answer=wrong)}) as (url, _):
        report = run_fixture(url, ["RAG-002"])
    row = report["cases"][0]
    assert row["structural"]["status"] == row["bounded"]["status"] == "passed"
    assert row["factual_grounding"] == "unknown" and report["summary"]["factual_passed"] == 0
    assert report["factual_grounding"]["automatically_verified"] is False
    seed, _ = evaluation.load_seed(SEED_PATH)
    case = copy.deepcopy(seed[1])
    case["forbidden_contains"] = ["волки ехали на кобыле"]
    bounded = evaluation.bounded_checks(case, wrong, row["result"]["sources"])
    assert bounded["status"] == "failed" and bounded["forbidden_hits"]
    # Exact forbidden text catches this wording, not all paraphrases/facts.
    assert evaluation.bounded_checks(case, "Айболит поехал в Африку. Волки сидели на лошади.",
                                     row["result"]["sources"])["status"] == "passed"


def test_structural_and_bounded_failures_are_distinct():
    state = {"mutate": lambda value: value.update(answer="An irrelevant but valid JSON answer.")}
    with fixture_server(state) as (url, _):
        structural = run_fixture(url, ["RAG-002"], gate="structural")
        bounded = run_fixture(url, ["RAG-002"], gate="bounded")
    assert structural["exit_code"] == 0 and structural["summary"]["bounded_passed"] == 0
    assert bounded["exit_code"] == 1 and bounded["summary"]["failed"] == 1
    assert bounded["summary"]["factual_passed"] == 0


@pytest.mark.parametrize("status,api_code", [(401, "unauthorized"), (403, "forbidden"),
    (429, "queue_full"), (503, "model_unavailable"), (504, "query_timeout")])
def test_query_errors_are_safe_and_abort_remaining_work(status, api_code):
    with fixture_server({"query_error": (status, {"error": {"code": api_code, "message": KEY}})}) as (url, state):
        report = run_fixture(url, ["RAG-001", "RAG-002"])
    assert report["exit_code"] == 2
    assert report["summary"]["executed"] == 1 and report["summary"]["not_executed"] == 1
    assert report["summary"]["failed"] == 1 and len(state["payloads"]) == 1
    assert report["cases"][0]["error"] == {"code": "http_error", "http_status": status, "api_code": api_code}
    assert KEY not in json.dumps(report)


@pytest.mark.parametrize("path,value,code", [
    ("/health/ready", {"status": "not_ready"}, "ready_not_ready"),
    ("/api/v1/index", {"ready": False}, "index_not_ready"),
    ("/api/v1/models", {"models": []}, "model_not_ready"),
    ("/api/v1/roles", {"roles": []}, "role_not_ready"),
])
def test_missing_readiness_index_model_and_role_are_reported(path, value, code):
    with fixture_server({"overrides": {path: (200, value)}}) as (url, state):
        report = run_fixture(url, ["RAG-002"])
    assert report["error"]["code"] == code and report["summary"]["executed"] == 0
    assert report["summary"]["not_executed"] == 1 and state["payloads"] == []


def test_bad_key_and_forbidden_preflight_do_not_issue_queries():
    with fixture_server() as (url, state):
        report = run_fixture(url, ["RAG-002"], key="invalid-fixture-client-key")
    assert report["error"]["http_status"] == 401 and state["payloads"] == []
    with fixture_server({"overrides": {"/api/v1/roles": (403, {"error": {"code": "forbidden", "message": KEY}})}}) as (url, _):
        report = run_fixture(url, ["RAG-002"])
    assert report["error"]["http_status"] == 403 and KEY not in json.dumps(report)


@pytest.mark.parametrize("body", [b"<html>PRIVATE_PROXY_TOKEN</html>", b"[]", b'{"broken":'])
def test_non_json_and_invalid_json_shape_are_safe(body):
    with fixture_server({"query_error": (200, body)}) as (url, _):
        report = run_fixture(url, ["RAG-002"])
    assert report["exit_code"] == 2 and report["error"]["code"] in {"invalid_json", "invalid_json_shape"}
    assert "PRIVATE_PROXY_TOKEN" not in json.dumps(report)


def test_network_failure_and_timeout_are_bounded_and_never_retried():
    with socket.socket() as reserved:
        reserved.bind(("127.0.0.1", 0))
        unused = reserved.getsockname()[1]
    report = run_fixture(f"http://127.0.0.1:{unused}", ["RAG-002"])
    assert report["error"]["code"] == "network_error" and report["summary"]["executed"] == 0
    with fixture_server({"delay": 0.2}) as (url, state):
        args = args_for(url, ["RAG-001", "RAG-002"])
        args.timeout = 0.05
        seed, seed_hash = evaluation.load_seed(SEED_PATH)
        report = evaluation.run_evaluation(args, seed, seed_hash, KEY)
    assert report["error"]["code"] == "timeout" and len(state["payloads"]) == 1
    assert report["summary"]["not_executed"] == 1


@pytest.mark.parametrize("field,value,violation", [
    ("model", "another:model", "model_mismatch"), ("index_revision", "idx_other", "index_revision_mismatch"),
    ("request_id", "other", "request_id_mismatch"), ("answer", "", "invalid_answer"),
    ("duration_ms", True, "invalid_duration"), ("sources", [], "invalid_sources"),
])
def test_query_contract_model_revision_and_source_failures(field, value, violation):
    with fixture_server({"mutate": lambda result: result.update({field: value})}) as (url, _):
        report = run_fixture(url, ["RAG-002"])
    expected_exit = 2 if field in {"model", "index_revision", "request_id"} else 1
    assert report["exit_code"] == expected_exit and violation in report["cases"][0]["structural"]["violations"]
    assert report["cases"][0]["result"] is None


@pytest.mark.parametrize("path", ["/etc/passwd", "C:/private/file", "C:relative.txt", "../outside.txt",
    "books/../../outside.txt", "books\\file.txt", "%2Fetc/passwd", "%2e%2e/outside", "books//file.txt"])
def test_source_path_confinement_is_syntactic_and_invalid_paths_are_not_saved(path):
    with fixture_server({"mutate": lambda value: value["sources"][0].update(file=path)}) as (url, _):
        report = run_fixture(url, ["RAG-002"])
    assert report["exit_code"] == 1 and "invalid_sources" in report["cases"][0]["structural"]["violations"]
    assert path not in json.dumps(report, ensure_ascii=False)


def test_source_match_uses_filename_metadata_never_excerpt_or_substring():
    case = {"expected_contains": ["Африку"], "expected_source": "Айболит.txt"}
    sources = answer_payload("id")["sources"]
    sources[0].update(file="wrong.txt", excerpt="Айболит.txt text")
    assert evaluation.bounded_checks(case, "Африку", sources)["status"] == "failed"
    sources[0]["file"] = "prefixАйболит.txt"
    assert evaluation.bounded_checks(case, "Африку", sources)["status"] == "failed"
    sources[0]["file"] = "books/Айболит.txt"
    assert evaluation.bounded_checks(case, "Африку", sources)["status"] == "passed"
    assert evaluation.bounded_checks({}, "anything", sources)["status"] == "unknown"


def test_changed_postflight_revision_invalidates_run():
    with fixture_server({"change_postflight": True}) as (url, _):
        report = run_fixture(url, ["RAG-002"])
    assert report["exit_code"] == 2 and report["error"]["code"] == "index_revision_changed"


def test_redirect_is_refused_and_bearer_never_reaches_other_server():
    with fixture_server() as (destination, target):
        with fixture_server({"overrides": {"/api/v1/index": (302, {})}, "redirect_to": destination + "/api/v1/index"}) as (url, _):
            report = run_fixture(url, ["RAG-002"])
    assert report["error"]["code"] == "redirect_refused" and target["requests"] == []


def test_secret_echo_is_never_persisted():
    with fixture_server({"mutate": lambda value: value.update(answer="Remote error contains " + KEY)}) as (url, _):
        report = run_fixture(url, ["RAG-002"])
    assert report["error"]["code"] == "secret_in_response"
    assert KEY not in json.dumps(report) and report["cases"][0]["result"] is None


def full_report_for_checker():
    seed, seed_hash = evaluation.load_seed(SEED_PATH)
    args = args_for(ids=None, gate="bounded", evidence="real_model")
    # This helper constructs adversarial fixture input to the offline checker.
    # It never constitutes actual model evidence, regardless of its declaration.
    class FixtureClient:
        def __init__(self, *args):
            self.base_url = args[0]

        def request(self, path, payload=None, authenticated=True):
            if payload is None:
                data = {"/health/live": {"status": "live"}, "/health/ready": {"status": "ready"},
                        "/api/v1/index": {"status": "ready_loaded", "ready": True, "indexed_file_count": 1,
                                          "index_revision": REVISION, "needs_reindex": False},
                        "/api/v1/models": {"models": [{"name": MODEL, "available": True}]},
                        "/api/v1/roles": {"roles": [{"id": "archivist"}], "languages": ["ru"], "styles": ["balanced"]}}[path]
                return data, "fixture", "fixture"
            case = next(case for case in seed if case["question"] == payload["question"])
            request_id = "server-eval-" + case["id"]
            data = answer_payload(request_id, answer="; ".join(case["expected_contains"]))
            data["sources"][0]["file"] = case.get("expected_source") or case["expected_sources"][0]
            return data, request_id, request_id

    return seed, seed_hash, args, FixtureClient


def test_historical_collection_and_checker_honor_top_k(monkeypatch):
    seed, seed_hash, args, fake_client = full_report_for_checker()
    args.top_k = 1
    monkeypatch.setattr(evaluation, "V1Client", fake_client)
    report = evaluation.run_evaluation(args, seed, seed_hash, KEY)
    row = report["cases"][0]
    sources = row["result"]["sources"]
    sources.append(dict(sources[0], excerpt="Additional chunk"))
    row["sources_sha256"] = evaluation.digest(sources)
    raw = json.dumps(report).encode()
    result = evaluation.check_quality(report, raw, seed, seed_hash, manual_review(report, raw), MODEL)
    assert result["reasons"] == ["case_contract_failed"]

    original = fake_client.request

    def overfull(self, path, payload=None, authenticated=True):
        value, rid, header = original(self, path, payload, authenticated)
        if payload is not None:
            value["sources"] *= 2
        return value, rid, header

    monkeypatch.setattr(fake_client, "request", overfull)
    bad = evaluation.run_evaluation(args, seed, seed_hash, KEY)
    assert bad["exit_code"] == 2 and bad["summary"]["executed"] == 1
    assert bad["cases"][0]["structural"]["violations"] == ["source_count_exceeds_top_k"]
    assert bad["cases"][0]["result"] is None


@pytest.mark.parametrize("policy", [None, {}, {"top_k": True}, {"top_k": 0}, {"top_k": 51}])
def test_historical_checker_requires_valid_top_k(monkeypatch, policy):
    seed, seed_hash, args, fake_client = full_report_for_checker()
    monkeypatch.setattr(evaluation, "V1Client", fake_client)
    report = evaluation.run_evaluation(args, seed, seed_hash, KEY)
    report["policy"] = None if policy is None else dict(role="archivist", answer_language="ru", **policy)
    raw = json.dumps(report).encode()
    result = evaluation.check_quality(report, raw, seed, seed_hash, manual_review(report, raw), MODEL)
    assert result["reasons"] == ["case_contract_failed"]


def test_full_completeness_manual_unknown_and_exact_report_binding(monkeypatch):
    seed, seed_hash, args, fake_client = full_report_for_checker()
    monkeypatch.setattr(evaluation, "V1Client", fake_client)
    report = evaluation.run_evaluation(args, seed, seed_hash, KEY)
    assert report["summary"]["total"] == report["summary"]["executed"] == 30
    assert report["summary"]["omitted"] == 0 and report["summary"]["factual_passed"] == 0
    raw = json.dumps(report, ensure_ascii=False).encode("utf-8")
    assert evaluation.check_quality(report, raw, seed, seed_hash, {}, MODEL)["exit_code"] == 1
    review = manual_review(report, raw)
    result = evaluation.check_quality(report, raw, seed, seed_hash, review, MODEL)
    assert result["status"] == "passed_with_manual_attestation"  # checker fixture, not a model result.
    assert result["automatically_verified_factual_accuracy"] is False
    review["cases"][1]["verdict"] = "unknown"
    assert "manual_review_failed_or_unknown" in evaluation.check_quality(report, raw, seed, seed_hash, review, MODEL)["reasons"]
    review["cases"][1]["verdict"] = "pass"
    review["report_sha256"] = "0" * 64
    assert evaluation.check_quality(report, raw, seed, seed_hash, review, MODEL)["exit_code"] == 1
    # A filtered four-case report cannot pass, even if it changes summary rates.
    report["cases"] = report["cases"][:4]
    report["summary"].update(executed=30, omitted=0, full_seed_executed=True)
    assert "full_original_seed_required" in evaluation.check_quality(report, raw, seed, seed_hash, review, MODEL)["reasons"]


def test_require_full_rejects_selected_smoke(monkeypatch):
    seed, seed_hash, args, fake_client = full_report_for_checker()
    monkeypatch.setattr(evaluation, "V1Client", fake_client)
    args.case_ids, args.require_full = ["RAG-001", "RAG-002", "RAG-003", "RAG-004"], True
    report = evaluation.run_evaluation(args, seed, seed_hash, KEY)
    assert report["summary"]["selected"] == report["summary"]["executed"] == 4
    assert report["summary"]["omitted"] == 26 and report["exit_code"] == 1
    assert report["error"]["code"] == "partial_seed_not_full_gate"


def test_duplicate_and_unknown_ids_rejected():
    seed, _ = evaluation.load_seed(SEED_PATH)
    for ids in (["missing"], ["RAG-001", "RAG-001"]):
        with pytest.raises(evaluation.EvalError, match="invalid_case_selection"):
            evaluation.select_cases(seed, ids)


def test_cli_key_env_file_reports_and_safe_argument_errors(tmp_path, monkeypatch, capsys):
    report_root = tmp_path / "temp"
    monkeypatch.setattr(evaluation, "REPORT_ROOT", report_root)
    monkeypatch.setenv("LOCALRAG_API_KEY", KEY)
    monkeypatch.delenv("LOCALRAG_API_KEY_FILE", raising=False)
    output = report_root / "fixture.json"
    with fixture_server() as (url, _):
        argv = ["run", "--historical", "--base-url", url, "--model", MODEL, "--evidence-kind", "fixture",
                "--case-id", "RAG-002", "--gate", "bounded", "--output", str(output)]
        assert evaluation.main(argv) == 0
    console = capsys.readouterr()
    assert KEY not in console.out + console.err
    assert "Африку" not in console.out and "sources" not in console.out
    report = json.loads(output.read_text(encoding="utf-8"))
    assert report["evidence"]["kind"] == "fixture" and KEY not in output.read_text(encoding="utf-8")
    key_file = tmp_path / "token"
    key_file.write_text(KEY, encoding="utf-8")
    key_file.chmod(0o600)
    args = args_for()
    args.key_file = str(key_file)
    monkeypatch.delenv("LOCALRAG_API_KEY")
    assert evaluation.load_key(args) == KEY
    with pytest.raises(SystemExit) as error:
        evaluation.main(["run", "--raw-key", KEY])
    assert error.value.code == 2 and KEY not in capsys.readouterr().err
    assert evaluation.main(["run", "--historical", "--model", MODEL, "--evidence-kind", "fixture"]) == 2
    assert "invalid_or_missing_api_key" in capsys.readouterr().err


def test_reports_cannot_write_tracked_or_outside_temp(tmp_path, monkeypatch):
    monkeypatch.setattr(evaluation, "REPORT_ROOT", tmp_path / "temp")
    for output in [tmp_path / "tracked.json", tmp_path / "temp" / ".." / "outside.json"]:
        with pytest.raises(evaluation.EvalError, match="report_must_be_in_ignored_temp"):
            evaluation.write_report(output, {})
    assert not (tmp_path / "tracked.json").exists()


@pytest.mark.parametrize("mutation,reason", [
    (lambda report, review: report.update(model="wrong:model"), "model_and_candidate_required"),
    (lambda report, review: report.update(candidate_ref="not-a-sha"), "model_and_candidate_required"),
    (lambda report, review: report["cases"][0].update(answer_sha256="0" * 64), "case_snapshot_hash_mismatch"),
    (lambda report, review: report["cases"][0]["result"].update(index_revision="idx_wrong"), "case_contract_failed"),
    (lambda report, review: review["cases"][0].update(verdict="fail"), "manual_review_failed_or_unknown"),
    (lambda report, review: review["cases"][0]["evidence"][0].update(file="/private/source"), "manual_review_failed_or_unknown"),
])
def test_offline_gate_rechecks_snapshots_and_manual_evidence(monkeypatch, mutation, reason):
    seed, seed_hash, args, fake_client = full_report_for_checker()
    monkeypatch.setattr(evaluation, "V1Client", fake_client)
    report = evaluation.run_evaluation(args, seed, seed_hash, KEY)
    raw = json.dumps(report).encode()
    review = manual_review(report, raw)
    mutation(report, review)
    result = evaluation.check_quality(report, raw, seed, seed_hash, review, MODEL)
    assert result["exit_code"] == 1 and reason in result["reasons"]


def test_offline_cli_needs_no_key_or_network_and_malformed_input_is_safe(tmp_path, monkeypatch, capsys):
    seed, seed_hash, args, fake_client = full_report_for_checker()
    monkeypatch.setattr(evaluation, "V1Client", fake_client)
    report = evaluation.run_evaluation(args, seed, seed_hash, KEY)
    raw = json.dumps(report).encode()
    report_file, review_file = tmp_path / "report.json", tmp_path / "review.json"
    report_file.write_bytes(raw)
    review_file.write_text(json.dumps(manual_review(report, raw)), encoding="utf-8")
    monkeypatch.delenv("LOCALRAG_API_KEY", raising=False)
    monkeypatch.delenv("LOCALRAG_API_KEY_FILE", raising=False)
    monkeypatch.setattr(evaluation, "V1Client", lambda *args: pytest.fail("offline check made a network client"))
    argv = ["check-quality", "--historical", "--report", str(report_file), "--review-file", str(review_file), "--model", MODEL]
    assert evaluation.main(argv) == 0
    output = capsys.readouterr().out
    assert "passed_with_manual_attestation" in output and "Африку" not in output
    report_file.write_text('{"schema_version": "' + evaluation.SCHEMA + '", "cases": ["' + KEY + '"]}', encoding="utf-8")
    assert evaluation.main(argv) == 1  # Valid JSON, incomplete evidence -> gate failure.
    assert KEY not in capsys.readouterr().out
    report_file.write_text('{"broken":' + KEY, encoding="utf-8")
    assert evaluation.main(argv) == 2
    assert KEY not in capsys.readouterr().err


def test_key_file_env_precedence_and_hash_store_rejection(tmp_path, monkeypatch):
    file = tmp_path / "client-token"
    file.write_text(KEY, encoding="utf-8")
    file.chmod(0o600)
    monkeypatch.setenv("LOCALRAG_API_KEY_FILE", str(file))
    monkeypatch.setenv("LOCALRAG_API_KEY", "wrong-env-fixture-token")
    args = args_for()
    assert evaluation.load_key(args) == KEY
    file.write_text('{"keys":[{"sha256":"not-a-client-token"}]}', encoding="utf-8")
    with pytest.raises(evaluation.EvalError, match="invalid_or_missing_api_key"):
        evaluation.load_key(args)


def test_source_scores_missing_fields_and_synthetic_only_result_are_not_confidence():
    source = answer_payload("server-eval-fixture")["sources"][0]
    assert evaluation.valid_source(source)  # 27.4 is a valid hybrid rank, not confidence.
    source.update(score=None, score_kind=None)
    assert evaluation.valid_source(source)
    del source["score_kind"]
    assert not evaluation.valid_source(source)
    value = answer_payload("server-eval-fixture")
    value["sources"][0].update(synthetic=True, line_start=None, line_end=None, page=None)
    assert "no_extracted_source_content" in evaluation.validate_answer(
        value, MODEL, REVISION, "server-eval-fixture", "server-eval-fixture", "archivist", "ru")


def test_interrupted_run_records_attempted_and_untouched_cases(monkeypatch):
    seed, seed_hash, args, fake_client = full_report_for_checker()
    class InterruptedClient(fake_client):
        def request(self, path, payload=None, authenticated=True):
            if path == "/api/v1/query":
                raise KeyboardInterrupt
            return super().request(path, payload, authenticated)
    monkeypatch.setattr(evaluation, "V1Client", InterruptedClient)
    report = evaluation.run_evaluation(args, seed, seed_hash, KEY)
    assert report["exit_code"] == 130 and report["error"]["code"] == "interrupted"
    assert report["summary"]["executed"] == 1 and report["summary"]["not_executed"] == 29
    assert report["summary"]["factual_passed"] == 0


def test_stdlib_script_help_does_not_import_runtime_or_external_dependencies():
    code = '''import runpy,sys
sys.argv=["server_eval.py","--help"]
try:
 runpy.run_path("scripts/server_eval.py",run_name="__main__")
except SystemExit as exc:
 assert exc.code==0
assert not any(name in sys.modules for name in ("main","app","torch","requests","fastapi","faiss"))
'''
    result = subprocess.run([sys.executable, "-B", "-I", "-S", "-c", code], cwd=evaluation.ROOT,
                            capture_output=True, text=True, timeout=10)
    assert result.returncode == 0, result.stderr


def test_actual_stdlib_cli_roundtrip_is_explicit_fixture_evidence(tmp_path):
    # A standalone script copy gets its own temp anchor outside the Git tree.
    # No production option can redirect the source checkout's REPORT_ROOT.
    script = tmp_path / "standalone" / "scripts" / "server_eval.py"
    script.parent.mkdir(parents=True)
    script.write_bytes(Path(evaluation.__file__).read_bytes())
    output = script.parent.parent / "temp" / ("server-eval-fixture-cli-" + uuid.uuid4().hex + ".json")
    env = {**os.environ, "LOCALRAG_API_KEY": KEY}
    env.pop("LOCALRAG_API_KEY_FILE", None)
    with fixture_server() as (url, state):
        command = [sys.executable, "-B", "-I", "-S", str(script), "run", "--historical", "--base-url", url,
                   "--model", MODEL, "--evidence-kind", "fixture", "--case-id", "RAG-002",
                   "--gate", "bounded", "--seed-file", str(SEED_PATH), "--output", str(output)]
        result = subprocess.run(command, cwd=script.parent.parent, env=env, capture_output=True,
                                text=True, encoding="utf-8", timeout=10)
    assert result.returncode == 0, result.stderr
    assert KEY not in result.stdout + result.stderr and "Африку" not in result.stdout
    report = json.loads(output.read_text(encoding="utf-8"))
    assert report["evidence"]["kind"] == "fixture"
    assert report["summary"]["executed"] == 1 and report["summary"]["omitted"] == 29
    assert len(state["payloads"]) == 1 and KEY not in output.read_text(encoding="utf-8")


@contextmanager
def redirected_directory(link, target, kind):
    """Only create/remove the owned link itself, never its target contents."""
    if kind == "junction":
        if os.name != "nt":
            pytest.skip("NTFS junction regression requires Windows")
        created = subprocess.run(["cmd.exe", "/d", "/c", "mklink", "/J", str(link), str(target)],
                                 capture_output=True, text=True)
        if created.returncode:
            pytest.fail("Could not create the owned Windows junction fixture")
        assert link.lstat().st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT
    else:
        try:
            link.symlink_to(target, target_is_directory=True)
        except OSError as error:
            if os.name == "nt" and getattr(error, "winerror", None) == 1314:
                pytest.skip("Windows symlink privilege unavailable; junction test remains required")
            raise
        assert link.is_symlink()
    try:
        yield link
    finally:
        if kind == "junction":
            link.rmdir()  # Remove just the junction; no recursive target cleanup.
        else:
            link.unlink()


@pytest.mark.parametrize("kind", ["junction", "symlink"])
@pytest.mark.parametrize("location", ["anchor", "ancestor", "child"])
def test_redirected_anchor_or_component_cannot_replace_outside_fixture(tmp_path, monkeypatch, kind, location):
    outside = tmp_path / "protected-docs"
    outside.mkdir()
    protected = outside / "protected.json"
    protected.write_bytes(b"PROTECTED_OUTSIDE_FIXTURE")
    if location == "anchor":
        anchor = tmp_path / "temp"
        link, target, output = anchor, outside, anchor / protected.name
    elif location == "ancestor":
        physical = outside / "project"
        physical.mkdir()
        (physical / "temp").mkdir()
        protected = physical / "temp" / "protected.json"
        protected.write_bytes(b"PROTECTED_OUTSIDE_FIXTURE")
        link, target = tmp_path / "redirected-project", physical
        anchor, output = link / "temp", link / "temp" / protected.name
    else:
        anchor = tmp_path / "temp"
        anchor.mkdir()
        link, target = anchor / "redirected-child", outside
        output = link / protected.name
    monkeypatch.setattr(evaluation, "REPORT_ROOT", anchor)
    with redirected_directory(link, target, kind):
        with pytest.raises(evaluation.EvalError, match="redirected_report"):
            evaluation.validate_output(output)
        with pytest.raises(evaluation.EvalError, match="redirected_report"):
            evaluation.write_report(output, {"must_not_replace": True})
        assert protected.read_bytes() == b"PROTECTED_OUTSIDE_FIXTURE"
        assert not list(protected.parent.glob(".server-eval-*"))


def test_regular_temp_nested_output_and_private_atomic_replacement(tmp_path, monkeypatch):
    anchor = tmp_path / "temp"
    monkeypatch.setattr(evaluation, "REPORT_ROOT", anchor)
    output = anchor / "nested" / "report.json"
    assert evaluation.validate_output(output) == output
    evaluation.write_report(output, {"version": 1})
    assert json.loads(output.read_text()) == {"version": 1}
    evaluation.write_report(output, {"version": 2})
    assert json.loads(output.read_text()) == {"version": 2}
    assert not list(output.parent.glob(".server-eval-*"))
    if os.name == "posix":
        assert stat.S_IMODE(output.stat().st_mode) == 0o600


def test_relative_json_output_stays_in_literal_temp(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    anchor = tmp_path / "temp"
    monkeypatch.setattr(evaluation, "REPORT_ROOT", anchor)
    output = Path("temp") / "nested" / ".." / "relative.json"
    assert evaluation.validate_output(output) == anchor / "relative.json"
    evaluation.write_report(output, {"relative": True})
    assert json.loads((anchor / "relative.json").read_text()) == {"relative": True}


def test_leaf_symlink_cannot_replace_protected_file(tmp_path, monkeypatch):
    anchor = tmp_path / "temp"
    anchor.mkdir()
    outside = tmp_path / "outside.json"
    outside.write_bytes(b"KEEP_OUTSIDE")
    output = anchor / "report.json"
    try:
        output.symlink_to(outside)
    except OSError as error:
        if os.name == "nt" and getattr(error, "winerror", None) == 1314:
            pytest.skip("Windows symlink privilege unavailable; junction tests remain required")
        raise
    monkeypatch.setattr(evaluation, "REPORT_ROOT", anchor)
    try:
        with pytest.raises(evaluation.EvalError, match="redirected_report_path"):
            evaluation.write_report(output, {"must_not_replace": True})
        assert outside.read_bytes() == b"KEEP_OUTSIDE"
    finally:
        output.unlink()


def test_file_anchor_wrong_suffix_sibling_and_traversal_rejected(tmp_path, monkeypatch):
    anchor = tmp_path / "temp"
    monkeypatch.setattr(evaluation, "REPORT_ROOT", anchor)
    for output in (tmp_path / "temp-other" / "report.json", anchor / "../outside.json", anchor / "bad.txt"):
        with pytest.raises(evaluation.EvalError):
            evaluation.write_report(output, {})
    anchor.write_text("FILE_INSTEAD_OF_DIRECTORY")
    with pytest.raises(evaluation.EvalError, match="invalid_report_directory"):
        evaluation.write_report(anchor / "report.json", {})
    assert anchor.read_text() == "FILE_INSTEAD_OF_DIRECTORY"


def test_generic_reparse_metadata_rejected_without_resolving_it(tmp_path, monkeypatch):
    anchor = tmp_path / "temp"
    anchor.mkdir()
    monkeypatch.setattr(evaluation, "REPORT_ROOT", anchor)
    original = Path.lstat

    def marked_reparse(path, *args, **kwargs):
        if path == anchor:
            from types import SimpleNamespace
            return SimpleNamespace(st_mode=stat.S_IFDIR | 0o700, st_file_attributes=0x400)
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "lstat", marked_reparse)
    with pytest.raises(evaluation.EvalError, match="redirected_report_path"):
        evaluation.validate_output(anchor / "report.json")


def test_failed_serialization_preserves_destination_and_cleans_private_temp(tmp_path, monkeypatch):
    anchor = tmp_path / "temp"
    anchor.mkdir()
    monkeypatch.setattr(evaluation, "REPORT_ROOT", anchor)
    output = anchor / "report.json"
    output.write_bytes(b"ORIGINAL_REPORT")
    with pytest.raises(evaluation.EvalError, match="report_write_failed"):
        evaluation.write_report(output, {"unsupported": float("nan")})
    assert output.read_bytes() == b"ORIGINAL_REPORT"
    assert not list(anchor.glob(".server-eval-*"))
