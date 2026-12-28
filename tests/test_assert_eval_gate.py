"""Synthetic evidence only: no source approval, model, index, or app bootstrap."""
import copy
from concurrent.futures import ThreadPoolExecutor
import html
from io import BytesIO
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from types import SimpleNamespace
from urllib.parse import parse_qs

import pytest

from scripts import assert_eval_gate as gate
from scripts import benchmark_contract as contract
from scripts import model_eval
from scripts import server_eval

ROOT = Path(__file__).resolve().parents[1]
SEED = ROOT / "eval/benchmarks/rag_eval_extended.v2.json"
MANIFEST = ROOT / "eval/benchmarks/rag_eval_extended.v2.manifest.json"


def encoded(value):
    return (json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False) + "\n").encode()


def write(path, value):
    path.write_bytes(encoded(value))
    return path


@pytest.fixture
def synthetic(tmp_path):
    """Hypothetical source approval ONLY; never resolves the real unknown030."""
    seed, manifest = gate.read_json(SEED), gate.read_json(MANIFEST)
    seed["cases"][-1].update(grounding_status="supported", unresolved_legacy_predicates=[],
        facts={"all_of": [{"id": "synthetic", "any_of": ["SYNTHETIC grade"],
            "equivalence_rationale": "SYNTHETIC fixture, not a real book claim"}]})
    manifest.update(status="approved", approval={"kind": "operator_declared", "reviewer": "SYNTHETIC"})
    packet = tmp_path / "packet"
    packet.mkdir()
    for name in manifest["source_packet"]["files"]:
        raw = ("SYNTHETIC NOT ACTUAL SOURCE APPROVAL " + name).encode()
        (packet / name).write_bytes(raw)
        manifest["source_packet"]["files"][name] = gate.sha(raw)
    manifest["source_packet"]["sha256"] = gate.sha(gate.canonical(manifest["source_packet"]["files"]))
    for case, record in zip(seed["cases"], manifest["cases"]):
        predicate = {"facts": case["facts"], "expected_source": case["expected_source"], "expected_sources": case["expected_sources"]}
        record.update(review_status="approved", reviewer="SYNTHETIC", grounding_status=case["grounding_status"],
            case_sha256=gate.sha(gate.canonical(case)), question_sha256=gate.sha(case["question"].encode()),
            predicates_sha256=gate.sha(gate.canonical(predicate)))
    manifest["seed_sha256"] = gate.sha(encoded(seed))
    seed_path, manifest_path = write(tmp_path / "seed.json", seed), write(tmp_path / "manifest.json", manifest)
    bundle = contract.load_benchmark(seed_path, manifest_path, source_packet_dir=packet)
    binding = {"schema_version": gate.BINDING_SCHEMA, "candidate": "a" * 40, "model": "SYNTHETIC-model",
        "model_sha256": "b" * 64, "corpus_sha256": "c" * 64, "index_revision": "SYNTHETIC-revision",
        "index_policy_sha256": "d" * 64}
    rows = []
    for case in seed["cases"]:
        answer = " ".join(group["any_of"][0] for group in case["facts"]["all_of"])
        name = case["expected_source"]
        locator = "page 1 | lines 1-2" if name.lower().endswith(".pdf") else "lines 1-2"
        block = f"<pre>[source: {html.escape(name)} | {locator}]\ncontext</pre>"
        body = ('<textarea id="answer">' + html.escape(answer) + '</textarea>' +
                block * 5).encode()
        snapshot = gate.byte_snapshot(body)
        snapshot.update(binding_sha256=gate.sha(gate.canonical(binding)), index_revision=binding["index_revision"], truncated=False)
        answer, contexts, files = gate.extract_evidence(body.decode())
        rows.append({"id": case["id"], "question": case["question"], "response": snapshot,
            "answer": gate.text_snapshot(answer), "contexts": [gate.text_snapshot(c) for c in contexts],
            "source_files": files, "bounded": contract.match_case(case, answer, files), "latency_ms": 1})
    runtime = gate.byte_snapshot(gate.canonical({"web_eval_binding": binding}))
    report = {"schema_version": gate.REPORT_SCHEMA, "protocol": "web-html", "collection": "qualification",
        "run_id": "SYNTHETIC-run", "benchmark": gate.benchmark_identity(bundle), "binding": binding,
        "runtime_pre": runtime, "runtime_post": copy.deepcopy(runtime), "ordered_case_ids": list(bundle.case_ids),
        "selected_case_ids": list(bundle.case_ids), "executed_case_ids": list(bundle.case_ids), "omitted_case_ids": [],
        "cases": rows, "summary": gate.summarize(rows), "complete": True, "truncated": False, "factual_status": "unknown",
        "runtime_attestation": "verified", "collection_errors": []}
    review = {"schema_version": gate.REVIEW_SCHEMA, "report_sha256": gate.sha(encoded(report)),
        "run_id": report["run_id"], "benchmark": report["benchmark"], "binding_sha256": gate.sha(gate.canonical(binding)),
        "reviewer": "SYNTHETIC named reviewer", "cases": []}
    sources = {s["id"]: s for s in manifest["sources"]}
    for row, record in zip(rows, manifest["cases"]):
        locator = copy.deepcopy(record["evidence"][0])
        locator.update(source_sha256=sources[locator["source_id"]]["sha256"], note="SYNTHETIC whole-answer evidence")
        review["cases"].append({"id": row["id"], "answer_sha256": row["answer"]["sha256"], "verdict": "passed",
            "whole_answer_checked": True, "unsupported_assertions": [], "note": "SYNTHETIC review, not real source approval", "evidence": [locator]})
    return {"bundle": bundle, "binding": binding, "report": report, "review": review,
            "seed_path": seed_path, "manifest_path": manifest_path, "packet": packet, "tmp": tmp_path}


def web_metadata(binding):
    return {"web_eval_binding": binding, "service_name": "localrag", "app_env": "qa",
            "app_instance_id": "instance-a", "app_release": "v1", "version": "1",
            "build_date_utc": "2026-10-01", "embedding_model": "embed:one", "docs_path": "/srv/Books",
            "model_apis": {"answer": "", "embedding": "search.invalid"},
            "default_model": "other:default", "embedding_runtime": {"loaded": False}}


def set_runtime_snapshots(fixture, before, after):
    report = fixture["report"]
    report["runtime_pre"] = gate.byte_snapshot(gate.canonical(before))
    report["runtime_post"] = gate.byte_snapshot(gate.canonical(after))
    fixture["review"]["report_sha256"] = gate.sha(encoded(report))


def check(fixture):
    report_path = write(fixture["tmp"] / "report.json", fixture["report"])
    review_path = write(fixture["tmp"] / "review.json", fixture["review"])
    return gate.check_quality(report_path, review_path, fixture["bundle"], fixture["binding"])


def test_synthetic_full_thirty_review_can_qualify_only_the_fixture(synthetic):
    assert check(synthetic)["strict_passed"] == 30
    assert len(synthetic["report"]["cases"][0]["contexts"]) == 5
    assert not contract.release_preflight(contract.load_benchmark(SEED, MANIFEST))["approved"]


@pytest.mark.parametrize("model,selectable", [
    ("registry.example:5000/org/Test_1.2:tag-a", True),
    ("fixture bad tag", False),
    ("fixture/model:1 ", False),
    ("fixture/model:1,other:default", False),
])
def test_reviewed_model_must_be_selectable_by_web_form(synthetic, model, selectable, monkeypatch, capsys):
    # Keep both observations, all 30 responses and the independent review consistent.
    # A tag the form cannot select must fail even when there is no digest mismatch.
    binding = dict(synthetic["binding"], model=model)
    synthetic["binding"] = binding
    report, review = synthetic["report"], synthetic["review"]
    report["binding"] = binding
    review["binding_sha256"] = gate.sha(gate.canonical(binding))
    for row in report["cases"]:
        row["response"]["binding_sha256"] = review["binding_sha256"]
    metadata = web_metadata(binding)
    set_runtime_snapshots(synthetic, metadata, metadata)

    if selectable:
        assert check(synthetic)["strict_passed"] == 30
    else:
        with pytest.raises(gate.WebEvidenceError, match="Invalid Web model name"):
            check(synthetic)
    tmp = synthetic["tmp"]
    monkeypatch.setattr(sys, "argv", ["checker", "--report", str(tmp / "report.json"),
        "--review", str(tmp / "review.json"), "--model", model, "--candidate", binding["candidate"],
        "--runtime-binding", str(write(tmp / "binding.json", binding)), "--topk", "6",
        "--seed-file", str(synthetic["seed_path"]), "--benchmark-manifest", str(synthetic["manifest_path"]),
        "--source-packet-dir", str(synthetic["packet"])])
    status = gate.main()
    output = capsys.readouterr()
    if selectable:
        assert status == 0 and not output.err
        result = json.loads(output.out)
        assert result["model"] == model and result["quality"] == "passed"
        assert result["review_sha256"] == gate.sha(encoded(review))
    else:
        assert status == 1 and not output.out
        assert output.err.strip() == "Web quality gate rejected: Invalid Web model name"


@pytest.mark.parametrize("field", [
    "service_name", "app_env", "app_instance_id", "app_release", "version", "build_date_utc",
    "embedding_model", "default_model", "docs_path", "missing", "added", "invalid", "dynamic", "windows",
    "model_apis", "missing_apis", "incomplete_apis",
])
def test_web_quality_compares_application_metadata_even_with_valid_review(synthetic, field):
    before = web_metadata(synthetic["binding"])
    after = {**before, "embedding_runtime": {"loaded": True}}
    if field == "windows":
        before["docs_path"], after["docs_path"] = r"D:\Books", "d:/books/"
    elif field == "missing":
        del after["embedding_model"]
    elif field == "added":
        del before["app_instance_id"]
    elif field == "invalid":
        before["version"] = after["version"] = False
    elif field == "model_apis":
        after[field] = {"answer": "", "embedding": "PRIVATE-OTHER-INSTANCE"}
    elif field == "missing_apis":
        del after["model_apis"]
    elif field == "incomplete_apis":
        before["model_apis"] = after["model_apis"] = {"answer": ""}
    elif field != "dynamic":
        after[field] = "/srv/books" if field == "docs_path" else "PRIVATE-OTHER-INSTANCE"
    set_runtime_snapshots(synthetic, before, after)
    if field in {"windows", "dynamic"}:
        assert check(synthetic)["strict_passed"] == 30
    else:
        with pytest.raises(gate.WebEvidenceError, match="Web application") as error:
            check(synthetic)
        assert "PRIVATE-OTHER-INSTANCE" not in str(error.value)


def test_web_result_uses_exact_checked_bytes_even_if_paths_change(synthetic, monkeypatch, capsys):
    report = write(synthetic["tmp"] / "report.json", synthetic["report"])
    review = write(synthetic["tmp"] / "review.json", synthetic["review"])
    binding = write(synthetic["tmp"] / "binding.json", synthetic["binding"])
    expected = {p: gate.sha(p.read_bytes()) for p in (report, review)}
    original = Path.read_bytes

    def replace_after_read(path):
        raw = original(path)
        if path in expected:
            path.write_bytes(b"{}")
        return raw

    monkeypatch.setattr(Path, "read_bytes", replace_after_read)
    monkeypatch.setattr(sys, "argv", ["checker", "--report", str(report), "--review", str(review),
        "--runtime-binding", str(binding), "--candidate", synthetic["binding"]["candidate"],
        "--model", synthetic["binding"]["model"], "--topk", "6", "--seed-file", str(synthetic["seed_path"]),
        "--benchmark-manifest", str(synthetic["manifest_path"]), "--source-packet-dir", str(synthetic["packet"])])
    assert gate.main() == 0
    result = json.loads(capsys.readouterr().out)
    assert original(report) == original(review) == b"{}"
    assert result["report_sha256"] == expected[report]
    assert result["review_sha256"] == expected[review]


@pytest.mark.parametrize("mutation", [
    "empty", "missing", "duplicate", "reorder", "partial", "selected", "executed", "omitted",
    "schema", "server", "protocol", "diagnostic", "complete", "truncated", "factual",
    "seed", "manifest", "packet", "contract", "candidate", "model", "model_digest", "corpus", "policy", "revision",
    "runtime_missing", "runtime_stale", "response_hash", "response_revision", "response_binding", "response_truncated",
    "answer", "answer_hash", "contexts", "context_hash", "source_files", "bounded", "question", "case_id", "latency_bool", "latency_string",
    "summary_total", "summary_strict", "summary_loose", "summary_hit", "summary_latency", "summary_bool", "summary_string", "summary_nan", "summary_inf", "availability", "errors",
])
def test_report_rejects_bad_coverage_identity_snapshots_and_metrics(synthetic, mutation):
    report = synthetic["report"]
    row = report["cases"][0]
    if mutation == "empty": report["cases"] = []
    elif mutation == "missing": report["cases"].pop()
    elif mutation == "duplicate": report["cases"][1] = copy.deepcopy(row)
    elif mutation == "reorder": report["cases"].reverse()
    elif mutation == "partial": report["executed_case_ids"] = report["executed_case_ids"][:1]
    elif mutation in {"selected", "executed"}: report[mutation + "_case_ids"].reverse()
    elif mutation == "omitted": report["omitted_case_ids"] = ["RAG-030"]
    elif mutation in {"schema", "server"}: report["schema_version"] = "localrag.server-eval.v2" if mutation == "server" else "legacy"
    elif mutation == "protocol": report["protocol"] = "server-json"
    elif mutation == "diagnostic": report["collection"] = "diagnostic"
    elif mutation == "complete": report["complete"] = 1
    elif mutation == "truncated": report["truncated"] = True
    elif mutation == "factual": report["factual_status"] = "passed"
    elif mutation == "availability": report["runtime_attestation"] = "unavailable"
    elif mutation == "errors": report["collection_errors"] = ["collection failed"]
    elif mutation in {"seed", "manifest", "packet"}: report["benchmark"][{"seed": "seed_sha256", "manifest": "manifest_sha256", "packet": "source_packet_sha256"}[mutation]] = "e" * 64
    elif mutation == "contract": report["benchmark"]["contract_version"] = "2"
    elif mutation in {"candidate", "model", "model_digest", "corpus", "policy", "revision"}:
        # Keep independently expected binding immutable.
        report["binding"] = copy.deepcopy(report["binding"])
        key = {"candidate": "candidate", "model": "model", "model_digest": "model_sha256", "corpus": "corpus_sha256", "policy": "index_policy_sha256", "revision": "index_revision"}[mutation]
        report["binding"][key] = "e" * (40 if key == "candidate" else 64)
    elif mutation == "runtime_missing": report["runtime_pre"] = gate.byte_snapshot(b'{}')
    elif mutation == "runtime_stale": report["runtime_post"] = gate.byte_snapshot(gate.canonical({"web_eval_binding": {**synthetic["binding"], "index_revision": "stale"}}))
    elif mutation.startswith("response_"):
        key = {"response_hash": "sha256", "response_revision": "index_revision", "response_binding": "binding_sha256", "response_truncated": "truncated"}[mutation]
        row["response"][key] = True if mutation == "response_truncated" else "e" * 64
    elif mutation == "answer": row["answer"]["text"] = "tampered"
    elif mutation == "answer_hash": row["answer"]["sha256"] = "e" * 64
    elif mutation == "contexts": row["contexts"] = row["contexts"][:3]
    elif mutation == "context_hash": row["contexts"][0]["sha256"] = "e" * 64
    elif mutation == "source_files": row["source_files"] = []
    elif mutation == "bounded": row["bounded"]["matched_count"] = True
    elif mutation == "question": row["question"] = "different"
    elif mutation == "case_id": row["id"] = "RAG-030"
    elif mutation.startswith("latency_"): row["latency_ms"] = True if mutation == "latency_bool" else "1"
    else:
        key = {"summary_total": "total", "summary_strict": "strict_pass_rate", "summary_loose": "loose_pass_rate", "summary_hit": "avg_answer_hit_ratio", "summary_latency": "avg_latency_ms"}.get(mutation, "strict_pass_rate")
        report["summary"][key] = {"summary_bool": True, "summary_string": "1.0", "summary_nan": float("nan"), "summary_inf": float("inf")}.get(mutation, 0)
    with pytest.raises((ValueError, TypeError)):
        gate.verify_report(report, synthetic["bundle"], synthetic["binding"])


@pytest.mark.parametrize("mutation", ["missing", "reorder", "duplicate", "schema", "server", "report", "run", "benchmark", "binding", "reviewer", "answer", "verdict", "whole", "unsupported", "note", "evidence", "source", "source_hash", "pdf_lines", "page_bool", "txt_page", "lines_reverse"])
def test_manual_review_is_required_for_every_whole_answer(synthetic, mutation):
    review = synthetic["review"]
    item = review["cases"][0]
    if mutation == "missing": review["cases"].pop()
    elif mutation == "reorder": review["cases"].reverse()
    elif mutation == "duplicate": review["cases"][1] = copy.deepcopy(item)
    elif mutation in {"schema", "server"}: review["schema_version"] = "localrag.server-eval-review.v2"
    elif mutation == "report": review["report_sha256"] = "e" * 64
    elif mutation == "run": review["run_id"] = "stale"
    elif mutation == "benchmark": review["benchmark"] = {}
    elif mutation == "binding": review["binding_sha256"] = "e" * 64
    elif mutation == "reviewer": review["reviewer"] = ""
    elif mutation == "answer": item["answer_sha256"] = "e" * 64
    elif mutation == "verdict": item["verdict"] = "unknown"
    elif mutation == "whole": item["whole_answer_checked"] = 1
    elif mutation == "unsupported": item["unsupported_assertions"] = ["Unsupported mare/wolves assertion"]
    elif mutation == "note": item["note"] = ""
    elif mutation == "evidence": item["evidence"] = []
    elif mutation == "source": item["evidence"][0]["source_id"] = "missing"
    elif mutation == "source_hash": item["evidence"][0]["source_sha256"] = "e" * 64
    elif mutation in {"pdf_lines", "page_bool"}:
        item = review["cases"][3]
        item["evidence"][0].update(physical_page=True if mutation == "page_bool" else None,
                                   line_range=None if mutation == "page_bool" else [1, 2])
    elif mutation == "txt_page": item["evidence"][0].update(physical_page=1, line_range=None)
    elif mutation == "lines_reverse": item["evidence"][0]["line_range"] = [4, 1]
    with pytest.raises(gate.WebEvidenceError):
        check(synthetic)


def test_extra_false_answer_can_have_hits_but_not_factual_pass(synthetic):
    row = synthetic["report"]["cases"][1]
    raw = gate.snapshot_bytes(row["response"], response=True).decode().replace('</textarea>', ' wolves rode the mare</textarea>')
    snapshot = gate.byte_snapshot(raw.encode())
    snapshot.update({key: row["response"][key] for key in ("binding_sha256", "index_revision", "truncated")})
    row["response"] = snapshot
    answer, contexts, files = gate.extract_evidence(raw)
    row.update(answer=gate.text_snapshot(answer), bounded=contract.match_case(synthetic["bundle"].seed["cases"][1], answer, files))
    assert row["bounded"]["passed"]
    synthetic["review"]["report_sha256"] = gate.sha(encoded(synthetic["report"]))
    synthetic["review"]["cases"][1].update(answer_sha256=row["answer"]["sha256"], verdict="failed", unsupported_assertions=["Unsupported extra assertion"])
    with pytest.raises(gate.WebEvidenceError): check(synthetic)


def test_body_internal_expected_source_cannot_qualify_full_report(synthetic):
    """Exact root shape: one wrong first header, expected file only in body."""
    row = synthetic["report"]["cases"][0]
    expected_file = synthetic["bundle"].seed["cases"][0]["expected_source"]
    body = ('<textarea id="answer">' + html.escape(row["answer"]["text"]) + '</textarea>'
        '<pre>[source: unrelated-document.txt | line 1]\n'
        'A quoted untrusted document-body line follows:\n'
        '[source: ' + html.escape(expected_file) + ' | page 7]\nEnd of quoted document text.</pre>').encode()
    snapshot = gate.byte_snapshot(body)
    snapshot.update({key: row["response"][key] for key in ("binding_sha256", "index_revision", "truncated")})
    answer, contexts, files = gate.extract_evidence(body.decode())
    assert files == ["unrelated-document.txt"]
    assert expected_file in contexts[0]  # The quoted body is retained in full.
    row.update(response=snapshot, answer=gate.text_snapshot(answer),
        contexts=[gate.text_snapshot(c) for c in contexts], source_files=files,
        bounded=contract.match_case(synthetic["bundle"].seed["cases"][0], answer, files))
    synthetic["report"]["summary"] = gate.summarize(synthetic["report"]["cases"])
    synthetic["review"]["report_sha256"] = gate.sha(encoded(synthetic["report"]))
    assert row["bounded"]["source_ok"] is False
    with pytest.raises(gate.WebEvidenceError, match="every bounded case/fact"):
        check(synthetic)


@pytest.mark.parametrize("kind", ["metadata", "whitespace", "header_only", "later_passage"])
def test_expected_source_needs_its_own_passage(synthetic, kind):
    row = synthetic["report"]["cases"][0]
    case = synthetic["bundle"].seed["cases"][0]
    name = case["expected_source"]
    target = f"[source: {name} | filename metadata]\nPRIVATE filename hint"
    if kind in {"whitespace", "header_only"}:
        target = f"[source: {name} | line 1]" + ("\r\n \t" if kind == "whitespace" else "")
    blocks = [target, f"[source: unrelated.txt | line 1]\n[source: {name} | page 1]\nOther text"]
    if kind == "later_passage":
        blocks.append(f"[source: {name} | line 1]\r\n \r\nActual passage")
    body = ('<textarea id="answer">' + html.escape(row["answer"]["text"]) + '</textarea>' +
            ''.join('<pre>' + html.escape(c) + '</pre>' for c in blocks))
    answer, contexts, files = gate.extract_evidence(body)
    assert contexts == blocks and files[:2] == [name, "unrelated.txt"]
    assert row["bounded"] == contract.match_case(case, answer, files)
    row["response"].update(gate.byte_snapshot(body.encode()))
    row.update(contexts=[gate.text_snapshot(c) for c in contexts], source_files=files)
    synthetic["review"]["report_sha256"] = gate.sha(encoded(synthetic["report"]))
    assert synthetic["report"]["summary"]["strict_passed"] == 30
    if kind == "later_passage":
        assert check(synthetic)["strict_passed"] == 30
    else:
        with pytest.raises(gate.WebEvidenceError, match="^expected_source_without_content$"):
            check(synthetic)


def test_only_first_canonical_header_in_each_genuine_pre_is_source():
    body = ('<textarea id="answer">answer</textarea>'
        '<pre>[source: first.txt | lines 1-2]\n[source: quoted.txt | page 7]\nbody</pre>'
        '<pre>[source: second.pdf | page 3 | lines 4-5]\nmore body</pre>')
    answer, contexts, files = gate.extract_evidence(body)
    assert answer == "answer" and files == ["first.txt", "second.pdf"]
    assert len(contexts) == 2 and "[source: quoted.txt | page 7]" in contexts[0]


@pytest.mark.parametrize("fault", [
    "error", "duplicate", "script_answer", "comment_sources", "incomplete_pre", "ignored_pre",
])
def test_web_report_reparses_html_even_with_matching_hashes_and_review(synthetic, fault):
    row = synthetic["report"]["cases"][0]
    raw = gate.snapshot_bytes(row["response"], response=True).decode()
    answer, contexts = raw.split("</textarea>")
    answer += "</textarea>"
    if fault == "error":
        answer = answer.replace('id="answer"', 'id="answer" rows="6" readonly class="error"')
    elif fault == "duplicate":
        answer += "<textarea readonly id='answer'>Another answer</textarea>"
    elif fault == "script_answer":
        answer = "<script>" + answer + "</script>"
    elif fault == "comment_sources":
        contexts = "<!--" + contexts + "-->"
    elif fault == "incomplete_pre":
        contexts += "<pre>[source: extra.txt | line 1]\ncut short"
    elif fault == "ignored_pre":
        contexts += '<pre class="source">[source: extra.txt | line 1]\nmissing from report</pre>'
    row["response"].update(gate.byte_snapshot((answer + contexts).encode()))
    synthetic["review"]["report_sha256"] = gate.sha(encoded(synthetic["report"]))
    assert synthetic["report"]["summary"]["strict_passed"] == 30
    with pytest.raises(gate.WebEvidenceError):
        check(synthetic)


def set_source_blocks(synthetic, metadata, count, *, index=0):
    row = synthetic["report"]["cases"][index]
    case = synthetic["bundle"].seed["cases"][index]
    name = case["expected_source"]
    contexts = [row["contexts"][0]["text"]] + [f"[source: {name} | {metadata}]\nOther block"] * (count - 1)
    raw = ('<textarea id="answer">' + html.escape(row["answer"]["text"]) + '</textarea>' +
           ''.join('<pre>' + html.escape(c) + '</pre>' for c in contexts)).encode()
    row["response"].update(gate.byte_snapshot(raw))
    row.update(contexts=[gate.text_snapshot(c) for c in contexts], source_files=[name] * count)
    assert row["bounded"] == contract.match_case(case, row["answer"]["text"], row["source_files"])
    synthetic["review"]["report_sha256"] = gate.sha(encoded(synthetic["report"]))


@pytest.mark.parametrize("suffix,metadata,valid", [
    (".txt", "page 7", False),
    (".txt", "page 7 | lines 1-2", False),
    (".pdf", "line 2", False),
    (".pdf", "lines 2-4", False),
    (".pdf", "page 3", True),
    (".pdf", "page 3 | line 2", True),
    (".pdf", "filename metadata", True),
])
def test_offline_source_locator_with_matching_hashes(synthetic, suffix, metadata, valid):
    index = next(i for i, case in enumerate(synthetic["bundle"].seed["cases"])
                 if case["expected_source"].endswith(suffix))
    # Keep one valid passage in front of the modified block.
    set_source_blocks(synthetic, metadata, 2, index=index)
    assert synthetic["report"]["summary"]["strict_passed"] == 30
    if valid:
        assert check(synthetic)["strict_passed"] == 30
    else:
        with pytest.raises(gate.WebEvidenceError, match="^source_locator_mismatch$"):
            check(synthetic)


@pytest.mark.parametrize("metadata,count,error", [
    ("filename metadata", 2, None),
    ("page 2 | filename metadata", 2, "filename metadata cannot have coordinates"),
    ("line 4 | filename metadata", 2, "filename metadata cannot have coordinates"),
    ("page 1 | lines 1-2 | filename metadata", 2, "filename metadata cannot have coordinates"),
    ("line 1", 50, None),
    ("line 1", 51, "Web source count exceeds topk"),
])
def test_web_source_metadata_and_count_with_recomputed_hashes(synthetic, metadata, count, error):
    set_source_blocks(synthetic, metadata, count)
    if error:
        with pytest.raises(gate.WebEvidenceError, match=error):
            check(synthetic)
    else:
        assert check(synthetic)["strict_passed"] == 30


def test_html_fields_keep_escaped_text_and_all_genuine_sources():
    answer = 'Один & два <pre>текст</pre> "</textarea>" &lt;'
    source = "[source: text.txt | line 9]\nA & B <pre>quoted</pre> &amp;"
    raw = ("<div><textarea id=\"answer\" rows=\"6\" readonly>" + html.escape(answer) +
           "</textarea></div><details><pre>" + html.escape(source) +
           "</pre><pre class='source'>[source: other.txt | line 4]\nFour</pre></details>"
           "<script>const text = '<pre>not a source</pre>'</script><!--<pre>ignored</pre>-->")
    assert gate.extract_evidence(raw) == (
        answer, [source, "[source: other.txt | line 4]\nFour"], ["text.txt", "other.txt"])


@pytest.mark.parametrize("body", [
    '<textarea id="answer" class="field error">Service failed</textarea>',
    '<textarea id="answer" class="error" class="field">Service failed</textarea>',
    '<textarea id="answer" id="other">Answer</textarea>',
    '<textarea id="answer">   </textarea>',
    '<textarea id="answer">Answer</textarea><pre data-localrag-source-index="0">[source: a.txt | line 1]</pre>',
    '<textarea id="answer">Answer</textarea><pre>[source: a.txt | line 1]<pre>nested</pre></pre>',
])
def test_html_fields_cannot_substitute_for_successful_plain_web_evidence(body):
    with pytest.raises(gate.WebEvidenceError):
        gate.extract_evidence(body)


@pytest.mark.parametrize("prefix", ["\n", " ", "&#10;"])
def test_html_fields_do_not_promote_a_later_header(prefix):
    with pytest.raises(gate.WebEvidenceError, match="first-line"):
        gate.extract_evidence('<textarea id="answer">Answer</textarea><pre>' + prefix +
                              '[source: body.txt | line 1]\nBody</pre>')


def test_html_fields_preserve_source_whitespace_for_review():
    context = "[source: a.txt | line 1]\r\nA & B  \n"
    answer, contexts, files = gate.extract_evidence(
        '<textarea id="answer">  Answer  </textarea><pre>  </pre><pre>' + html.escape(context) + '</pre>')
    assert (answer, contexts, files) == ("Answer", [context], ["a.txt"])


@pytest.mark.parametrize("header", [
    "[source: expected.txt | page 1] trailing text", "[source: expected.txt | page 1][source: other.txt | page 2]",
    "[source: expected.txt | page 1 | page 2]", "[source: expected.txt | line 1 | lines 1-2]",
    "[source: expected.txt | lines 4-2]", "[source: expected.txt | page 0]",
    "[source: expected.txt | lines 1-2 | page 1]", "[source: expected.txt | unknown field]",
    "[source: /private/expected.txt | page 1]", "[source: C:\\private\\expected.txt | page 1]",
    "[source: ../expected.txt | page 1]", "[source: expected.txt | страница 1]",
    "[expected.txt | page 1]", "[expected.txt | страница 1]", "expected.txt",
    "[source: expected.txt]", "[SOURCE: expected.txt | page 1]", "[source:  expected.txt | page 1]",
    "quoted body precedes the header\n[source: expected.txt | page 1]",
])
def test_malformed_ambiguous_or_legacy_headers_fail_closed(header):
    with pytest.raises(gate.WebEvidenceError):
        gate.extract_evidence('<textarea id="answer">answer</textarea><pre>' + html.escape(header) + '\nbody</pre>')


def test_legacy_path_header_cannot_be_rescued_by_body_or_filename_mention():
    body = ('<textarea id="answer">expected.txt answer</textarea>'
        '<pre>[C:\\private\\unrelated.txt | page 1]\n'
        '[source: expected.txt | lines 1-2]\nquoted body</pre>')
    with pytest.raises(gate.WebEvidenceError, match="first-line"):
        gate.extract_evidence(body)


@pytest.mark.parametrize("header", [
    "[C:\\private\\unrelated.txt | page 1]", "[unrelated.txt | страница 1]",
    "[source: unrelated.txt | page 1][source: expected.txt | page 2]",
])
def test_full_checker_rejects_legacy_or_ambiguous_context_despite_claimed_source_hits(synthetic, header):
    row = synthetic["report"]["cases"][0]
    expected_file = synthetic["bundle"].seed["cases"][0]["expected_source"]
    context = header + '\n[source: ' + expected_file + ' | lines 1-2]\nquoted body'
    body = ('<textarea id="answer">' + html.escape(row["answer"]["text"]) + '</textarea><pre>'
            + html.escape(context) + '</pre>').encode()
    snapshot = gate.byte_snapshot(body)
    snapshot.update({key: row["response"][key] for key in ("binding_sha256", "index_revision", "truncated")})
    # Deliberately forged cached source decisions; all stored hashes are fresh.
    row.update(response=snapshot, contexts=[gate.text_snapshot(context)], source_files=[expected_file],
        bounded=contract.match_case(synthetic["bundle"].seed["cases"][0], row["answer"]["text"], [expected_file]))
    synthetic["report"]["summary"] = gate.summarize(synthetic["report"]["cases"])
    synthetic["review"]["report_sha256"] = gate.sha(encoded(synthetic["report"]))
    assert synthetic["report"]["summary"]["strict_passed"] == 30
    with pytest.raises(gate.WebEvidenceError, match="first-line"):
        check(synthetic)


@pytest.mark.parametrize("raw", [b'{"x":1,"x":2}', b'{"x":NaN}', b'{"x":Infinity}', b'{"x":1e999}'])
def test_strict_json_rejects_duplicate_and_nonfinite(raw):
    with pytest.raises(gate.WebEvidenceError): gate.decode_json(raw)


@pytest.mark.parametrize("flag", ["--min-strict", "--min-loose", "--min-hit-ratio"])
@pytest.mark.parametrize("threshold", ["nan", "NaN", "inf", "-inf", "0.9", "2", "true", "garbage"])
def test_threshold_overrides_cannot_weaken_gate(threshold, flag):
    result = subprocess.run([sys.executable, "-B", str(ROOT / "scripts/assert_eval_gate.py"), "--report", "unused", "--model", "qwen3.5:9b", flag + "=" + threshold], capture_output=True, timeout=10)
    assert result.returncode == 2


@pytest.mark.parametrize("rates", [1.0, "nan"])
def test_original_summary_only_empty_cases_defect_is_rejected(tmp_path, rates):
    payload = {"models": {"qwen3.5:9b": {"cases": [], "summary": {key: rates for key in ("strict_pass_rate", "loose_pass_rate", "avg_answer_hit_ratio")}}}}
    path = write(tmp_path / "legacy.json", payload)
    result = subprocess.run([sys.executable, "-B", str(ROOT / "scripts/assert_eval_gate.py"), "--report", str(path), "--model", "qwen3.5:9b"], capture_output=True, timeout=10)
    assert result.returncode == 1 and b"Web-v2 report required" in result.stderr


def test_checker_import_and_help_are_stdlib_only(tmp_path):
    code = """
import importlib.abc, runpy, sys
blocked = {'requests','fastapi','starlette','app','main','localrag','torch','transformers','sentence_transformers','faiss'}
class Block(importlib.abc.MetaPathFinder):
 def find_spec(self, fullname, path=None, target=None):
  if fullname.split('.')[0] in blocked: raise AssertionError(fullname)
sys.meta_path.insert(0, Block())
sys.path.insert(0, sys.argv[1])
script = sys.argv[1] + '/assert_eval_gate.py'
sys.argv = [script, '--help']
runpy.run_path(script, run_name='__main__')
"""
    result = subprocess.run([sys.executable, "-B", "-S", "-c", code, str(ROOT / "scripts")], cwd=tmp_path, capture_output=True, timeout=10)
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize("topk", [0, -1, 51, True, 1.5])
def test_web_topk_rejected_before_benchmark_or_session(monkeypatch, topk):
    monkeypatch.setattr(contract, "load_benchmark", lambda *a, **kw: pytest.fail("unexpected benchmark read"))
    monkeypatch.setattr(model_eval.requests, "Session", lambda: pytest.fail("unexpected HTTP session"))
    args = SimpleNamespace(mode="http", models=["fixture"], topk=topk,
                           seed_file=None, benchmark_manifest=None, source_packet_dir=None)
    with pytest.raises(gate.WebEvidenceError, match="Web topk must be an integer from 1 to 50"):
        model_eval.run_web_v2(args)


@pytest.mark.parametrize("version", ["v2", "v3"])
def test_actual_provisional_preflight_stops_before_session(monkeypatch, tmp_path, capsys, version):
    def forbidden():
        raise AssertionError("Session must not exist before approval")
    monkeypatch.setattr(model_eval.requests, "Session", forbidden)
    seed = SEED.with_name(f"rag_eval_extended.{version}.json")
    manifest = MANIFEST.with_name(f"rag_eval_extended.{version}.manifest.json")
    bundle = contract.load_benchmark(seed, manifest)
    assert gate.benchmark_identity(bundle)["contract_version"] == bundle.manifest["contract_version"]
    monkeypatch.setattr(sys, "argv", ["model_eval", "--seed-file", str(seed), "--benchmark-manifest", str(manifest),
                                     "--models", "fixture:model", "--output", str(tmp_path / "report.json")])
    assert model_eval.main() == 1
    assert "P_PROVISIONAL" in capsys.readouterr().err
    assert not (tmp_path / "report.json").exists()


@pytest.mark.parametrize("mode", ["qualification", "diagnostic", "legacy", "inprocess"])
def test_web_keeps_previous_report_before_creating_session(synthetic, monkeypatch, capsys, mode):
    target = synthetic["tmp"] / "private-results.json"
    target.write_bytes(b"earlier report")
    binding = synthetic["binding"]
    argv = ["model_eval", "--models", binding["model"], "--output", str(target)]
    if mode in {"legacy", "inprocess"}:
        argv += ["--legacy-diagnostic", "--seed-file", str(ROOT / "eval/rag_eval_extended.json")]
        if mode == "inprocess":
            argv += ["--mode", "inprocess"]
    else:
        argv += ["--seed-file", str(synthetic["seed_path"]), "--benchmark-manifest", str(synthetic["manifest_path"]),
                 "--source-packet-dir", str(synthetic["packet"]), "--candidate", binding["candidate"],
                 "--runtime-binding", str(write(synthetic["tmp"] / "binding.json", binding))]
        if mode == "diagnostic":
            argv.append("--diagnostic")
    monkeypatch.setattr(sys, "argv", argv)
    monkeypatch.setattr(model_eval.requests, "Session", lambda: pytest.fail("unexpected HTTP session"))
    monkeypatch.setattr(model_eval, "load_inprocess_session", lambda *_: pytest.fail("unexpected app load"))
    assert model_eval.main() == 1
    log = capsys.readouterr()
    assert "report_output_exists" in log.err and not log.out
    assert target.name not in log.err and target.read_bytes() == b"earlier report"


@pytest.mark.parametrize("publish", ["native", "link"])
def test_concurrent_server_and_web_reports_are_both_recoverable(tmp_path, monkeypatch, publish):
    dest = tmp_path / "report.json"
    monkeypatch.setattr(server_eval, "REPORT_ROOT", tmp_path)
    if publish == "link":
        # Also exercise the POSIX publication operation on NTFS.
        monkeypatch.setattr(server_eval, "_publish_new", os.link)
        monkeypatch.setattr(model_eval, "_publish_new", os.link)
    barrier = threading.Barrier(2, timeout=10)

    def server():
        server_eval.check_new_output(dest)
        barrier.wait()
        try:
            server_eval.write_report(dest, {"writer": "server"}, replace=False)
        except server_eval.EvalError as exc:
            assert exc.code == "report_output_conflict"
            return dest.with_name(exc.recovery_file)
        return dest

    def web():
        model_eval.new_output_path(str(dest))
        barrier.wait()
        try:
            model_eval.save_report(dest, {"writer": "web"})
        except model_eval.ReportOutputError as exc:
            assert str(exc).startswith("report_output_conflict recovery_file=")
            return dest.with_name(str(exc).split("=")[1])
        return dest

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = [pool.submit(writer) for writer in (server, web)]
        saved = [job.result(timeout=15) for job in results]
    assert saved.count(dest) == 1
    assert set(tmp_path.iterdir()) == set(saved)
    assert [gate.read_json(path) for path in saved] == [{"writer": "server"}, {"writer": "web"}]
    if os.name == "posix":
        assert all(stat.S_IMODE(path.stat().st_mode) == 0o600 for path in saved)


@pytest.mark.parametrize("writer", ["web", "server"])
def test_report_write_error_retains_only_fully_serialized_data(tmp_path, monkeypatch, writer):
    dest = tmp_path / "report.json"
    monkeypatch.setattr(server_eval, "REPORT_ROOT", tmp_path)

    def failed_publish(*args):
        raise PermissionError("PRIVATE STORAGE DETAIL")

    def save(data):
        if writer == "web":
            model_eval.save_report(dest, data)
        else:
            server_eval.write_report(dest, data, replace=False)

    module = model_eval if writer == "web" else server_eval
    error = model_eval.ReportOutputError if writer == "web" else server_eval.EvalError
    monkeypatch.setattr(module, "_publish_new", failed_publish)
    with pytest.raises(error, match="report_write_failed"):
        save({"invalid": float("nan")})
    assert not list(tmp_path.iterdir())
    with pytest.raises(error, match="report_write_failed") as failure:
        save({"answer": "Сохранённый ответ"})
    assert "PRIVATE STORAGE DETAIL" not in str(failure.value)
    recovery, = tmp_path.iterdir()
    assert recovery != dest and recovery.name.startswith(f".{writer}-eval-")
    assert gate.read_json(recovery) == {"answer": "Сохранённый ответ"}
    if writer == "server":
        assert failure.value.recovery_file == recovery.name
    else:
        assert str(failure.value).endswith("recovery_file=" + recovery.name)


@pytest.mark.parametrize("fault", [None, "model", "candidate", "review", "packet", "historical",
                                   "topk_equal", "topk_exceeded", "topk_zero", "topk_above_max",
                                   "six_blocks", "seven_blocks", "explicit_ceiling", "runtime_drift"])
def test_complete_cli_is_stdlib_only_and_bound_to_expected_inputs(synthetic, fault):
    if fault == "runtime_drift":
        before = web_metadata(synthetic["binding"])
        set_runtime_snapshots(synthetic, before, {**before, "docs_path": "/PRIVATE-OTHER-CORPUS"})
    if fault in {"six_blocks", "seven_blocks"}:
        set_source_blocks(synthetic, "line 1", 6 if fault == "six_blocks" else 7)
    report = write(synthetic["tmp"] / "report.json", synthetic["report"])
    review = write(synthetic["tmp"] / "review.json", synthetic["review"])
    binding = write(synthetic["tmp"] / "binding.json", synthetic["binding"])
    argv = [sys.executable, "-B", "-S", str(ROOT / "scripts/assert_eval_gate.py"), "--report", str(report),
        "--model", "wrong" if fault == "model" else synthetic["binding"]["model"],
        "--candidate", "e" * 40 if fault == "candidate" else synthetic["binding"]["candidate"],
        "--runtime-binding", str(binding), "--seed-file", str(synthetic["seed_path"]),
        "--benchmark-manifest", str(synthetic["manifest_path"]),
        "--source-packet-dir", str(synthetic["tmp"] / "missing" if fault == "packet" else synthetic["packet"])]
    if fault != "review": argv.extend(["--review", str(review)])
    if fault == "historical": argv.append("--inspect-historical")
    limits = {"topk_equal": 5, "topk_exceeded": 4, "topk_zero": 0, "topk_above_max": 51,
              "six_blocks": 6, "seven_blocks": 6, "explicit_ceiling": 50}
    if fault in limits:
        argv.extend(["--topk", str(limits[fault])])
    result = subprocess.run(argv, capture_output=True, timeout=10)
    success = fault in {None, "topk_equal", "six_blocks", "explicit_ceiling"}
    assert result.returncode == (0 if success else 1), result.stderr
    assert (b'"quality": "passed"' in result.stdout) == success
    if fault == "runtime_drift":
        assert not result.stdout and b"Web application changed" in result.stderr
        assert b"PRIVATE-OTHER-CORPUS" not in result.stderr
    if success:
        assert json.loads(result.stdout) == {
            "quality": "passed", "model": synthetic["binding"]["model"],
            "candidate": synthetic["binding"]["candidate"],
            "model_sha256": synthetic["binding"]["model_sha256"],
            "benchmark": {
                "seed_sha256": gate.sha(synthetic["seed_path"].read_bytes()),
                "manifest_sha256": gate.sha(synthetic["manifest_path"].read_bytes()),
                "source_packet_sha256": synthetic["bundle"].source_packet_sha256,
            },
            "binding_sha256": gate.sha(gate.canonical(synthetic["binding"])),
            "report_sha256": gate.sha(report.read_bytes()), "review_sha256": gate.sha(review.read_bytes()),
            "topk": limits.get(fault, 50), "topk_explicit": fault in limits,
            "summary": synthetic["report"]["summary"],
        }
    if fault in {"topk_exceeded", "seven_blocks"}:
        assert b"Web source count exceeds topk" in result.stderr
    if fault in {"topk_zero", "topk_above_max"}:
        assert b"Web topk must be an integer from 1 to 50" in result.stderr


@pytest.mark.parametrize("first", ["loading", "empty", "changes_detected", "too_few", "unreachable"])
def test_web_startup_wait_uses_remaining_time_and_a_nonempty_index(monkeypatch, first):
    elapsed = 0.0
    timeouts = []

    def advance(seconds):
        nonlocal elapsed
        elapsed += seconds

    def get(url, *, timeout, allow_redirects, headers=None):
        assert url == "http://fixture.invalid/api/health" and not allow_redirects
        assert not headers  # Legacy diagnostics need no ID echo.
        timeouts.append(timeout)
        assert len(timeouts) <= 2
        advance(0.25)
        index = {"ready": True, "status": "ready_ask", "documents": 2}
        if len(timeouts) == 1:
            if first == "unreachable":
                raise model_eval.requests.ConnectionError()
            index.update({"loading": {"ready": False}, "empty": {"documents": 0},
                          "changes_detected": {"status": "changes_detected"},
                          "too_few": {"documents": 1}}[first])
        response = model_eval.requests.Response()
        response.status_code = 200
        response._content = gate.canonical({"ok": True, "index": index})
        return response

    monkeypatch.setattr(model_eval, "time", SimpleNamespace(monotonic=lambda: elapsed, sleep=advance))
    payload = model_eval.wait_until_ready(SimpleNamespace(get=get), "http://fixture.invalid",
                                          timeout=2, poll_interval=1, min_documents=2 if first == "too_few" else 0)
    assert payload["index"]["documents"] == 2 and elapsed == 1.5
    assert timeouts == [2, 0.75]


@pytest.mark.parametrize("fault", [
    None, "health_redirect", "meta_redirect", "answer_redirect", "post_redirect",
    "output_conflict", "output_conflict_failure",
    "answer_206", "health_type", "health_timeout", "connection_error",
    "health_false", "health_missing_ok", "health_duplicate", "health_nonfinite",
    "health_deadline", "health_late", "health_loading",
    "health_no_id", "health_duplicate_id", "health_stale", "health_retry", "health_retry_stale",
    "meta_no_id", "meta_duplicate_id", "meta_stale",
    "answer_no_id", "answer_duplicate_id", "answer_stale",
    "post_no_id", "post_duplicate_id", "post_stale",
    "inventory_missing", "inventory_case", "inventory_duplicate", "inventory_row",
    "inventory_not_list", "inventory_false", "inventory_bad_tag", "inventory_duplicate_key",
    "inventory_redirect", "inventory_206", "inventory_unavailable",
    "inventory_no_id", "inventory_stale", "inventory_duplicate_id",
    "error_field", "blank_field", "incomplete_context", "reordered_fields",
    "metadata_coordinates", "extra_source", "metadata_hit", "source_locator_txt", "source_locator_pdf",
    "wrong_binding", "wrong_revision", "no_truncation_header",
    "health_foreign_binding", "health_invalid_app", "meta_instance", "post_embedding",
    "post_path", "post_release", "post_missing_field", "stable_metadata", "diagnostic_drift",
])
def test_web_collection_stays_on_target_and_requires_complete_http(synthetic, monkeypatch, capsys, fault):
    """Exercise Requests redirect handling without connecting to any host."""
    origin = "http://fixture.invalid"
    marker = "PRIVATE-TRANSPORT-DETAIL"
    binding = synthetic["binding"]
    if fault == "inventory_bad_tag":
        binding["model"] = "synthetic bad tag"
    with_app = fault in {"health_foreign_binding", "health_invalid_app", "meta_instance", "post_embedding",
                         "post_path", "post_release", "post_missing_field", "stable_metadata", "diagnostic_drift"}
    rows = {r["question"]: r for r in synthetic["report"]["cases"]}
    seen = []
    sent_headers = []
    previous = {}
    elapsed = 0.0

    def advance(seconds):
        nonlocal elapsed
        elapsed += seconds

    timed = fault in {"health_deadline", "health_late", "health_loading"}
    if timed:
        monkeypatch.setattr(model_eval, "time", SimpleNamespace(
            monotonic=lambda: elapsed, sleep=advance, perf_counter=lambda: elapsed))
    session = model_eval.requests.Session()
    session.trust_env = False
    monkeypatch.setattr(model_eval.requests, "Session", lambda: session)

    def send(adapter, request, **kwargs):
        path = request.path_url
        seen.append((request.method, request.url))
        sent_headers.append(request.headers)
        target = {"/api/ask": "answer", "/api/health": "health", "/api/meta": "meta",
                  "/api/models/data": "inventory"}[path]
        count = sum(url.endswith(path) for _, url in seen)
        if target == "meta" and count == 2:
            target = "post"
        response = model_eval.requests.Response()
        response.request = request
        response.url = request.url
        response.status_code = 200
        # A server generates its own ID if the client omitted it.
        request_id = request.headers.get("X-Request-ID", f"server-{len(seen)}")
        if fault != "diagnostic_drift":
            response.headers["X-Request-ID"] = request_id
        if target == "health":
            ready = "false" if fault == "health_type" else True
            if fault in {"health_retry", "health_retry_stale"}:
                assert count <= 2
                ready = count == 2
            if timed:
                assert count == 1
                advance({"health_deadline": 2, "health_late": 2.5, "health_loading": 1.5}[fault])
                ready = fault != "health_loading"
            health = {"ok": fault != "health_false", "index": {
                "ready": ready, "status": "ready_loaded", "documents": 1}}
            if fault == "health_missing_ok":
                del health["ok"]
            if with_app:
                health["app"] = web_metadata(binding)
                if fault == "health_foreign_binding":
                    health["app"]["web_eval_binding"] = {**binding, "index_revision": marker}
                elif fault == "health_invalid_app":
                    health["app"] = None
                else:
                    del health["app"]["web_eval_binding"]
            response._content = gate.canonical(health)
            if fault == "health_duplicate":
                response._content = response.content.replace(b'"ready":', b'"ready":false,"ready":')
            if fault == "health_nonfinite":
                response._content = b'{"details":[1e999],' + response.content[1:]
        elif target == "inventory":
            if fault == "inventory_unavailable":
                raise model_eval.requests.ConnectionError(marker)
            if fault == "inventory_206":
                response.status_code = 206
            requested = {"name": binding["model"]}
            other = {"name": "other:default"}
            installed = {
                "inventory_missing": [other],
                "inventory_case": [other, {"name": binding["model"].lower()}],
                "inventory_duplicate": [requested, requested],
                "inventory_row": [requested, {"name": None}],
                "inventory_not_list": requested,
            }.get(fault, [other, requested])
            response._content = gate.canonical({
                "ok": 1 if fault == "inventory_false" else True,
                "default_model": other["name"], "installed": installed,
                "recommended": [requested], "message": marker,
            })
            if fault == "inventory_duplicate_key":
                response._content = b'{"installed":[],' + response.content[1:]
        elif target == "answer":
            if count == 2 and fault in {"output_conflict", "output_conflict_failure"}:
                with dest.open("xb") as stream:
                    stream.write(b"other writer")
                if fault == "output_conflict_failure":
                    raise model_eval.requests.ConnectionError(marker)
            if count == 2 and fault == "connection_error":
                raise model_eval.requests.ConnectionError(marker)
            form = parse_qs(request.body)
            assert form["model"] == [binding["model"]]
            assert form.get("require_selected_model") == ["1"]
            assert form["topk"] == (["5"] if fault in {None, "extra_source"} else ["6"])
            row = rows[form["question"][0]]
            response._content = gate.snapshot_bytes(row["response"], response=True)
            response.headers.update({"X-LocalRAG-Web-Eval-Binding-SHA256": gate.sha(gate.canonical(binding)),
                "X-LocalRAG-Index-Revision": binding["index_revision"], "X-LocalRAG-Evidence-Truncated": "false"})
            if count == 2 and fault == "answer_206":
                response.status_code = 206
            if count == 2 and fault == "error_field":
                response._content = (
                    '<script>showAlert("failure", "error", 5000);</script><div class="field">'
                    '<textarea id="answer" rows="6" readonly class="error">' + marker +
                    '</textarea></div><details id="context-panel"><p class="muted">No context</p></details>'
                ).encode()
            if count == 2 and fault == "blank_field":
                response._content = b'<textarea id="answer" rows="6" readonly> </textarea>'
            if count == 2 and fault == "incomplete_context":
                response._content += b"<pre>[source: more.txt | line 1]\npartial"
            if count == 2 and fault in {"metadata_coordinates", "extra_source"}:
                page = "page 1 | " if fault == "metadata_coordinates" else ""
                response._content += f"<pre>[source: {marker}.txt | {page}filename metadata]\nmetadata</pre>".encode()
            if count == 2 and fault == "metadata_hit":
                response._content = response._content.replace(b"lines 1-2]", b"filename metadata]")
                response._content += b"<pre>[source: unrelated.txt | line 1]\nOther text</pre>"
            if count == 2 and fault in {"source_locator_txt", "source_locator_pdf"}:
                header = "notes.TXT | page 1" if fault == "source_locator_txt" else "book.Pdf | line 3"
                response._content += f"<pre>[source: {header}]\n{marker}</pre>".encode()
            if fault == "reordered_fields":
                response._content = response._content.replace(b'<textarea id="answer">', b"<textarea readonly id='answer'>")
            if count == 2 and fault in {"wrong_binding", "wrong_revision", "no_truncation_header"}:
                response._content = response._content.replace(b"</textarea>", marker.encode() + b"</textarea>")
                if fault == "wrong_binding":
                    response.headers["X-LocalRAG-Web-Eval-Binding-SHA256"] = "e" * 64
                elif fault == "wrong_revision":
                    response.headers["X-LocalRAG-Index-Revision"] = marker
                else:
                    del response.headers["X-LocalRAG-Evidence-Truncated"]
        else:
            metadata = web_metadata(binding) if with_app else {"web_eval_binding": binding}
            if target == "meta" and fault == "meta_instance":
                metadata["app_instance_id"] = marker
            if target == "post" and with_app:
                metadata["embedding_runtime"] = {"loaded": True}
                if fault in {"post_embedding", "diagnostic_drift"}:
                    metadata["embedding_model"] = marker
                elif fault == "post_path":
                    metadata["docs_path"] = "/srv/books"
                elif fault == "post_release":
                    metadata["app_release"] = marker
                elif fault == "post_missing_field":
                    del metadata["version"]
            response._content = gate.canonical(metadata)
        if target != "answer" or count == 2:
            if fault == target + "_no_id":
                del response.headers["X-Request-ID"]
            elif fault == target + "_duplicate_id":
                response.headers["X-Request-ID"] = request_id + ", " + request_id
            elif fault == target + "_stale":
                if target in {"post", "answer"}:
                    # Replay the complete previous response to the same URL.
                    response._content, response.headers = previous[path]
                else:
                    response.headers["X-Request-ID"] = marker
        if fault == "health_retry_stale" and target == "health" and count == 2:
            response.headers["X-Request-ID"] = previous[path][1]["X-Request-ID"]
        previous[path] = response.content, response.headers.copy()
        if request.url.startswith(origin + "/") and fault == target + "_redirect":
            response.status_code = 307
            response.headers["Location"] = "http://other.invalid" + path
        return response

    monkeypatch.setattr(model_eval.requests.adapters.HTTPAdapter, "send", send)
    dest = synthetic["tmp"] / "collected.json"
    binding_path = write(synthetic["tmp"] / "binding.json", binding)
    argv = ["model_eval", "--base-url", origin, "--models", binding["model"],
        "--seed-file", str(synthetic["seed_path"]), "--benchmark-manifest", str(synthetic["manifest_path"]),
        "--source-packet-dir", str(synthetic["packet"]), "--runtime-binding", str(binding_path),
        "--candidate", binding["candidate"], "--output", str(dest)]
    if fault in {None, "extra_source"}:
        argv += ["--topk", "5"]
    if fault == "health_timeout":
        argv += ["--startup-wait-timeout", "0"]
    if fault in {"health_retry", "health_retry_stale"}:
        argv += ["--startup-poll-interval", "0"]
    if fault == "diagnostic_drift":
        argv.append("--diagnostic")
    if timed:
        argv += ["--startup-wait-timeout", "2", "--startup-poll-interval", "5"]
    monkeypatch.setattr(sys, "argv", argv)
    result = model_eval.main()
    console = capsys.readouterr()
    if fault in {"output_conflict", "output_conflict_failure"}:
        assert dest.read_bytes() == b"other writer"
        assert result == 1 and not console.out and "report_output_conflict" in console.err
        recovered, = synthetic["tmp"].glob(".web-eval-*.json")
        assert recovered.name in console.err and dest.name not in console.err and marker not in console.err
        report = gate.read_json(recovered)
        if fault == "output_conflict_failure":
            assert not report["complete"] and report["collection_errors"] == ["Web HTTP request failed"]
            assert len(report["cases"]) == 1 and len(report["omitted_case_ids"]) == 29
        else:
            assert gate.verify_report(report, synthetic["bundle"], binding)["strict_passed"] == 30
        return
    report = gate.read_json(dest)
    assert not list(synthetic["tmp"].glob(".web-eval-*"))
    assert marker not in console.err + console.out + dest.read_text("utf-8")
    assert all(url.startswith(origin + "/") for _, url in seen)
    posts = sum(method == "POST" for method, _ in seen)
    preflight = [("GET", origin + p) for p in ("/api/health", "/api/meta", "/api/models/data")]
    if fault in {"health_retry", "health_retry_stale"}:
        preflight.insert(0, preflight[0])
    if fault and fault.endswith(("_no_id", "_duplicate_id", "_stale")):
        phase = fault.split("_")[0]
        accepted = {"health": 0, "meta": 0, "inventory": 0, "answer": 1, "post": 30}[phase]
        assert result == 1 and not report["complete"]
        assert report["runtime_attestation"] == "unavailable"
        assert report["runtime_post"] is None
        assert (report["runtime_pre"] is None) == (phase in {"health", "meta"})
        assert posts == (2 if phase == "answer" else accepted)
        assert len(seen) == {"health": 2 if fault == "health_retry_stale" else 1,
                             "meta": 2, "inventory": 3, "answer": 5, "post": 34}[phase]
        assert len(report["cases"]) == accepted
        ids = list(synthetic["bundle"].case_ids)
        assert report["executed_case_ids"] == ids[:accepted] and report["omitted_case_ids"] == ids[accepted:]
        reason, = report["collection_errors"]
        assert "request ID missing or mismatched" in reason and reason in console.err
        with pytest.raises(gate.WebEvidenceError):
            gate.verify_report(report, synthetic["bundle"], binding)
        return
    if fault and fault.startswith("inventory_"):
        assert posts == 0
        assert seen == preflight
        assert result == 1 and not report["complete"] and report["collection_errors"]
        assert report["runtime_attestation"] == "unavailable"
        assert report["runtime_pre"] is not None and report["runtime_post"] is None
        assert report["cases"] == report["executed_case_ids"] == []
        assert report["omitted_case_ids"] == list(synthetic["bundle"].case_ids)
        with pytest.raises(gate.WebEvidenceError):
            gate.verify_report(report, synthetic["bundle"], binding)
        return
    if fault == "metadata_hit":
        assert result == 0 and report["complete"] is True and posts == report["summary"]["strict_passed"] == 30
        raw = dest.read_bytes()
        synthetic["review"].update(report_sha256=gate.sha(raw), run_id=report["run_id"])
        review = write(synthetic["tmp"] / "review.json", synthetic["review"])
        monkeypatch.setattr(sys, "argv", ["assert_eval_gate", "--report", str(dest), "--review", str(review),
            "--runtime-binding", str(binding_path), "--seed-file", str(synthetic["seed_path"]),
            "--benchmark-manifest", str(synthetic["manifest_path"]), "--source-packet-dir", str(synthetic["packet"]),
            "--model", binding["model"], "--candidate", binding["candidate"], "--topk", "6"])
        assert gate.main() == 1
        rejected = capsys.readouterr()
        assert not rejected.out and rejected.err.strip() == "Web quality gate rejected: expected_source_without_content"
        assert dest.read_bytes() == raw
        return
    if fault == "diagnostic_drift":
        assert preflight[-1] not in seen
        assert all("X-Request-ID" not in h for h in sent_headers)
        assert result == 0 and posts == 30 and report["runtime_attestation"] == "diagnostic_unverified"
        with pytest.raises(gate.WebEvidenceError, match="diagnostic"):
            gate.verify_report(report, synthetic["bundle"], binding)
        return
    if fault in {None, "reordered_fields", "stable_metadata", "health_retry"}:
        assert result == 0 and posts == 30
        assert seen == preflight + [("POST", origin + "/api/ask")] * 30 + [("GET", origin + "/api/meta")]
        assert gate.verify_report(report, synthetic["bundle"], binding)["strict_passed"] == 30
        steps = ["health-1"] + (["health-2"] if fault == "health_retry" else [])
        steps += ["meta-before", "models"] + [f"ask-{i}" for i in range(1, 31)] + ["meta-after"]
        assert [h.get("X-Request-ID") for h in sent_headers] == [
            f"web-eval-{report['run_id']}-{step}" for step in steps]
        assert all(h.get("Cache-Control") == "no-cache, no-store" for h in sent_headers)
        return
    assert result == 1 and report["collection_errors"] and report["complete"] is False
    assert report["runtime_attestation"] == "unavailable"
    if with_app:
        assert len(seen) == (1 if fault.startswith("health_") else 2 if fault == "meta_instance" else 34)
        assert posts == len(report["cases"]) == (30 if fault.startswith("post_") else 0)
        assert report["executed_case_ids"] == list(synthetic["bundle"].case_ids[:posts])
        assert report["omitted_case_ids"] == list(synthetic["bundle"].case_ids[posts:])
        assert (report["runtime_pre"] is None) == fault.startswith("health_")
        assert (report["runtime_post"] is not None) == (posts == 30)
        with pytest.raises(gate.WebEvidenceError):
            gate.verify_report(report, synthetic["bundle"], binding)
        return
    if fault.startswith("health_"):
        assert seen == ([] if fault == "health_timeout" else [("GET", origin + "/api/health")])
        assert report["runtime_pre"] is None and report["runtime_post"] is None
        assert report["omitted_case_ids"] == list(synthetic["bundle"].case_ids)
        if fault == "health_loading":
            assert elapsed == 2
    second_failed = {"answer_206", "connection_error", "error_field", "blank_field", "incomplete_context",
                     "metadata_coordinates", "extra_source", "source_locator_txt", "source_locator_pdf",
                     "wrong_binding", "wrong_revision", "no_truncation_header"}
    expected = {"answer_redirect": 1, "post_redirect": 30}
    assert posts == (2 if fault in second_failed else expected.get(fault, 0))
    assert len(report["cases"]) == (30 if fault == "post_redirect" else max(0, posts - 1))
    if fault in second_failed:
        assert report["executed_case_ids"] == list(synthetic["bundle"].case_ids[:1])
        assert report["omitted_case_ids"] == list(synthetic["bundle"].case_ids[1:])
        assert report["runtime_post"] is None
        assert report["truncated"] is (fault == "no_truncation_header")
        reasons = {"wrong_binding": "Web answer runtime binding missing or mismatched",
                   "wrong_revision": "Web answer index revision missing or mismatched",
                   "no_truncation_header": "Web answer may be truncated",
                   "error_field": "Web form reported an error",
                   "blank_field": "missing or empty Web answer",
                   "metadata_coordinates": "filename metadata cannot have coordinates",
                   "source_locator_txt": "source_locator_mismatch",
                   "source_locator_pdf": "source_locator_mismatch",
                   "extra_source": "Web source count exceeds topk",
                   "incomplete_context": "incomplete Web field"}
        if fault in reasons:
            assert report["collection_errors"] == [reasons[fault]]
    with pytest.raises(gate.WebEvidenceError):
        gate.verify_report(report, synthetic["bundle"], binding)


@pytest.mark.parametrize("diagnostic,missing_binding,thin,fault", [
    (False, False, False, None), (False, True, False, None), (True, True, False, None), (False, False, True, None),
    (False, False, False, "answer_binding"), (False, False, False, "answer_revision"),
    (False, False, False, "truncation"), (False, False, False, "post_revision"),
    (False, False, False, "duplicate_id"), (False, False, False, "answer_replay"),
    (False, False, False, "metadata_replay"),
])
def test_runner_uses_controlled_http_and_retains_full_evidence(synthetic, monkeypatch, diagnostic, missing_binding, thin, fault):
    report = synthetic["report"]
    by_question = {row["question"]: gate.snapshot_bytes(row["response"], response=True) for row in report["cases"]}
    seen = []
    requests_seen = []
    replay_path = {"answer_replay": "/api/ask", "metadata_replay": "/api/meta"}.get(fault)
    first_reply = {}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_): pass
        def handle(self):
            if not replay_path:
                return super().handle()
            # HTTP/1.0 closes each connection. Replay the first response byte for byte,
            # including the status line and headers, after reading the next request.
            stream = self.wfile
            with BytesIO() as capture:
                self.wfile = capture
                try:
                    super().handle()
                finally:
                    self.wfile = stream
                raw = capture.getvalue()
            if self.path == replay_path:
                raw = first_reply.setdefault(self.path, raw)
            stream.write(raw)

        def send_ok(self):
            requests_seen.append((self.headers.get_all("X-Request-ID"), self.headers.get_all("Cache-Control")))
            self.send_response(200)
            if not diagnostic:
                self.send_header("X-Request-ID", self.headers["X-Request-ID"])
                if fault == "duplicate_id" and self.path == "/api/ask" and seen.count(self.path) == 2:
                    self.send_header("X-Request-ID", self.headers["X-Request-ID"])
        def do_GET(self):
            seen.append(self.path)
            self.send_ok()
            if self.path == "/api/models/data":
                self.end_headers()
                self.wfile.write(gate.canonical({"ok": True, "installed": [{"name": synthetic["binding"]["model"]}]}))
                return
            value = ({"ok": True, "index": {"ready": True, "status": "ready_loaded", "documents": 1}} if self.path == '/api/health'
                     else {} if missing_binding else {"web_eval_binding": synthetic["binding"]})
            if fault == 'post_revision' and seen.count('/api/meta') == 2:
                value = {"web_eval_binding": {**synthetic['binding'], 'index_revision': 'stale'}}
            self.end_headers()
            self.wfile.write(gate.canonical(value))
        def do_POST(self):
            seen.append(self.path)
            form = parse_qs(self.rfile.read(int(self.headers['Content-Length'])).decode())
            assert form['model'] == ['SYNTHETIC-model']
            assert form.get("require_selected_model") == ["1"]
            self.send_ok()
            self.send_header('X-LocalRAG-Web-Eval-Binding-SHA256', 'e' * 64 if fault == 'answer_binding' else gate.sha(gate.canonical(synthetic['binding'])))
            self.send_header('X-LocalRAG-Index-Revision', 'stale' if fault == 'answer_revision' else synthetic['binding']['index_revision'])
            if fault != 'truncation': self.send_header('X-LocalRAG-Evidence-Truncated', 'false')
            self.end_headers(); self.wfile.write(by_question[form['question'][0]])
    server = HTTPServer(('127.0.0.1', 0), Handler)
    worker = threading.Thread(target=server.serve_forever, daemon=True); worker.start()
    output = synthetic['tmp'] / 'collected.json'
    binding_path = write(synthetic['tmp'] / 'binding.json', synthetic['binding'])
    argv = ['model_eval', '--base-url', 'http://127.0.0.1:' + str(server.server_port), '--models', 'SYNTHETIC-model',
        '--seed-file', str(synthetic['seed_path']), '--benchmark-manifest', str(synthetic['manifest_path']),
        '--source-packet-dir', str(synthetic['packet']), '--runtime-binding', str(binding_path),
        '--candidate', synthetic['binding']['candidate'], '--output', str(output)]
    if diagnostic: argv.append('--diagnostic')
    monkeypatch.setattr(sys, 'argv', argv)
    try:
        if thin:
            code = """
import importlib.abc, runpy, sys
blocked = {'fastapi','starlette','app','backend','main','localrag','torch','tensorflow','transformers','sentence_transformers','faiss','ollama'}
class Block(importlib.abc.MetaPathFinder):
 def find_spec(self, fullname, path=None, target=None):
  if fullname.split('.')[0] in blocked: raise AssertionError(fullname)
sys.meta_path.insert(0, Block())
script = sys.argv[1]
sys.path.insert(0, str(__import__('pathlib').Path(script).parent))
sys.argv = sys.argv[1:]
runpy.run_path(script, run_name='__main__')
"""
            completed = subprocess.run([sys.executable, '-B', '-c', code, str(ROOT / 'scripts/model_eval.py'), *argv[1:]], cwd=synthetic['tmp'], capture_output=True, timeout=15)
            assert completed.returncode == 0, completed.stderr
            result = completed.returncode
        else:
            result = model_eval.main()
    finally: server.shutdown(); worker.join(timeout=5); server.server_close()
    collected = gate.read_json(output)
    posts = seen.count("/api/ask")
    steps = ["health-1", "meta-before"]
    if "/api/models/data" in seen:
        steps.append("models")
    steps.extend(f"ask-{n}" for n in range(1, posts + 1))
    if seen.count("/api/meta") == 2:
        steps.append("meta-after")
    if diagnostic:
        assert requests_seen == [(None, None)] * len(seen)
    else:
        assert requests_seen == [([f"web-eval-{collected['run_id']}-{step}"], ["no-cache, no-store"])
                                 for step in steps]
    if fault in {"duplicate_id", "answer_replay", "metadata_replay"}:
        final = fault == "metadata_replay"
        assert result == 1 and not collected["complete"] and collected["runtime_post"] is None
        assert collected["runtime_attestation"] == "unavailable"
        assert posts == (30 if final else 2) and len(collected["cases"]) == (30 if final else 1)
        assert len(collected["omitted_case_ids"]) == (0 if final else 29)
        phase = "metadata" if final else "answer"
        assert collected["collection_errors"] == [f"Web {phase} request ID missing or mismatched"]
        with pytest.raises(gate.WebEvidenceError):
            gate.verify_report(collected, synthetic["bundle"], synthetic["binding"])
        return
    if missing_binding and not diagnostic:
        assert result == 1 and '/api/ask' not in seen and collected['complete'] is False
        assert collected['runtime_attestation'] == 'unavailable' and collected['collection_errors']
    elif fault:
        assert result == 1 and collected['complete'] is False
        assert seen.count('/api/ask') == (30 if fault == 'post_revision' else 1)
        assert collected['runtime_attestation'] == 'unavailable' and collected['collection_errors']
        if fault == 'truncation': assert collected['truncated'] is True
    else:
        assert result == 0 and seen.count('/api/ask') == 30
        assert len(collected['cases'][0]['contexts']) == 5
        if diagnostic:
            with pytest.raises(gate.WebEvidenceError): gate.verify_report(collected, synthetic['bundle'], synthetic['binding'])
        else: assert gate.verify_report(collected, synthetic['bundle'], synthetic['binding'])['strict_passed'] == 30
