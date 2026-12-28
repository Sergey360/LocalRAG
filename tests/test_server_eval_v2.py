"""Server-v2 adapter fixtures only: no app/model/stand/network execution."""
from contextlib import nullcontext
import copy
from http.client import HTTPMessage, HTTPResponse
import io
import json
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace
from urllib.error import HTTPError

import pytest

from scripts import server_eval as evaluation


KEY = "fixture-server-v2-query-key-not-real-12345"
MODEL = "fixture:model-not-installed"
CANDIDATE = "b" * 40
REVISION = "idx_fixture_v2_30"
ROOT = Path(__file__).resolve().parents[1]
SEED = ROOT / "eval/benchmarks/rag_eval_extended.v2.json"
MANIFEST = ROOT / "eval/benchmarks/rag_eval_extended.v2.manifest.json"


def encoded(value):
    return (json.dumps(value, ensure_ascii=False, indent=2) + "\n").encode("utf-8")


def prepare(tmp_path, approved=False, *, version="v2"):
    """Synthetic approvals/grade evidence NEVER resolve actual source030."""
    seed = json.loads(SEED.with_name(f"rag_eval_extended.{version}.json").read_bytes())
    manifest = json.loads(MANIFEST.with_name(f"rag_eval_extended.{version}.manifest.json").read_bytes())
    packet_dir = tmp_path / "private-packet"
    packet_dir.mkdir()
    for name in manifest["source_packet"]["files"]:
        raw = ("SYNTHETIC FIXTURE NOT ACTUAL SOURCES " + name).encode()
        (packet_dir/name).write_bytes(raw)
        manifest["source_packet"]["files"][name] = evaluation.digest(raw)
    manifest["source_packet"]["sha256"] = evaluation.digest(manifest["source_packet"]["files"])
    if approved:
        seed["cases"][-1].update(grounding_status="supported", unresolved_legacy_predicates=[],
            facts={"all_of":[{"id":"fixture-grade", "any_of":["1 класс"],
                             "equivalence_rationale":"HYPOTHETICAL fixture only, no actual book approval"}]})
        for case, record in zip(seed["cases"], manifest["cases"]):
            record.update(review_status="approved", reviewer="SYNTHETIC source reviewer", grounding_status=case["grounding_status"],
                case_sha256=evaluation.digest(case), question_sha256=evaluation.digest(case["question"].encode()),
                predicates_sha256=evaluation.digest({"facts":case["facts"],"expected_source":case["expected_source"],"expected_sources":case["expected_sources"]}))
        manifest.update(status="approved", approval={"kind":"operator_declared","reviewer":"SYNTHETIC approver"})
    manifest["seed_sha256"] = evaluation.digest(encoded(seed))
    seed_path, manifest_path = tmp_path/"seed.json", tmp_path/"manifest.json"
    seed_path.write_bytes(encoded(seed))
    manifest_path.write_bytes(encoded(manifest))
    corpus = {"schema_version":evaluation.V2_CORPUS_SCHEMA,"model":MODEL,"model_digest":"a"*64,
              "embedding_model":"fixture/embedding-not-installed","embedding_digest":"c"*64,
              "files":[{"file":s["file"],"sha256":s["sha256"],"bytes":1} for s in manifest["sources"]],
              "attestation":{"kind":"operator_declared","reviewer":"SYNTHETIC corpus inventory, not actual files"}}
    corpus_path = tmp_path/"corpus.json"
    corpus_path.write_bytes(encoded(corpus))
    return seed_path, manifest_path, packet_dir, corpus_path


def input_args(paths):
    seed, manifest, packet, corpus = paths
    return ["--seed-file",str(seed),"--benchmark-manifest",str(manifest),
            "--source-packet-dir",str(packet),"--corpus-inventory",str(corpus),"--model",MODEL,
            "--candidate-ref",CANDIDATE,"--index-revision",REVISION]


def argv(paths, *, diagnostic=False, ids=()):
    result = ["run-v2", *input_args(paths), "--evidence-kind", "fixture" if diagnostic else "real_model"]
    if diagnostic: result.append("--diagnostic")
    for id in ids: result += ["--case-id",id]
    return result


def load(paths, diagnostic=False, ids=()):
    args = evaluation.parse_args(argv(paths, diagnostic=diagnostic, ids=ids))
    bundle = evaluation.load_v2_bundle(args)
    corpus, corpus_hash = evaluation.load_v2_corpus(args.corpus_inventory,bundle,MODEL)
    return args,bundle,corpus,corpus_hash


def fake_client(bundle, state):
    """Complete deterministic fake transport; no HTTP sockets."""
    cases = {c["question"]:c for c in bundle.seed["cases"]}
    state.setdefault("paths",[])
    state.setdefault("queries",[])

    class Fake:
        def __init__(self, base_url, key, timeout):
            self.base_url = base_url
            self.index_reads = 0
            state["constructed"] = state.get("constructed",0)+1

        def request(self,path,payload=None,authenticated=True):
            state["paths"].append(path)
            if payload is None:
                count = state.get("index_count", len(bundle.manifest["sources"]))
                index={"status":"ready_loaded","ready":True,"indexed_file_count":count,"index_revision":REVISION,"needs_reindex":False}
                if path=="/api/v1/index":
                    self.index_reads+=1
                    if state.get("changed_index") and self.index_reads>1:index["indexed_file_count"]=count+1
                return {"/health/live":{"status":"live"},"/health/ready":{"status":"ready"},"/api/v1/index":index,
                        "/api/v1/models":{"models":[{"name":MODEL,"available":True}]},
                        "/api/v1/roles":{"roles":[{"id":"archivist"}],"languages":["ru"],"styles":["balanced"]}}[path],"fixture","fixture"
            state["queries"].append(payload)
            if state.get("timeout"): raise evaluation.EvalError("timeout")
            c=cases[payload["question"]]
            rid=state.get("request_id", "server-eval-"+c["id"])
            answer="; ".join(g["any_of"][0] for g in c["facts"]["all_of"]) if c["facts"] else "1 класс"
            file=c["expected_source"]
            value={"request_id":rid,"answer":answer,"model":MODEL,"role":"archivist","role_style":"balanced",
                   "answer_language":"ru","duration_ms":1,"index_revision":REVISION,
                   "sources":[{"file":"books/"+file,"page":1 if file.endswith(".pdf") else None,
                   "line_start":None if file.endswith(".pdf") else 2,"line_end":None if file.endswith(".pdf") else 44,
                   "excerpt":"SYNTHETIC fixture source text, not a private book quotation","synthetic":False,"score":31.0,"score_kind":"hybrid_rank"}]}
            if state.get("mutate"):state["mutate"](value,c)
            return value,rid,rid
    return Fake


def collection(tmp_path,monkeypatch,*,approved=True,diagnostic=False,ids=(),state=None):
    paths=prepare(tmp_path,approved)
    args,bundle,corpus,corpus_hash=load(paths,diagnostic,ids)
    state={} if state is None else state
    monkeypatch.setattr(evaluation,"V1Client",fake_client(bundle,state))
    report=evaluation.run_evaluation_v2(args,bundle,corpus,corpus_hash,KEY)
    return paths,args,bundle,corpus,corpus_hash,report,state


def review_for(report,raw,bundle):
    hashes={s["file"]:s["sha256"] for s in bundle.manifest["sources"]}
    review={"schema_version":evaluation.V2_REVIEW_SCHEMA,"report_sha256":evaluation.digest(raw),
            "identity_sha256":report["identity_sha256"],"seed_sha256":bundle.seed_sha256,
            "manifest_sha256":bundle.manifest_sha256,"source_packet_sha256":bundle.source_packet_sha256,
            "reviewer":"SYNTHETIC fixture reviewer, not actual model review",
            "basis":"operator_attestation_not_automatic_entailment","cases":[]}
    for c,row,record in zip(bundle.seed["cases"],report["cases"],bundle.manifest["cases"]):
        file=c["expected_source"]
        ref=next(e for e in reversed(record["evidence"]) if next(s["file"] for s in bundle.manifest["sources"] if s["id"]==e["source_id"])==file)
        locator={"kind":"pdf","physical_page":ref["physical_page"],"printed_page":ref["printed_page"]} if file.endswith(".pdf") else {"kind":"txt","line_range":ref["line_range"]}
        review["cases"].append({**{k:row[k] for k in ("id","case_sha256","request_sha256","answer_sha256","sources_sha256","result_sha256")},
             "verdict":"pass","covers_entire_answer":True,"assessment":"SYNTHETIC entire-answer fixture attestation only",
             "claims":[{"claim":"SYNTHETIC claim record, not factual source approval","verdict":"supported","note":"SYNTHETIC fixture note",
             "evidence":[{"file":file,"source_sha256":hashes[file],"locator":locator,"note":"SYNTHETIC typed source reference"}]}]})
    return review


def checked(report,bundle,corpus,corpus_hash,review=None,raw=None):
    raw=encoded(report) if raw is None else raw
    review=review_for(report,raw,bundle) if review is None else review
    return evaluation.check_quality_v2(report,raw,bundle,review,model=MODEL,candidate_ref=CANDIDATE,
              policy={"role":"archivist","answer_language":"ru","role_style":"balanced","top_k":6},
              corpus=corpus,corpus_hash=corpus_hash,index_revision=REVISION)


@pytest.mark.parametrize("echoes", [
    ("match",), (), ("match", "match"), ("match", "other"), ("other", "match"),
    ("other",), ("secret",), ("digest",),
])
def test_query_response_id_is_unambiguous_before_saving(tmp_path, monkeypatch, capsys, echoes):
    """Keep urllib's real request and multi-value header semantics, with no socket."""
    paths = prepare(tmp_path)
    ids = ("RAG-001", "RAG-002")
    args, bundle, _, _ = load(paths, diagnostic=True, ids=ids)
    fake = fake_client(bundle, {})(args.base_url, KEY, args.timeout)
    sent = []
    untrusted = {"other": "foreign-private-header", "secret": KEY, "digest": evaluation.digest(KEY.encode()).upper()}

    def respond(request, timeout):
        rid = request.get_header("X-request-id")
        payload = json.loads(request.data) if request.data is not None else None
        value, _, _ = fake.request(request.selector, payload)
        headers = HTTPMessage()
        if payload is not None:
            sent.append(rid)
            value["request_id"] = rid
            for i, echo in enumerate(echoes):
                headers.add_header("X-Request-ID" if i == 0 else "x-request-id", untrusted.get(echo, rid))
        else:
            headers["X-Request-ID"] = rid
        return nullcontext(SimpleNamespace(status=200, headers=headers, read=lambda n: encoded(value)[:n]))

    monkeypatch.setattr(evaluation, "build_opener", lambda *a: SimpleNamespace(open=respond))
    monkeypatch.setattr(evaluation, "REPORT_ROOT", tmp_path/"private-output")
    monkeypatch.setenv("LOCALRAG_API_KEY", KEY)
    monkeypatch.delenv("LOCALRAG_API_KEY_FILE", raising=False)
    output = evaluation.REPORT_ROOT/"report.json"
    code = evaluation.main(argv(paths, diagnostic=True, ids=ids) + ["--output", str(output)])
    console = capsys.readouterr()
    report, raw = evaluation.read_json(output)
    for marker in untrusted.values():
        assert marker.encode() not in raw and marker not in console.out + console.err
    row, following = report["cases"]
    assert row["request_id"] == sent[0] and sent[0].startswith("server-eval-")
    if echoes == ("match",):
        assert code == 3 and len(set(sent)) == 2
        assert row["header_request_id"] == row["result"]["request_id"] == sent[0]
        assert following["header_request_id"] == following["result"]["request_id"] == sent[1]
    else:
        assert code == 2 and report["error"]["code"] == "snapshot_mismatch"
        assert row["header_request_id"] is None and row["result"] is None
        assert row["structural"]["violations"] == ["request_id_mismatch"]
        assert len(sent) == 1 and following["execution"] == "not_run"


def wire_response(body, headers, status=200):
    """Use the same bounded reads as urllib, without opening a socket."""
    stream = io.BytesIO(f"HTTP/1.1 {status} Fixture\r\n{headers}\r\n".encode("ascii") + body)
    response = HTTPResponse(SimpleNamespace(makefile=lambda *_: stream))
    response.begin()
    return response


@pytest.mark.parametrize("stage", ["live", "ready", "index", "model", "role", "after"])
@pytest.mark.parametrize("fault", ["missing", "duplicate", "foreign"])
def test_v2_metadata_requires_the_current_response_id(tmp_path, monkeypatch, capsys, stage, fault):
    """Keep JSON and status valid. Only the response header identifies the wrong exchange."""
    paths = prepare(tmp_path, approved=True)
    args, bundle, corpus, ch = load(paths)
    state = {}
    fake = fake_client(bundle, state)(args.base_url, KEY, args.timeout)
    order = ["live", "ready", "index", "model", "role"] + ["query"] * 30 + ["after"]
    sent = []

    def respond(request, timeout):
        step = order[len(sent)]
        rid = request.get_header("X-request-id")
        sent.append(rid)
        value, _, _ = fake.request(request.selector, json.loads(request.data) if request.data else None)
        if step == "query":
            value["request_id"] = rid
        header = f"x-request-id: {rid}\r\n"
        if step == stage:
            header = {"missing": "", "duplicate": header + f"X-Request-ID: {rid}\r\n",
                      "foreign": "X-Request-ID: PRIVATE_FOREIGN_ID\r\n"}[fault]
        body = encoded(value)
        return wire_response(body, header + f"Content-Length: {len(body)}\r\n")

    monkeypatch.setattr(evaluation, "build_opener", lambda *_: SimpleNamespace(open=respond))
    monkeypatch.setattr(evaluation, "load_key", lambda *_: KEY)
    monkeypatch.setattr(evaluation, "REPORT_ROOT", tmp_path)
    target = tmp_path / "response-id.json"
    code = evaluation.main(argv(paths) + ["--output", str(target)])
    console = capsys.readouterr()
    report, raw = evaluation.read_json(target)
    assert code == report["exit_code"] == 2 and report["error"]["code"] == "request_id_mismatch"
    assert len(set(sent)) == len(sent) == order.index(stage) + 1
    assert "PRIVATE_FOREIGN_ID" not in raw.decode() + console.out + console.err
    assert report["index"]["postflight_snapshot"] is None and report["index"]["postflight_sha256"] is None
    if stage == "after":
        assert report["summary"]["answered"] == report["summary"]["bounded_passed"] == 30
        with pytest.raises(evaluation.EvalError, match="^invalid_v2_schema$"):
            checked(report, bundle, corpus, ch, raw=raw)
    else:
        assert report["preflight"][-1] == {"name": stage, "status": "failed", "error": report["error"]}
        assert not state["queries"] and all(row["execution"] == "not_run" for row in report["cases"])


@pytest.mark.parametrize("phase,attempted,saved", [
    ("live", 0, 0), ("initial-index", 0, 0), ("second-answer", 2, 1), ("final-index", 30, 30),
])
def test_short_http_body_cannot_complete_collection(tmp_path, monkeypatch, capsys, phase, attempted, saved):
    paths = prepare(tmp_path, approved=True)
    args, bundle, corpus, corpus_hash = load(paths)
    state = {}
    fake = fake_client(bundle, state)(args.base_url, KEY, args.timeout)
    responses = []

    def respond(request, timeout):
        payload = json.loads(request.data) if request.data else None
        value, _, _ = fake.request(request.selector, payload)
        rid = request.get_header("X-request-id")
        if payload:
            value["request_id"] = rid
        short = ((phase == "live" and request.selector == "/health/live") or
                 (phase == "initial-index" and request.selector == "/api/v1/index" and fake.index_reads == 1) or
                 (phase == "second-answer" and payload is not None and len(state["queries"]) == 2) or
                 (phase == "final-index" and request.selector == "/api/v1/index" and fake.index_reads == 2))
        if short:
            value["answer" if payload else "extra"] = "PRIVATE_INCOMPLETE"
        # A valid JSON prefix is insufficient when the declared body continues.
        body = encoded(value)
        length = len(body) + (17 if short else 0)
        response = wire_response(body, f"X-Request-ID: {rid}\r\nContent-Length: {length}\r\n")
        responses.append(response)
        return response

    monkeypatch.setattr(evaluation, "build_opener", lambda *_: SimpleNamespace(open=respond))
    monkeypatch.setattr(evaluation, "load_key", lambda *_: KEY)
    monkeypatch.setattr(evaluation, "REPORT_ROOT", tmp_path)
    target = tmp_path / "short-response.json"
    code = evaluation.main(argv(paths) + ["--output", str(target)])
    console = capsys.readouterr()
    report, raw = evaluation.read_json(target)
    assert code == report["exit_code"] == 2 and report["outcome"] == "failed"
    assert report["error"] == {"code": "incomplete_response", "http_status": 200, "api_code": None}
    assert len(state["queries"]) == report["summary"]["executed"] == attempted
    assert report["summary"]["answered"] == saved and report["summary"]["not_executed"] == 30 - attempted
    assert all(r["result"] is not None for r in report["cases"][:saved])
    assert all(r["execution"] == "not_run" for r in report["cases"][attempted:])
    assert all(r.isclosed() for r in responses)
    assert report["index"]["postflight_snapshot"] is None
    assert "PRIVATE_INCOMPLETE" not in raw.decode() + console.out + console.err
    if phase == "second-answer":
        row = report["cases"][1]
        assert row["error"] == report["error"] and row["structural"]["violations"] == ["incomplete_response"]
        assert all(row[field] is None for field in ("result", "result_sha256", "answer_sha256", "sources_sha256"))
        assert state["paths"][-1] == "/api/v1/query"
    elif phase == "final-index":
        # All 30 rows passed. Even a matching synthetic review cannot replace
        # the missing final index snapshot required by check-quality-v2.
        assert report["summary"]["bounded_passed"] == 30
        assert report["index"]["postflight_sha256"] is None
        with pytest.raises(evaluation.EvalError, match="^invalid_v2_schema$"):
            checked(report, bundle, corpus, corpus_hash, raw=raw)
    else:
        assert report["preflight"][-1]["error"] == report["error"]


@pytest.mark.parametrize("headers,body,reason", [
    ("Content-Length: 2\r\n", b"{}", None),
    ("Content-Length: 0002\r\n", b"{}", None),
    ("", b"{}", None),
    ("Transfer-Encoding: chunked\r\n", b"1\r\n{\r\n1\r\n}\r\n0\r\n\r\n", None),
    ("Transfer-Encoding: chunked\r\n", b"2\r\n{}\r\n", "invalid_http_response"),
    ("Content-Length: 2\r\ncontent-length: 7\r\n", b"{}", "invalid_http_response"),
    ("Content-Length: 2\r\nContent-Length: 2\r\n", b"{}", "invalid_http_response"),
    ("Content-Length: 2, 7\r\n", b"{}", "invalid_http_response"),
    ("Content-Length: -1\r\n", b"{}", "invalid_http_response"),
    ("Content-Length: 2\r\nTransfer-Encoding: chunked\r\n", b"2\r\n{}\r\n0\r\n\r\n", "invalid_http_response"),
    ("Transfer-Encoding: chunked\r\nTransfer-Encoding: chunked\r\n", b"2\r\n{}\r\n0\r\n\r\n", "invalid_http_response"),
    ("Transfer-Encoding: gzip\r\n", b"{}", "invalid_http_response"),
    ("Content-Length: 3\r\n", b"{}", "incomplete_response"),
    ("Content-Length: 5000000\r\n", b"{}", "response_too_large"),
    ("", b"{}" + b" " * (evaluation.MAX_RESPONSE - 2), None),
    ("", b"{}" + b" " * (evaluation.MAX_RESPONSE - 1), "response_too_large"),
], ids=["length", "leading-zeros", "close", "chunked", "short-chunked", "conflict", "duplicate",
        "combined", "negative", "mixed", "duplicate-chunked", "unsupported-transfer",
        "short", "over-limit", "at-limit", "extra-byte"])
def test_http_response_framing(monkeypatch, headers, body, reason):
    response = wire_response(body, headers)
    monkeypatch.setattr(evaluation, "build_opener", lambda *_: SimpleNamespace(open=lambda *a, **k: response))
    client = evaluation.V1Client("http://fixture.invalid", KEY, 1)
    if reason:
        with pytest.raises(evaluation.EvalError) as caught:
            client.request("/health/live", authenticated=False)
        assert caught.value.code == reason
    else:
        assert client.request("/health/live", authenticated=False)[0] == {}
    assert response.isclosed()


@pytest.mark.parametrize("length,actual,expected", [
    (100, 100, "model_unavailable"), (117, 100, None), (4096, 4096, "model_unavailable"), (4097, 4097, None),
])
def test_api_error_code_requires_complete_body(monkeypatch, length, actual, expected):
    body = b'{"error":{"code":"model_unavailable","message":"PRIVATE_ERROR"}}'.ljust(actual)
    response = wire_response(body, f"Content-Length: {length}\r\n", status=503)

    def reject(request, timeout):
        raise HTTPError(request.full_url, 503, "Fixture", response.headers, response)

    monkeypatch.setattr(evaluation, "build_opener", lambda *_: SimpleNamespace(open=reject))
    with pytest.raises(evaluation.EvalError) as caught:
        evaluation.V1Client("http://fixture.invalid", KEY, 1).request("/api/v1/query", {})
    assert caught.value.as_dict() == {"code": "http_error", "http_status": 503, "api_code": expected}
    assert response.isclosed()


@pytest.mark.parametrize("field,foreign", [("role", "other"), ("role_style", "other"), ("answer_language", "en")])
def test_query_policy_mismatch_stops_collection(tmp_path, monkeypatch, field, foreign):
    *_, report, state = collection(tmp_path, monkeypatch, approved=False, diagnostic=True,
        ids=("RAG-001", "RAG-002"), state={"mutate": lambda value, case: value.update({field: foreign})})
    row, following = report["cases"]
    assert row["structural"]["violations"] == ["query_policy_mismatch"] and row["result"] is None
    assert len(state["queries"]) == 1 and following["execution"] == "not_run"
    assert report["exit_code"] == 2 and report["error"]["code"] == "snapshot_mismatch"


def append_source(value, filename, *, synthetic=False):
    source = dict(value["sources"][0], file=filename, excerpt="PRIVATE_ADDITIONAL_EXCERPT",
                  synthetic=synthetic, page=None, line_start=None, line_end=None)
    value["sources"].append(source)


@pytest.mark.parametrize("fault,reason", [
    ("unknown", "source_not_in_corpus"),
    ("case", "source_not_in_corpus"),
    ("synthetic", "source_not_in_corpus"),
    ("two_paths", "ambiguous_source_path"),
    ("changed_path", "ambiguous_source_path"),
    ("more_files", "source_count_exceeds_index"),
    ("source_locator_txt", "source_locator_mismatch"),
    ("source_locator_pdf", "source_locator_mismatch"),
])
def test_collection_checks_every_source_against_corpus(tmp_path, monkeypatch, fault, reason):
    # The first two questions have the same expected file. The third is a control.
    args, bundle, corpus, ch = load(prepare(tmp_path), diagnostic=True, ids=("RAG-001", "RAG-002", "RAG-004"))
    other_file = next(s["file"] for s in corpus["files"] if s["file"] != bundle.seed["cases"][0]["expected_source"])

    def mutate(value, case):
        if case["id"] != "RAG-002":
            return
        value["answer"] += " PRIVATE_UNBOUND_ANSWER"
        name = case["expected_source"]
        if fault == "changed_path":
            value["sources"][0]["file"] = "other/" + name
        elif fault == "two_paths":
            append_source(value, "a/" + other_file)
            append_source(value, "b/" + other_file)
        elif fault == "source_locator_txt":
            value["sources"][0]["page"] = 3
        elif fault == "source_locator_pdf":
            pdf = next(s["file"] for s in corpus["files"] if s["file"].endswith(".pdf"))
            append_source(value, "books/" + pdf)
            value["sources"][-1].update(line_start=1, line_end=2)
        else:
            extra = {"case": name.swapcase(), "more_files": other_file}.get(fault, "private/unlisted.txt")
            append_source(value, extra, synthetic=fault == "synthetic")

    state = {"mutate": mutate}
    if fault == "more_files":
        state["index_count"] = 1
    monkeypatch.setattr(evaluation, "V1Client", fake_client(bundle, state))
    report = evaluation.run_evaluation_v2(args, bundle, corpus, ch, KEY)
    assert report["exit_code"] == 2 and report["error"]["code"] == "snapshot_mismatch"
    first, rejected, following = report["cases"]
    assert first["result"] and len(state["queries"]) == 2 and following["execution"] == "not_run"
    assert rejected["structural"] == {"status": "failed", "violations": [reason]}
    assert rejected["result"] is None and rejected["sources_sha256"] is None
    assert report["summary"]["total"] == 30 and report["summary"]["answered"] == 1
    assert b"PRIVATE_" not in encoded(report) and b"private/unlisted.txt" not in encoded(report)


@pytest.mark.parametrize("suffix,page,start,end,valid", [
    (".txt", 7, None, None, False),
    (".txt", 7, 1, 2, False),
    (".pdf", None, 2, 2, False),
    (".pdf", None, 2, 4, False),
    (".pdf", 3, 2, 4, True),
    (".txt", None, None, None, True),
    (".pdf", None, None, None, True),
])
def test_offline_source_locator_with_matching_hashes(tmp_path, monkeypatch, suffix, page, start, end, valid):
    _, _, bundle, corpus, ch, report, _ = collection(tmp_path, monkeypatch)
    row, case = next((r, c) for r, c in zip(report["cases"], bundle.seed["cases"])
                     if c["expected_source"].endswith(suffix))
    result = row["result"]
    result["sources"][0].update(page=page, line_start=start, line_end=end)
    row["sources_sha256"] = evaluation.digest(result["sources"])
    row["result_sha256"] = evaluation.digest(result)
    assert row["bounded"] == evaluation.v2_bounded(case, result)
    assert report["summary"]["bounded_passed"] == 30
    outcome = checked(report, bundle, corpus, ch)
    if valid:
        assert outcome["exit_code"] == 0
    else:
        assert outcome["exit_code"] == 1 and outcome["reasons"] == ["source_locator_mismatch"]


def test_index_larger_than_corpus_stops_before_first_question(tmp_path, monkeypatch):
    args, bundle, corpus, ch = load(prepare(tmp_path), diagnostic=True, ids=("RAG-001",))
    state = {"index_count": len(corpus["files"]) + 1}
    monkeypatch.setattr(evaluation, "V1Client", fake_client(bundle, state))
    report = evaluation.run_evaluation_v2(args, bundle, corpus, ch, KEY)
    assert report["exit_code"] == 2 and report["error"]["code"] == "index_count_exceeds_corpus"
    assert report["preflight"][-1]["name"] == "index" and report["preflight"][-1]["status"] == "failed"
    assert state["paths"] == ["/health/live", "/health/ready", "/api/v1/index"] and not state["queries"]
    assert report["cases"][0]["execution"] == "not_run"


def test_declared_extra_sources_and_repeated_chunks_are_valid(tmp_path, monkeypatch):
    paths = prepare(tmp_path, approved=True)
    inventory = json.loads(paths[3].read_bytes())
    inventory["files"].append({"file": "notes.txt", "bytes": 7, "sha256": "a" * 64})
    paths[3].write_bytes(encoded(inventory))
    args, bundle, corpus, ch = load(paths)

    def mutate(value, case):
        append_source(value, value["sources"][0]["file"], synthetic=True)
        append_source(value, "extras/notes.txt")

    state = {"mutate": mutate}
    monkeypatch.setattr(evaluation, "V1Client", fake_client(bundle, state))
    report = evaluation.run_evaluation_v2(args, bundle, corpus, ch, KEY)
    assert report["exit_code"] == 0 and len(state["queries"]) == 30
    assert all(len(row["result"]["sources"]) == 3 for row in report["cases"])
    assert checked(report, bundle, corpus, ch)["exit_code"] == 0


@pytest.mark.parametrize("kind", ["metadata", "whitespace", "later_passage"])
def test_expected_source_needs_its_own_passage(tmp_path, monkeypatch, kind):
    _, _, bundle, corpus, ch, report, _ = collection(tmp_path, monkeypatch)
    row = report["cases"][0]
    case = bundle.seed["cases"][0]
    value = row["result"]
    expected = value["sources"][0]
    passage = expected.copy()
    other = next(r["result"]["sources"][0] for r in report["cases"]
                 if r["result"]["sources"][0]["file"] != expected["file"])
    if kind == "whitespace":
        expected["excerpt"] = " \t\r\n"
    else:
        expected.update(synthetic=True, page=None, line_start=None, line_end=None,
                        excerpt="PRIVATE filename hint")
    value["sources"].append(other.copy())
    if kind == "later_passage":
        value["sources"].append(passage)
    row["sources_sha256"] = evaluation.digest(value["sources"])
    row["result_sha256"] = evaluation.digest(value)
    assert row["bounded"] == evaluation.v2_bounded(case, value)
    assert report["summary"]["bounded_passed"] == 30
    result = checked(report, bundle, corpus, ch)
    if kind == "later_passage":
        assert result["exit_code"] == 0
    else:
        assert result["exit_code"] == 1
        assert result["reasons"] == ["expected_source_without_content"]


def test_collection_preserves_filename_hit_for_offline_rejection(tmp_path, monkeypatch, capsys):
    paths = prepare(tmp_path, approved=True)
    args, bundle, corpus, ch = load(paths)
    first = bundle.seed["cases"][0]
    other = next(s["file"] for s in corpus["files"] if s["file"] not in first["expected_sources"])

    def mutate(value, case):
        if case["id"] == first["id"]:
            value["sources"][0].update(synthetic=True, page=None, line_start=None, line_end=None)
            append_source(value, "books/" + other)

    state = {"mutate": mutate}
    monkeypatch.setattr(evaluation, "V1Client", fake_client(bundle, state))
    report = evaluation.run_evaluation_v2(args, bundle, corpus, ch, KEY)
    assert len(state["queries"]) == report["summary"]["bounded_passed"] == 30
    assert report["outcome"] == "collected_pending_manual_review"
    raw = encoded(report)
    saved, review = tmp_path / "report.json", tmp_path / "review.json"
    saved.write_bytes(raw)
    review.write_bytes(encoded(review_for(report, raw, bundle)))
    assert evaluation.main(["check-quality-v2", *input_args(paths), "--report", str(saved),
                            "--review-file", str(review)]) == 1
    console = capsys.readouterr()
    assert json.loads(console.out)["reasons"] == ["expected_source_without_content"]
    assert not console.err and "PRIVATE" not in console.out and saved.read_bytes() == raw


def test_source_bindings_are_local_to_each_report(tmp_path, monkeypatch):
    args, bundle, corpus, ch = load(prepare(tmp_path), diagnostic=True, ids=("RAG-001", "RAG-002"))
    for folder in ("edition-a", "edition-b"):
        def mutate(value, case):
            name = folder + "/" + case["expected_source"]
            value["sources"][0]["file"] = name
            append_source(value, name)

        state = {"mutate": mutate, "index_count": 1}
        monkeypatch.setattr(evaluation, "V1Client", fake_client(bundle, state))
        report = evaluation.run_evaluation_v2(args, bundle, corpus, ch, KEY)
        assert report["exit_code"] == 3 and report["summary"]["answered"] == 2
        assert all(len(row["result"]["sources"]) == 2 for row in report["cases"])


@pytest.mark.parametrize("fault,reason", [
    ("unknown", "source_not_in_corpus"),
    ("synthetic", "source_not_in_corpus"),
    ("changed_path", "ambiguous_source_path"),
    ("few", "source_count_exceeds_index"),
    ("many", "index_count_exceeds_corpus"),
])
def test_offline_gate_rechecks_corpus_even_with_matching_hashes(tmp_path, monkeypatch, fault, reason):
    _, _, bundle, corpus, ch, report, _ = collection(tmp_path, monkeypatch)
    row = report["cases"][1]
    value = row["result"]
    if fault in ("few", "many"):
        index = report["index"]
        for stage in ("preflight", "postflight"):
            snapshot = index[stage + "_snapshot"]
            snapshot["indexed_file_count"] = 1 if fault == "few" else len(corpus["files"]) + 1
            index[stage + "_sha256"] = evaluation.digest(snapshot)
        report["identity"]["index_snapshot_sha256"] = index["preflight_sha256"]
        report["identity_sha256"] = evaluation.digest(report["identity"])
    elif fault == "changed_path":
        value["sources"][0]["file"] = "other/" + bundle.seed["cases"][1]["expected_source"]
    else:
        append_source(value, "private/unlisted.txt", synthetic=fault == "synthetic")
    row["sources_sha256"] = evaluation.digest(value["sources"])
    row["result_sha256"] = evaluation.digest(value)
    # The frozen matcher's filename hit and all hashes still agree.
    assert row["bounded"] == evaluation.v2_bounded(bundle.seed["cases"][1], value)
    outcome = checked(report, bundle, corpus, ch)
    assert outcome["exit_code"] == 1 and outcome["reasons"] == [reason]


def test_collection_counts_chunks_against_explicit_top_k(tmp_path, monkeypatch):
    paths = prepare(tmp_path)
    args, bundle, corpus, ch = load(paths, diagnostic=True, ids=("RAG-001", "RAG-002", "RAG-004"))
    args.top_k = 1

    def mutate(value, case):
        if case["id"] == "RAG-002":
            append_source(value, value["sources"][0]["file"], synthetic=True)

    state = {"mutate": mutate}
    monkeypatch.setattr(evaluation, "V1Client", fake_client(bundle, state))
    report = evaluation.run_evaluation_v2(args, bundle, corpus, ch, KEY)
    first, excess, following = report["cases"]
    assert first["result"] is not None
    assert excess["structural"]["violations"] == ["source_count_exceeds_top_k"]
    assert excess["result"] is None and "PRIVATE_ADDITIONAL_EXCERPT" not in json.dumps(report)
    assert [query["top_k"] for query in state["queries"]] == [1, 1]
    assert following["execution"] == "not_run"
    assert report["exit_code"] == 2 and report["error"]["code"] == "snapshot_mismatch"


@pytest.mark.parametrize("count", [6, 7])
def test_offline_gate_rechecks_top_k_even_with_matching_hashes(tmp_path, monkeypatch, count):
    _, _, bundle, corpus, ch, report, _ = collection(tmp_path, monkeypatch)
    row = report["cases"][0]
    value = row["result"]
    assert row["request"]["top_k"] == 6
    for i in range(1, count):
        value["sources"].append(dict(value["sources"][0], excerpt=f"Chunk {i}"))
    row["sources_sha256"] = evaluation.digest(value["sources"])
    row["result_sha256"] = evaluation.digest(value)
    assert row["bounded"] == evaluation.v2_bounded(bundle.seed["cases"][0], value)
    outcome = checked(report, bundle, corpus, ch)
    if count == 6:
        assert outcome["exit_code"] == 0
    else:
        assert outcome["exit_code"] == 1 and outcome["reasons"] == ["source_count_exceeds_top_k"]
        # A modified row cannot redefine the limit from the expected policy.
        row["request"]["top_k"] = count
        row["request_sha256"] = evaluation.digest(row["request"])
        outcome = checked(report, bundle, corpus, ch)
        assert outcome["reasons"] == ["case_request_identity_mismatch", "source_count_exceeds_top_k"]


def test_reused_query_id_aborts_collection(tmp_path, monkeypatch):
    *_, report, state = collection(tmp_path, monkeypatch, approved=False, diagnostic=True,
        ids=("RAG-001", "RAG-002", "RAG-004"), state={"request_id": "server-eval-shared"})
    first, duplicate, following = report["cases"]
    assert first["result"] is not None and duplicate["result"] is None
    assert duplicate["structural"]["violations"] == ["duplicate_request_id"]
    assert len(state["queries"]) == 2 and following["execution"] == "not_run"
    assert report["exit_code"] == 2 and report["error"]["code"] == "snapshot_mismatch"


def test_offline_gate_rejects_reused_query_id_even_with_updated_hashes(tmp_path, monkeypatch):
    _, _, bundle, corpus, ch, report, _ = collection(tmp_path, monkeypatch)
    first, second = report["cases"][:2]
    second["request_id"] = second["header_request_id"] = second["result"]["request_id"] = first["request_id"]
    second["result_sha256"] = evaluation.digest(second["result"])
    # checked() creates a fresh synthetic attestation bound to the modified report.
    result = checked(report, bundle, corpus, ch)
    assert result["exit_code"] == 1 and result["reasons"] == ["duplicate_request_id"]


@pytest.mark.parametrize("stage,patch", [
    ("index", {"status": []}),
    ("model", {"models": [{"name": MODEL, "available": True}, {"name": MODEL, "available": False}]}),
    ("model", {"models": [{"name": MODEL, "available": True}, {"name": "other", "available": 0}]}),
    ("role", {"roles": [{"id": "archivist"}, {"id": "archivist", "custom": True}]}),
    ("role", {"roles": [{"id": "archivist"}, {}]}),
    ("role", {"languages": "not-russian"}),
    ("role", {"languages": {"ru": False}}),
    ("role", {"languages": None}),
    ("role", {"styles": "unbalanced"}),
    ("role", {"styles": ["balanced", False]}),
], ids=["index-type", "conflicting-model", "availability-type", "duplicate-role", "missing-id",
        "language-substring", "language-object", "language-null", "style-substring", "style-type"])
def test_invalid_preflight_is_recorded_before_first_question(tmp_path, monkeypatch, stage, patch):
    args, bundle, corpus, ch = load(prepare(tmp_path), diagnostic=True, ids=("RAG-001",))
    state = {}
    endpoint = {"index": "/api/v1/index", "model": "/api/v1/models", "role": "/api/v1/roles"}[stage]

    class Malformed(fake_client(bundle, state)):
        def request(self, path, *args, **kwargs):
            value, rid, header = super().request(path, *args, **kwargs)
            if path == endpoint:
                value.update(patch, extra="PRIVATE_METADATA")
            return value, rid, header

    monkeypatch.setattr(evaluation, "V1Client", Malformed)
    report = evaluation.run_evaluation_v2(args, bundle, corpus, ch, KEY)
    assert report["exit_code"] == 2 and report["error"]["code"] == stage + "_not_ready"
    assert report["preflight"][-1] == {"name": stage, "status": "failed", "error": report["error"]}
    assert state["paths"][-1] == endpoint and not state["queries"]
    assert report["summary"]["total"] == 30 and report["cases"][0]["execution"] == "not_run"
    assert b"PRIVATE_METADATA" not in encoded(report)


def test_preflight_honors_explicit_choice_among_multiple_models_and_roles():
    values = {
        "/health/live": {"status": "live"},
        "/health/ready": {"status": "ready"},
        "/api/v1/index": {"status": "ready_loaded", "ready": True, "indexed_file_count": 1,
                          "index_revision": REVISION, "needs_reindex": False},
        "/api/v1/models": {"default_model": "base", "models": [
            {"name": "base", "available": True}, {"name": "other", "available": False},
            {"name": MODEL, "available": True, "extra": 1}]},
        "/api/v1/roles": {"default_role": "analyst", "roles": [
            {"id": "analyst", "name": "Analyst", "custom": False},
            {"id": "custom-review_1", "name": "Reviewer", "custom": True}],
            "languages": ["en", "ru"], "styles": ["concise", "balanced"]},
    }
    client = SimpleNamespace(request=lambda path, **kwargs: (values[path], "fixture", "fixture"))
    checks = []
    assert evaluation.preflight(client, MODEL, "custom-review_1", "ru", REVISION, checks) == REVISION
    assert len(checks) == 5 and all(c["status"] == "passed" for c in checks)


@pytest.mark.parametrize("role", ["Operator.Name", "-role", "a" * 65])
def test_role_must_be_a_v1_query_id_before_input_or_client_access(tmp_path, monkeypatch, capsys, role):
    paths = [tmp_path / name for name in ("seed", "manifest", "packet", "corpus")]
    monkeypatch.setattr(evaluation, "load_v2_bundle", lambda *_: pytest.fail("opened inputs for invalid role"))
    with pytest.raises(SystemExit) as caught:
        evaluation.main(argv(paths, diagnostic=True) + ["--role=" + role])
    assert caught.value.code == 2 and role not in capsys.readouterr().err
    policy = {"role": role, "answer_language": "ru", "role_style": "balanced", "top_k": 6}
    with pytest.raises(evaluation.EvalError, match="invalid_v2_expected_identity"):
        evaluation.validate_v2_expected(MODEL, CANDIDATE, policy, "a" * 64, REVISION)


@pytest.mark.parametrize("version", ["v2", "v3"])
def test_source_preflight_blocks_before_key_or_network(tmp_path, monkeypatch, capsys, version):
    paths=prepare(tmp_path, version=version)
    monkeypatch.setattr(evaluation,"load_key",lambda *a:pytest.fail("source preflight accessed a key"))
    monkeypatch.setattr(evaluation,"V1Client",lambda *a:pytest.fail("source preflight constructed a client"))
    monkeypatch.delenv("LOCALRAG_API_KEY",raising=False)
    monkeypatch.delenv("LOCALRAG_API_KEY_FILE",raising=False)
    assert evaluation.main(argv(paths))==2
    assert "benchmark_not_approved_for_qualification" in capsys.readouterr().err


def test_edition_packet_size_bound_applies_to_private_page(tmp_path, monkeypatch):
    paths = prepare(tmp_path, version="v3")
    monkeypatch.setattr(evaluation, "MAX_REPORT", 1024)
    (paths[2] / "S05-p005.png").write_bytes(b"x" * 1025)
    with pytest.raises(evaluation.EvalError, match="input_too_large"):
        evaluation.load_v2_bundle(evaluation.parse_args(argv(paths)))


@pytest.mark.parametrize("mode", ["qualification", "diagnostic", "historical"])
def test_server_keeps_previous_report_before_loading_key(tmp_path, monkeypatch, capsys, mode):
    paths = prepare(tmp_path, True)
    target = tmp_path / "private-results.json"
    target.write_bytes(b"earlier report")
    monkeypatch.setattr(evaluation, "REPORT_ROOT", tmp_path)
    monkeypatch.setattr(evaluation, "load_key", lambda *_: pytest.fail("read key despite occupied output"))
    monkeypatch.setattr(evaluation, "V1Client", lambda *_: pytest.fail("unexpected client"))
    command = (["run", "--historical", "--model", MODEL, "--evidence-kind", "fixture"]
               if mode == "historical" else argv(paths, diagnostic=mode == "diagnostic"))
    assert evaluation.main(command + ["--output", str(target)]) == 2
    log = capsys.readouterr()
    assert not log.out and json.loads(log.err)["error"]["code"] == "report_output_exists"
    assert target.name not in log.err and target.read_bytes() == b"earlier report"


@pytest.mark.parametrize("timeout", [True, False])
def test_server_late_output_conflict_preserves_both_reports(tmp_path, monkeypatch, capsys, timeout):
    paths = prepare(tmp_path, True)
    _, bundle, corpus, corpus_hash = load(paths)
    target = tmp_path / "private-results.json"
    state = {"timeout": timeout}
    original = fake_client(bundle, state)

    class ConcurrentWriter(original):
        def request(self, path, payload=None, authenticated=True):
            if payload is not None and not state["queries"]:
                with target.open("xb") as stream:
                    stream.write(b"other writer")
            return super().request(path, payload, authenticated)

    monkeypatch.setattr(evaluation, "V1Client", ConcurrentWriter)
    monkeypatch.setattr(evaluation, "REPORT_ROOT", tmp_path)
    monkeypatch.setattr(evaluation, "load_key", lambda *_: KEY)
    code = evaluation.main(argv(paths) + ["--output", str(target)])
    log = capsys.readouterr()
    assert target.read_bytes() == b"other writer"
    assert code == 2 and not log.out
    error = json.loads(log.err)["error"]
    assert error["code"] == "report_output_conflict"
    assert target.name not in log.err and KEY not in log.err
    recovered, = tmp_path.glob(".server-eval-*.json")
    assert error["recovery_file"] == recovered.name
    report, raw = evaluation.read_json(recovered)
    assert len(state["queries"]) == (1 if timeout else 30)
    if timeout:
        assert report["error"]["code"] == "timeout"
        assert report["summary"]["not_executed"] == 29
    else:
        assert checked(report, bundle, corpus, corpus_hash, raw=raw)["exit_code"] == 0


def test_explicit_diagnostic_subset_never_qualifies(tmp_path,monkeypatch):
    _,_,bundle,corpus,corpus_hash,report,state=collection(tmp_path,monkeypatch,approved=False,diagnostic=True,ids=["RAG-002"])
    assert report["exit_code"]==3 and report["outcome"]=="diagnostic_collected"
    assert not report["qualification_eligible"] and not report["source_preflight"]["approved"]
    assert report["summary"]["total"]==30 and report["summary"]["omitted"]==29 and report["summary"]["factual_unknown"]==30
    assert len(state["queries"])==1
    assert all(p.startswith(("/health/","/api/v1/")) for p in state["paths"])
    with pytest.raises(evaluation.EvalError,match="v2_case_coverage_mismatch"):
        checked(report,bundle,corpus,corpus_hash)


def test_full_diagnostic_preserves_unknown030_denominator(tmp_path,monkeypatch):
    _,_,bundle,corpus,corpus_hash,report,state=collection(tmp_path,monkeypatch,approved=False,diagnostic=True)
    assert report["summary"]["executed"]==30 and len(state["queries"])==30
    assert report["cases"][-1]["bounded"]["status"]=="unknown"
    assert not checked(report,bundle,corpus,corpus_hash)["exit_code"]==0


def test_synthetic_qualifying_collection_and_typed_review_not_real_quality(tmp_path,monkeypatch):
    _,_,bundle,corpus,corpus_hash,report,_=collection(tmp_path,monkeypatch)
    assert report["schema_version"]==evaluation.V2_SCHEMA and report["exit_code"]==0
    assert report["outcome"]=="collected_pending_manual_review" and report["factual_grounding"]["status"]=="unknown"
    for row in report["cases"]:
        assert row["answer_sha256"]==evaluation.digest(row["result"]["answer"].encode())
        assert row["request_sha256"]==evaluation.digest(row["request"])
    result=checked(report,bundle,corpus,corpus_hash)
    assert result["status"]=="passed_with_manual_attestation" and result["exit_code"]==0
    assert not result["automatically_verified_factual_accuracy"] and result["resource_approval"]=="not_granted"


def test_offline_cli_identifies_exact_review_and_shared_inputs(tmp_path, monkeypatch, capsys):
    paths, _, bundle, corpus, _, report, _ = collection(tmp_path, monkeypatch)
    report_path, review_path = tmp_path / "report.json", tmp_path / "review.json"
    raw_report = encoded(report)
    report_path.write_bytes(raw_report)
    args = ["check-quality-v2", *input_args(paths), "--report", str(report_path),
            "--review-file", str(review_path)]
    monkeypatch.setattr(evaluation, "V1Client", lambda *a: pytest.fail("offline check constructed client"))
    monkeypatch.setattr(evaluation, "load_key", lambda *a: pytest.fail("offline check loaded a key"))
    review = review_for(report, raw_report, bundle)
    alternate = dict(review, reviewer="SYNTHETIC second reviewer")
    raw_reviews = [encoded(review), encoded(alternate), encoded(alternate).replace(b"\n", b"\r\n")]
    decisions = []
    for raw in raw_reviews:
        review_path.write_bytes(raw)
        assert evaluation.main(args) == 0
        console = capsys.readouterr()
        assert not console.err and "SYNTHETIC" not in console.out and KEY not in console.out
        decisions.append(json.loads(console.out))
    assert decisions[0] != decisions[1]
    assert [d["review_sha256"] for d in decisions] == [evaluation.digest(raw) for raw in raw_reviews]
    for decision in decisions:
        assert decision == dict(decisions[0], review_sha256=decision["review_sha256"])
        assert decision["report_sha256"] == evaluation.digest(raw_report)
        assert decision["candidate"] == CANDIDATE
        assert decision["model_sha256"] == corpus["model_digest"]
        assert decision["benchmark"] == {
            "seed_sha256": evaluation.digest(paths[0].read_bytes()),
            "manifest_sha256": evaluation.digest(paths[1].read_bytes()),
            "source_packet_sha256": bundle.source_packet_sha256,
        }

    args[args.index("--candidate-ref") + 1] = "e" * 40
    assert evaluation.main(args) == 1
    rejected = json.loads(capsys.readouterr().out)
    assert "run_identity_mismatch" in rejected["reasons"]
    assert not {"candidate", "model_sha256", "benchmark", "review_sha256"} & rejected.keys()


def test_offline_cli_hashes_checked_bytes_even_if_paths_change(tmp_path, monkeypatch, capsys):
    paths, _, bundle, _, _, report, _ = collection(tmp_path, monkeypatch)
    report_path, review_path = tmp_path / "report.json", tmp_path / "review.json"
    raw_report = encoded(report)
    raw_review = encoded(review_for(report, raw_report, bundle))
    report_path.write_bytes(raw_report)
    review_path.write_bytes(raw_review)
    read_json = evaluation.read_json

    def replace_after_read(path, *args, **kwargs):
        result = read_json(path, *args, **kwargs)
        if Path(path) in (report_path, review_path):
            Path(path).write_bytes(b"{}")
        return result

    monkeypatch.setattr(evaluation, "read_json", replace_after_read)
    assert evaluation.main(["check-quality-v2", *input_args(paths), "--report", str(report_path),
                            "--review-file", str(review_path)]) == 0
    result = json.loads(capsys.readouterr().out)
    assert report_path.read_bytes() == review_path.read_bytes() == b"{}"
    assert result["report_sha256"] == evaluation.digest(raw_report)
    assert result["review_sha256"] == evaluation.digest(raw_review)


@pytest.mark.parametrize("mutation",["empty","drop","duplicate","reorder"])
def test_case_coverage_forgery_never_full(tmp_path,monkeypatch,mutation):
    _,_,bundle,corpus,ch,report,_=collection(tmp_path,monkeypatch)
    if mutation=="empty":report["cases"]=[]
    if mutation=="drop":report["cases"].pop()
    if mutation=="duplicate":report["cases"][-1]=copy.deepcopy(report["cases"][0])
    if mutation=="reorder":report["cases"].reverse()
    report["summary"].update(executed=30,bounded_passed=30,full_seed_executed=True)
    with pytest.raises(evaluation.EvalError,match="coverage"):
        checked(report,bundle,corpus,ch)


@pytest.mark.parametrize("mutation",["summary","bool_count","case_hash","request","request_hash","answer_hash","source_hash","result_hash",
                                    "bounded","structural","candidate","model","policy","corpus","preflight","index_hash","source_preflight","outcome"])
def test_recompute_refuses_forged_identity_snapshots_and_summaries(tmp_path,monkeypatch,mutation):
    _,_,bundle,corpus,ch,report,_=collection(tmp_path,monkeypatch)
    row=report["cases"][0]
    if mutation=="summary":report["summary"]["executed"]=999
    if mutation=="bool_count":report["summary"]["factual_passed"]=False
    if mutation=="case_hash":row["case_sha256"]="0"*64
    if mutation=="request":row["request"]["question"]="another question"
    if mutation=="request_hash":row["request_sha256"]="0"*64
    if mutation=="answer_hash":row["answer_sha256"]="0"*64
    if mutation=="source_hash":row["sources_sha256"]="0"*64
    if mutation=="result_hash":row["result_sha256"]="0"*64
    if mutation=="bounded":row["bounded"]["hit_ratio"]=0
    if mutation=="structural":row["structural"]["violations"]=["invented"]
    if mutation=="candidate":report["identity"]["candidate_ref"]="c"*40
    if mutation=="model":report["identity"]["model"]="other:model"
    if mutation=="policy":report["identity"]["policy"]["top_k"]=True
    if mutation=="corpus":report["corpus_snapshot"]["model_digest"]="0"*64
    if mutation=="preflight":report["preflight"][0]["status"]="failed"
    if mutation=="index_hash":report["index"]["preflight_sha256"]="0"*64
    if mutation=="source_preflight":report["source_preflight"]["approved"]=False
    if mutation=="outcome":report["outcome"]="passed"
    assert checked(report,bundle,corpus,ch)["exit_code"]==1


def test_raw_report_binding_cannot_be_resigned_by_mutating_python_dict(tmp_path,monkeypatch):
    _,_,bundle,corpus,ch,report,_=collection(tmp_path,monkeypatch)
    raw=encoded(report)
    review=review_for(report,raw,bundle)
    report["created_at"]="2026-10-15T00:00:00+00:00"
    result=checked(report,bundle,corpus,ch,review,raw)
    assert "report_raw_identity_mismatch" in result["reasons"]


@pytest.mark.parametrize("target",["schema","report_hash","identity","seed","manifest","packet","reviewer","drop","order","case_hash","request_hash","answer_hash","source_hash","result_hash","unknown","coverage","negative","pdf_lines","pdf_bool","source_sha","source_name","empty_claims"])
def test_manual_review_is_typed_bound_and_whole_answer(tmp_path,monkeypatch,target):
    _,_,bundle,corpus,ch,report,_=collection(tmp_path,monkeypatch)
    raw=encoded(report)
    review=review_for(report,raw,bundle)
    item=review["cases"][3]
    ref=item["claims"][0]["evidence"][0]
    if target=="schema":review["schema_version"]="localrag.model-eval-review.v2"
    if target=="report_hash":review["report_sha256"]="0"*64
    if target=="identity":review["identity_sha256"]="0"*64
    if target=="seed":review["seed_sha256"]="0"*64
    if target=="manifest":review["manifest_sha256"]="0"*64
    if target=="packet":review["source_packet_sha256"]="0"*64
    if target=="reviewer":review["reviewer"]=""
    if target=="drop":review["cases"].pop()
    if target=="order":review["cases"].reverse()
    if target=="case_hash":item["case_sha256"]="0"*64
    if target=="request_hash":item["request_sha256"]="0"*64
    if target=="answer_hash":item["answer_sha256"]="0"*64
    if target=="source_hash":item["sources_sha256"]="0"*64
    if target=="result_hash":item["result_sha256"]="0"*64
    if target=="unknown":item.update(verdict="unknown",assessment="Missing evidence; unknown")
    if target=="coverage":item["covers_entire_answer"]=False
    if target=="negative":item["claims"][0]["verdict"]="contradicted"
    if target=="pdf_lines":ref["locator"]={"kind":"txt","line_range":[1,2]}
    if target=="pdf_bool":ref["locator"]["physical_page"]=True
    if target=="source_sha":ref["source_sha256"]="0"*64
    if target=="source_name":ref["file"]="C:/secret.pdf"
    if target=="empty_claims":item["claims"]=[]
    assert checked(report,bundle,corpus,ch,review,raw)["exit_code"]==1


def test_known_wrong_added_fact_requires_negative_or_unknown_manual_review(tmp_path,monkeypatch):
    def wrong(value,c):
        if c["id"]=="RAG-002":value["answer"]="Айболит поехал в Африку. Волки верхом на кобыле повезли его."
    _,_,bundle,corpus,ch,report,_=collection(tmp_path,monkeypatch,state={"mutate":wrong})
    assert report["cases"][1]["bounded"]["passed"]
    raw=encoded(report)
    review=review_for(report,raw,bundle)
    item=review["cases"][1]
    item.update(verdict="fail",assessment="Added transport claim contradicts the source.")
    item["claims"][0].update(claim="Wolves ride the mare",verdict="contradicted",note="Jackal and wolves are separate source actors.")
    assert checked(report,bundle,corpus,ch,review,raw)["exit_code"]==1
    item.update(verdict="unknown",covers_entire_answer=False,assessment="Source not fully checked")
    item["claims"][0].update(verdict="unknown",evidence=[],note="Needed source unavailable; no approval.")
    assert checked(report,bundle,corpus,ch,review,raw)["exit_code"]==1


def test_index_snapshot_change_without_new_revision_invalidates_collection(tmp_path,monkeypatch):
    *_,report,state=collection(tmp_path,monkeypatch,state={"changed_index":True})
    assert report["exit_code"]==2 and report["error"]["code"]=="index_snapshot_changed"


@pytest.mark.parametrize("when", ["before", "after"])
def test_v2_index_change_signal_cannot_be_cancelled_by_a_false_flag(tmp_path, monkeypatch, when):
    args, bundle, corpus, ch = load(prepare(tmp_path, approved=True))
    state = {}

    class ChangedIndex(fake_client(bundle, state)):
        def request(self, path, *args, **kwargs):
            value, rid, header = super().request(path, *args, **kwargs)
            if path == "/api/v1/index" and self.index_reads == (1 if when == "before" else 2):
                value.update(status="changes_detected", ready=True, needs_reindex=False)
            return value, rid, header

    monkeypatch.setattr(evaluation, "V1Client", ChangedIndex)
    report = evaluation.run_evaluation_v2(args, bundle, corpus, ch, KEY)
    assert report["exit_code"] == 2 and report["error"]["code"] == "index_not_ready"
    assert report["summary"]["answered"] == len(state["queries"]) == (0 if when == "before" else 30)
    assert report["index"]["postflight_snapshot"] is None


@pytest.mark.parametrize("status", ["ready_loaded", "ready_ask", "changes_detected"])
def test_v2_checker_requires_a_clean_index_even_when_all_hashes_match(tmp_path, monkeypatch, status):
    _, _, bundle, corpus, ch, report, _ = collection(tmp_path, monkeypatch)
    index = report["index"]
    for phase in ("preflight", "postflight"):
        snapshot = index[phase + "_snapshot"]
        snapshot.update(status=status, ready=True, needs_reindex=False)
        index[phase + "_sha256"] = evaluation.digest(snapshot)
    report["identity"]["index_snapshot_sha256"] = index["preflight_sha256"]
    report["identity_sha256"] = evaluation.digest(report["identity"])
    result = checked(report, bundle, corpus, ch)
    if status == "changes_detected":
        assert result["exit_code"] == 1 and result["reasons"] == ["index_snapshot_mismatch"]
    else:
        assert result["exit_code"] == 0


def test_timeout_aborts_without_retry_and_preserves_not_run(tmp_path,monkeypatch):
    *_,report,state=collection(tmp_path,monkeypatch,state={"timeout":True})
    assert len(state["queries"])==1 and report["summary"]["executed"]==1
    assert report["summary"]["not_executed"]==29 and report["exit_code"]==2


def test_secret_echo_and_untrusted_extra_fields_not_persisted(tmp_path,monkeypatch):
    *_,report,state=collection(tmp_path,monkeypatch,state={"mutate":lambda v,c:v.update(extra=KEY)})
    assert report["error"]["code"]=="secret_in_response" and KEY not in json.dumps(report)
    assert report["cases"][0]["result"] is None


def test_secret_in_settings_rejected_before_client_creation(tmp_path,monkeypatch):
    paths=prepare(tmp_path,True)
    args,bundle,corpus,ch=load(paths)
    args.base_url="http://"+KEY+".invalid"
    monkeypatch.setattr(evaluation,"V1Client",lambda *a:pytest.fail("secret setting reached client"))
    with pytest.raises(evaluation.EvalError,match="secret_in_request_settings"):
        evaluation.run_evaluation_v2(args,bundle,corpus,ch,KEY)


def test_interrupted_v2_collection_preserves_attempted_and_untouched_cases(tmp_path,monkeypatch):
    def interrupted(value,case):raise KeyboardInterrupt
    *_,report,state=collection(tmp_path,monkeypatch,state={"mutate":interrupted})
    assert report["exit_code"]==130 and report["error"]["code"]=="interrupted"
    assert len(state["queries"])==1 and report["summary"]["not_executed"]==29


def test_unknown_review_can_record_missing_evidence_without_fake_pdf_lines(tmp_path,monkeypatch):
    _,_,bundle,corpus,ch,report,_=collection(tmp_path,monkeypatch)
    raw=encoded(report)
    review=review_for(report,raw,bundle)
    item=review["cases"][3]
    item.update(verdict="unknown",covers_entire_answer=False,assessment="PDF not available for this claim")
    item["claims"][0].update(verdict="unknown",evidence=[],note="PDF page not inspected; actual claim remains unknown")
    assert checked(report,bundle,corpus,ch,review,raw)["reasons"]==["manual_review_failed_or_unknown"]


@pytest.mark.parametrize("raw",[b'{"x":1,"x":2}',b'{"x":NaN}',b'{"x":Infinity}',b'{"x":1e999}'])
def test_all_json_inputs_strict_duplicate_and_nonfinite(tmp_path,raw):
    path=tmp_path/"bad.json"
    path.write_bytes(raw)
    with pytest.raises(evaluation.EvalError,match="invalid_input_file"):evaluation.read_json(path)


@pytest.mark.parametrize("mutation",["wrong_model","file_hash","bool_bytes","absolute_path","duplicate"])
def test_corpus_declaration_rejected_before_network(tmp_path,monkeypatch,mutation):
    paths=prepare(tmp_path)
    args,bundle,_,_=load(paths,True)
    corpus=json.loads(paths[3].read_bytes())
    if mutation=="wrong_model":corpus["model"]="wrong:model"
    if mutation=="file_hash":corpus["files"][0]["sha256"]="0"*64
    if mutation=="bool_bytes":corpus["files"][0]["bytes"]=True
    if mutation=="absolute_path":corpus["files"][0]["file"]="C:/secret"
    if mutation=="duplicate":corpus["files"].append(copy.deepcopy(corpus["files"][0]))
    paths[3].write_bytes(encoded(corpus))
    with pytest.raises(evaluation.EvalError):evaluation.load_v2_corpus(paths[3],bundle,MODEL)


def test_cli_diagnostic_is_safe_external_fixture_output_and_offline_check(tmp_path,monkeypatch,capsys):
    paths=prepare(tmp_path,True)
    args,bundle,_,_=load(paths,True)
    state={}
    monkeypatch.setattr(evaluation,"V1Client",fake_client(bundle,state))
    monkeypatch.setattr(evaluation,"REPORT_ROOT",tmp_path/"private-output")
    monkeypatch.setenv("LOCALRAG_API_KEY",KEY)
    monkeypatch.delenv("LOCALRAG_API_KEY_FILE",raising=False)
    output=tmp_path/"private-output"/"report.json"
    assert evaluation.main(argv(paths,diagnostic=True)+["--output",str(output)])==3
    report,raw=evaluation.read_json(output)
    assert KEY not in output.read_text(encoding="utf-8")
    console=capsys.readouterr()
    assert KEY not in console.out+console.err and "Чуковский" not in console.out
    review_path=tmp_path/"review.json"
    review_path.write_bytes(encoded(review_for(report,raw,bundle)))
    monkeypatch.setattr(evaluation,"V1Client",lambda *a:pytest.fail("offline check constructed client"))
    check_args=["check-quality-v2",*input_args(paths),"--report",str(output),"--review-file",str(review_path)]
    assert evaluation.main(check_args)==1
    assert "nonqualifying_evidence" in capsys.readouterr().out
    output.write_bytes(b'{"summary":1,"summary":2}')
    assert evaluation.main(check_args)==2


def test_legacy_cli_is_explicit_and_cross_protocol_refused(tmp_path,monkeypatch,capsys):
    monkeypatch.setattr(evaluation,"V1Client",lambda *a:pytest.fail("implicit legacy network"))
    assert evaluation.main(["run","--model",MODEL,"--evidence-kind","fixture"])==2
    assert "explicit_historical_mode_required" in capsys.readouterr().err
    _,_,bundle,corpus,ch,report,_=collection(tmp_path,monkeypatch)
    report["schema_version"]="localrag.model-eval.v2"
    with pytest.raises(evaluation.EvalError,match="wrong_server_v2_protocol"):checked(report,bundle,corpus,ch)


def test_v2_help_is_stdlib_only_and_not_api_v2():
    script=ROOT/"scripts/server_eval.py"
    code="import runpy,sys; sys.argv=[sys.argv[1],'run-v2','--help'];\ntry: runpy.run_path(sys.argv[0],run_name='__main__')\nexcept SystemExit as e: assert e.code==0\nassert not any(n in sys.modules for n in ['app','main','torch','fastapi','requests','benchmark_contract'])"
    result=subprocess.run([sys.executable,"-B","-I","-S","-c",code,str(script)],cwd=ROOT,capture_output=True,text=True)
    assert result.returncode==0,result.stderr
    assert "--diagnostic" in result.stdout


@pytest.mark.parametrize("target",["candidate","model","boolean_top_k","language","role","corpus_hash","revision","corpus_bytes"])
def test_direct_checker_does_not_trust_cli_to_typecheck_expected_identity(tmp_path,monkeypatch,target):
    _,_,bundle,corpus,ch,report,_=collection(tmp_path,monkeypatch)
    raw=encoded(report)
    review=review_for(report,raw,bundle)
    kwargs={"model":MODEL,"candidate_ref":CANDIDATE,"policy":{"role":"archivist","answer_language":"ru","role_style":"balanced","top_k":6},
            "corpus":copy.deepcopy(corpus),"corpus_hash":ch,"index_revision":REVISION}
    if target=="candidate":kwargs["candidate_ref"]="not-a-sha"
    if target=="model":kwargs["model"]=True
    if target=="boolean_top_k":kwargs["policy"]["top_k"]=True
    if target=="language":kwargs["policy"]["answer_language"]="unsupported"
    if target=="role":kwargs["policy"]["role"]="bad role"
    if target=="corpus_hash":kwargs["corpus_hash"]="nan"
    if target=="revision":kwargs["index_revision"]=None
    if target=="corpus_bytes":kwargs["corpus"]["files"][0]["bytes"]=True
    with pytest.raises(evaluation.EvalError):
        evaluation.check_quality_v2(report,raw,bundle,review,**kwargs)
