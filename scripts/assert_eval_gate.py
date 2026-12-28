#!/usr/bin/env python3
"""Fail-closed Web-v2 checker. Stdlib only; no runtime imports."""
from __future__ import annotations
import argparse
import base64
import hashlib
import json
import math
from pathlib import Path
import re
import sys

if __package__:
    from .benchmark_contract import load_benchmark, match_case, release_preflight, BenchmarkContractError
    from .web_response import WebResponseError, decode_web_json, parse_web_response, valid_web_model_name, web_app_identity
else:
    from benchmark_contract import load_benchmark, match_case, release_preflight, BenchmarkContractError
    from web_response import WebResponseError, decode_web_json, parse_web_response, valid_web_model_name, web_app_identity

ROOT = Path(__file__).resolve().parents[1]
REPORT_SCHEMA = "localrag.web-eval.v2"
REVIEW_SCHEMA = "localrag.web-eval-review.v2"
BINDING_SCHEMA = "localrag.web-runtime-binding.v1"
MAX_TOP_K = 50
SOURCE_HEADER_RE = re.compile(r"\[source: (?P<file>[^\[\]|\r\n]+) \| (?P<metadata>[^\[\]\r\n]+)\]")


class WebEvidenceError(ValueError):
    pass


def require(condition, message):
    if not condition:
        raise WebEvidenceError(message)


def canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


def text(value, label):
    require(type(value) is str and bool(value.strip()), f"{label}: nonempty text required")


def digest(value, label):
    require(type(value) is str and re.fullmatch(r"[0-9a-f]{64}", value) is not None, f"{label}: SHA256 required")


def obj(value, keys, label):
    require(type(value) is dict and set(value) == set(keys), f"{label}: exact fields required")


def number(value, label, *, integer=False):
    require(type(value) is int if integer else type(value) in (int, float), f"{label}: numeric type required")
    require(value >= 0 and (type(value) is int or math.isfinite(value)), f"{label}: finite nonnegative number required")


def decode_json(raw):
    try:
        return decode_web_json(raw)
    except WebResponseError as exc:
        raise WebEvidenceError(str(exc)) from exc


def read_json(path):
    return decode_json(Path(path).read_bytes())


def binding_identity(value):
    obj(value, {"schema_version", "candidate", "model", "model_sha256", "corpus_sha256", "index_revision", "index_policy_sha256"}, "binding")
    require(value["schema_version"] == BINDING_SCHEMA, "unsupported runtime binding schema")
    require(type(value["candidate"]) is str and re.fullmatch(r"[0-9a-f]{40}", value["candidate"]) is not None, "exact candidate SHA required")
    for key in ("model", "index_revision"):
        text(value[key], key)
    for key in ("model_sha256", "corpus_sha256", "index_policy_sha256"):
        digest(value[key], key)
    return value


def benchmark_identity(bundle):
    return {"seed_sha256": bundle.seed_sha256, "manifest_sha256": bundle.manifest_sha256,
            "source_packet_sha256": bundle.source_packet_sha256, "contract_version": bundle.manifest["contract_version"],
            "matcher_version": bundle.seed["matcher_version"]}


def byte_snapshot(raw, *, status_code=200):
    return {"body_base64": base64.b64encode(raw).decode("ascii"), "sha256": sha(raw), "status_code": status_code}


def snapshot_bytes(value, *, response=False):
    keys = {"body_base64", "sha256", "status_code"}
    if response:
        keys.update({"binding_sha256", "index_revision", "truncated"})
    obj(value, keys, "HTTP snapshot")
    require(type(value["body_base64"]) is str, "snapshot base64 must be text")
    raw = base64.b64decode(value["body_base64"], validate=True)
    digest(value["sha256"], "snapshot hash")
    require(sha(raw) == value["sha256"], "HTTP snapshot hash mismatch")
    require(type(value["status_code"]) is int and value["status_code"] == 200, "HTTP snapshot must be status200")
    return raw


def text_snapshot(value):
    return {"text": value, "sha256": sha(value.encode("utf-8"))}


def _context_source(context):
    # Only the first metadata line of this returned block can identify its source.
    # Quoted/body-internal header-looking text is untrusted document content.
    header = context.splitlines()[0]
    match = SOURCE_HEADER_RE.fullmatch(header)
    require(match is not None, "canonical first-line source metadata required")
    file = match.group("file")
    require(file == file.strip() and file not in {".", ".."}
            and not any(char in file for char in ("/", "\\", ":", "\0")),
            "source header needs a literal filename, not a path/alias")
    fields = match.group("metadata").split(" | ")
    kinds = []
    for field in fields:
        if re.fullmatch(r"page [1-9][0-9]*", field):
            kind = "page"
        elif re.fullmatch(r"line [1-9][0-9]*", field):
            kind = "lines"
        elif re.fullmatch(r"lines [1-9][0-9]*-[1-9][0-9]*", field):
            start, end = map(int, field[6:].split("-"))
            require(start <= end, "source header lines must be ordered")
            kind = "lines"
        else:
            require(field == "filename metadata", "unsupported source metadata field")
            kind = "synthetic"
        require(kind not in kinds, "ambiguous duplicate source metadata field")
        kinds.append(kind)
    require("synthetic" not in kinds or len(kinds) == 1, "filename metadata cannot have coordinates")
    require(kinds == sorted(kinds, key={"page": 0, "lines": 1, "synthetic": 2}.get),
            "source metadata fields must be in canonical order")
    if file.lower().endswith(".txt"):
        require("page" not in kinds, "source_locator_mismatch")
    elif file.lower().endswith(".pdf"):
        require("lines" not in kinds or "page" in kinds, "source_locator_mismatch")
    has_passage = "synthetic" not in kinds and bool(context[len(header):].strip())
    return file, has_passage


def require_topk(topk):
    require(type(topk) is int and 1 <= topk <= MAX_TOP_K, f"Web topk must be an integer from 1 to {MAX_TOP_K}")


def extract_evidence(fragment, *, topk=MAX_TOP_K, expected_sources=()):
    require_topk(topk)
    try:
        answer, contexts = parse_web_response(fragment)
    except WebResponseError as exc:
        raise WebEvidenceError(str(exc)) from exc
    require(len(contexts) <= topk, "Web source count exceeds topk")
    sources = [_context_source(context) for context in contexts]
    # Keep every header for collection and the frozen filename matcher.
    # Only qualification needs a passage in at least one matching block.
    matches = [has_passage for file, has_passage in sources if file in expected_sources]
    require(not matches or any(matches), "expected_source_without_content")
    return answer, contexts, [file for file, _ in sources]


def summarize(rows):
    total = len(rows)
    strict = sum(row["bounded"]["passed"] for row in rows)
    loose = sum(row["bounded"]["matched_count"] > 0 and row["bounded"]["source_ok"] for row in rows)
    return {"total": total, "strict_passed": strict, "loose_passed": loose,
            "strict_pass_rate": strict / total if total else 0.0,
            "loose_pass_rate": loose / total if total else 0.0,
            "avg_answer_hit_ratio": sum(row["bounded"]["hit_ratio"] or 0.0 for row in rows) / total if total else 0.0,
            "avg_latency_ms": sum(row["latency_ms"] for row in rows) / total if total else 0.0}


def verify_app_metadata(payload, expected, *, health=False):
    try:
        identity = web_app_identity(payload)
    except WebResponseError as exc:
        raise WebEvidenceError(str(exc)) from exc
    if "web_eval_binding_sha256" in payload:
        require("web_eval_binding" not in payload
                and payload["web_eval_binding_sha256"] == sha(canonical(binding_identity(expected)))
                and payload.get("index_revision") == expected["index_revision"]
                and payload.get("app_release") == expected["candidate"],
                "runtime binding/revision changed or mismatched")
    elif not health or "web_eval_binding" in payload:
        require("web_eval_binding" in payload, "live Web binding unavailable")
        require(canonical(binding_identity(payload["web_eval_binding"])) == canonical(expected),
                "runtime binding/revision changed or mismatched")
    return identity


def verify_runtime(snapshot, expected, *, previous=None):
    identity = verify_app_metadata(decode_json(snapshot_bytes(snapshot)), expected)
    require(previous is None or identity == previous, "Web application changed between observations")
    return identity


def verify_report(report, bundle, expected, *, topk=MAX_TOP_K):
    obj(report, {"schema_version", "protocol", "collection", "run_id", "benchmark", "binding",
        "runtime_pre", "runtime_post", "ordered_case_ids", "selected_case_ids", "executed_case_ids",
        "omitted_case_ids", "cases", "summary", "complete", "truncated", "factual_status",
        "runtime_attestation", "collection_errors"}, "report")
    require(report["schema_version"] == REPORT_SCHEMA and report["protocol"] == "web-html", "Web-v2 report required; legacy/Server reports cannot qualify")
    require(report["collection"] == "qualification", "diagnostic collection never qualifies")
    text(report["run_id"], "run_id")
    require(release_preflight(bundle)["approved"] is True, "benchmark/source approval blocked")
    require(canonical(report["benchmark"]) == canonical(benchmark_identity(bundle)), "benchmark/packet binding mismatch")
    binding_identity(expected)
    # The report omits the inventory. We can still reject a tag that could
    # never have passed the collector's selection check.
    require(valid_web_model_name(expected["model"]), "Invalid Web model name")
    require(canonical(binding_identity(report["binding"])) == canonical(expected), "expected runtime/model/candidate binding mismatch")
    ids = list(bundle.case_ids)
    for key in ("ordered_case_ids", "selected_case_ids", "executed_case_ids"):
        require(type(report[key]) is list and report[key] == ids, f"{key}: exact full30 order/coverage required")
    require(type(report["omitted_case_ids"]) is list and report["omitted_case_ids"] == [], "omitted cases forbidden")
    require(report["complete"] is True and report["truncated"] is False, "partial/truncated reports cannot qualify")
    require(report["factual_status"] == "unknown", "runner cannot attest factual quality")
    require(report["runtime_attestation"] == "verified" and type(report["collection_errors"]) is list
            and report["collection_errors"] == [], "runtime unavailable or collection failed")
    before = verify_runtime(report["runtime_pre"], expected)
    verify_runtime(report["runtime_post"], expected, previous=before)
    require(type(report["cases"]) is list and len(report["cases"]) == 30, "exact30 actual case rows required")
    recomputed = []
    for row, case in zip(report["cases"], bundle.seed["cases"]):
        obj(row, {"id", "question", "response", "answer", "contexts", "source_files", "bounded", "latency_ms"}, "case row")
        require(row["id"] == case["id"] and row["question"] == case["question"], "case identity/question/order mismatch")
        raw = snapshot_bytes(row["response"], response=True)
        require(row["response"]["truncated"] is False, "truncated answer cannot qualify")
        require(row["response"]["binding_sha256"] == sha(canonical(expected)), "answer runtime/model/corpus/policy binding mismatch")
        require(row["response"]["index_revision"] == expected["index_revision"], "answer revision mismatch")
        answer, contexts, files = extract_evidence(raw.decode("utf-8"), topk=topk,
                                                  expected_sources=case["expected_sources"])
        require(canonical(row["answer"]) == canonical(text_snapshot(answer)), "answer snapshot/hash mismatch")
        require(canonical(row["contexts"]) == canonical([text_snapshot(c) for c in contexts]), "full source/context snapshot mismatch")
        require(row["source_files"] == files, "source metadata mismatch")
        bounded = match_case(case, answer, files)
        require(canonical(row["bounded"]) == canonical(bounded), "bounded matcher result mismatch")
        number(row["latency_ms"], "latency_ms", integer=True)
        recomputed.append({"bounded": bounded, "latency_ms": row["latency_ms"]})
    summary = summarize(recomputed)
    obj(report["summary"], set(summary), "summary")
    for key, value in summary.items():
        number(report["summary"][key], key, integer=key in {"total", "strict_passed", "loose_passed"})
        require(report["summary"][key] == value, f"recomputed {key} mismatch")
    require(summary["total"] == 30 and summary["strict_passed"] == summary["loose_passed"] == 30
            and all(row["bounded"]["hit_ratio"] == 1.0 for row in recomputed), "every bounded case/fact must pass1.0")
    return summary


def verify_review(review, report, report_hash, bundle, expected):
    obj(review, {"schema_version", "report_sha256", "run_id", "benchmark", "binding_sha256", "reviewer", "cases"}, "review")
    require(review["schema_version"] == REVIEW_SCHEMA, "Web-v2 manual review required")
    require(review["report_sha256"] == report_hash and review["run_id"] == report["run_id"], "stale/foreign review report binding")
    require(canonical(review["benchmark"]) == canonical(benchmark_identity(bundle))
            and review["binding_sha256"] == sha(canonical(expected)), "review benchmark/runtime binding mismatch")
    text(review["reviewer"], "named whole-answer reviewer")
    require(type(review["cases"]) is list and len(review["cases"]) == 30, "all30 whole-answer reviews required")
    sources = {item["id"]: item for item in bundle.manifest["sources"]}
    for item, row, case in zip(review["cases"], report["cases"], bundle.seed["cases"]):
        obj(item, {"id", "answer_sha256", "verdict", "whole_answer_checked", "unsupported_assertions", "note", "evidence"}, "manual case")
        require(item["id"] == row["id"] and item["answer_sha256"] == row["answer"]["sha256"], "manual case/order/answer binding mismatch")
        require(item["verdict"] == "passed" and item["whole_answer_checked"] is True, "every whole answer needs manual passed verdict")
        require(type(item["unsupported_assertions"]) is list and item["unsupported_assertions"] == [], "unsupported extra assertions prevent factual pass")
        text(item["note"], "whole-answer review note")
        require(type(item["evidence"]) is list and bool(item["evidence"]), "manual evidence required")
        for evidence in item["evidence"]:
            obj(evidence, {"source_id", "source_sha256", "physical_page", "line_range", "printed_page", "note"}, "manual locator")
            require(type(evidence["source_id"]) is str and evidence["source_id"] in sources, "unknown evidence source")
            source = sources[evidence["source_id"]]
            require(evidence["source_sha256"] == source["sha256"] and source["file"] in case["expected_sources"], "manual source identity mismatch")
            page, lines = evidence["physical_page"], evidence["line_range"]
            if source["file"].lower().endswith(".pdf"):
                require(type(page) is int and page > 0 and lines is None, "PDF evidence needs physical page, not invented TXT lines")
            else:
                require(page is None and type(lines) is list and len(lines) == 2
                        and all(type(n) is int and n > 0 for n in lines) and lines[0] <= lines[1], "TXT evidence needs positive ordered lines")
            if evidence["printed_page"] is not None:
                text(evidence["printed_page"], "printed page")
            text(evidence["note"], "evidence note")


def _verified_result(report, report_hash, review_path, bundle, expected, *, max_latency_ms, topk):
    """Bind the result to the same report and review bytes that passed validation."""
    summary = verify_report(report, bundle, expected, topk=topk)
    review_raw = Path(review_path).read_bytes()
    verify_review(decode_json(review_raw), report, report_hash, bundle, expected)
    number(max_latency_ms, "max_latency_ms", integer=True)
    require(max_latency_ms == 0 or summary["avg_latency_ms"] <= max_latency_ms, "latency limit exceeded")
    return {"quality": "passed", "model": expected["model"], "candidate": expected["candidate"],
            "model_sha256": expected["model_sha256"],
            "benchmark": {"seed_sha256": bundle.seed_sha256, "manifest_sha256": bundle.manifest_sha256,
                          "source_packet_sha256": bundle.source_packet_sha256},
            "binding_sha256": sha(canonical(expected)), "report_sha256": report_hash,
            "review_sha256": sha(review_raw), "topk": topk, "summary": summary}


def check_quality(report_path, review_path, bundle, expected, *, max_latency_ms=0, topk=MAX_TOP_K):
    raw = Path(report_path).read_bytes()
    return _verified_result(decode_json(raw), sha(raw), review_path, bundle, expected,
                            max_latency_ms=max_latency_ms, topk=topk)["summary"]


def fixed_threshold(value):
    try:
        parsed = float(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("threshold must be numeric1.0") from exc
    if not math.isfinite(parsed) or parsed != 1.0:
        raise argparse.ArgumentTypeError("Web-v2 thresholds are fixed at finite1.0")
    return parsed


def parse_args():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--report", required=True)
    parser.add_argument("--model", required=True)
    parser.add_argument("--review")
    parser.add_argument("--runtime-binding")
    parser.add_argument("--candidate", help="Independently expected exact candidate SHA (CI uses CI_COMMIT_SHA)")
    parser.add_argument("--seed-file", default=str(ROOT / "eval/benchmarks/rag_eval_extended.v2.json"))
    parser.add_argument("--benchmark-manifest", default=str(ROOT / "eval/benchmarks/rag_eval_extended.v2.manifest.json"))
    parser.add_argument("--source-packet-dir")
    for key in ("strict", "loose", "hit-ratio"):
        parser.add_argument("--min-" + key, type=fixed_threshold, default=1.0)
    parser.add_argument("--max-latency-ms", type=int, default=0)
    parser.add_argument("--topk", type=int,
                        help=f"Independent source limit per answer (1-{MAX_TOP_K}). "
                             f"Web v2 omits the request, so the default checks only the ceiling of {MAX_TOP_K}.")
    parser.add_argument("--inspect-historical", action="store_true", help="nonqualifying JSON inspection; always exits1")
    return parser.parse_args()


def main():
    args = parse_args()
    try:
        topk = MAX_TOP_K if args.topk is None else args.topk
        require_topk(topk)
        raw = Path(args.report).read_bytes()
        report = decode_json(raw)
        if args.inspect_historical:
            print("Historical inspection only; no quality pass.")
            return 1
        require(type(report) is dict and report.get("schema_version") == REPORT_SCHEMA, "Web-v2 report required; legacy/Server cannot qualify")
        require(args.review and args.runtime_binding and args.source_packet_dir, "review, runtime-binding and source-packet-dir are required")
        expected = binding_identity(read_json(args.runtime_binding))
        require(expected["model"] == args.model, "requested model mismatch")
        require(args.candidate == expected["candidate"], "independently expected candidate mismatch/missing")
        bundle = load_benchmark(args.seed_file, args.benchmark_manifest, source_packet_dir=args.source_packet_dir)
        result = _verified_result(report, sha(raw), args.review, bundle, expected,
                                  max_latency_ms=args.max_latency_ms, topk=topk)
        result["topk_explicit"] = args.topk is not None
        print(json.dumps(result, allow_nan=False))
        return 0
    except (OSError, ValueError, TypeError, KeyError, BenchmarkContractError) as exc:
        print("Web quality gate rejected: " + str(exc), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
