#!/usr/bin/env python3
"""Read-only Server API-v1 evaluation with explicit benchmark-v2 protocols.

Structural checks, bounded text matches, and attributed manual factual review
are separate evidence. A successful substring check is never a factual pass.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import socket
import stat
import sys
import tempfile
import time
import uuid
from datetime import datetime, timezone
from http.client import HTTPException
from pathlib import Path, PurePosixPath, PureWindowsPath
from urllib.error import HTTPError, URLError
from urllib.parse import unquote, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

benchmark = None  # Loaded only for explicit v2 commands; legacy/help stay standalone.


ROOT = Path(__file__).resolve().parent.parent
REPORT_ROOT = ROOT / "temp"
# Windows rename is exclusive. On POSIX, link creates a name without replacing.
_publish_new = os.rename if os.name == "nt" else os.link
SCHEMA = "localrag.server-eval.v1"
REVIEW_SCHEMA = "localrag.server-eval-review.v1"
V2_SCHEMA = "localrag.server-eval.v2"
V2_REVIEW_SCHEMA = "localrag.server-eval-review.v2"
V2_QUALITY_SCHEMA = "localrag.server-quality-check.v2"
V2_CORPUS_SCHEMA = "localrag.server-eval-corpus.v1"
MODEL_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,199}\Z")
ID_RE = re.compile(r"[A-Za-z0-9_.-]{1,80}\Z")
ROLE_RE = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}\Z")  # API v1 QueryRequest.role
REVISION_RE = re.compile(r"[A-Za-z0-9_.:-]{1,160}\Z")
MAX_RESPONSE = 1024 * 1024
MAX_REPORT = 32 * 1024 * 1024
API_CODES = {"unauthorized", "forbidden", "model_forbidden", "not_found", "operation_conflict",
             "body_too_large", "validation_error", "queue_full", "index_not_ready",
             "model_unavailable", "dependency_unavailable", "query_timeout", "internal_error"}


class EvalError(Exception):
    """Expose codes, statuses and generated recovery basenames, never remote text."""

    def __init__(self, code, http_status=None, api_code=None, *, recovery_file=None):
        super().__init__(code)
        self.code, self.http_status, self.api_code = code, http_status, api_code
        self.recovery_file = recovery_file

    def as_dict(self):
        result = {"code": self.code, "http_status": self.http_status, "api_code": self.api_code}
        if self.recovery_file:
            result["recovery_file"] = self.recovery_file
        return result


class SafeParser(argparse.ArgumentParser):
    def error(self, message):
        # argparse normally echoes unknown arguments, including accidental keys.
        self.exit(2, "Invalid arguments; use --help.\n")


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def digest(value):
    raw = value if isinstance(value, bytes) else json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def normalize_text(value):
    return " ".join(re.sub(r"\b([a-zа-яё])\.\s*", r"\1.", value.casefold()).split())


def strict_json(raw):
    def pairs(items):
        result = {}
        for name, value in items:
            if name in result:
                raise ValueError("duplicate JSON key")
            result[name] = value
        return result

    def constant(value):
        raise ValueError("nonfinite JSON constant")

    def finite(value):
        if type(value) is float and not math.isfinite(value):
            raise ValueError("nonfinite JSON number")
        if type(value) is dict:
            for item in value.values():
                finite(item)
        elif type(value) is list:
            for item in value:
                finite(item)

    value = json.loads(raw.decode("utf-8-sig"), object_pairs_hook=pairs, parse_constant=constant)
    finite(value)
    return value


def read_json(path, limit=MAX_REPORT):
    try:
        with Path(path).open("rb") as stream:
            raw = stream.read(limit + 1)
        if len(raw) > limit:
            raise EvalError("input_too_large")
        value = strict_json(raw)
        return value, raw
    except (OSError, UnicodeError, ValueError, RecursionError):
        raise EvalError("invalid_input_file") from None


def load_seed(path):
    rows, raw = read_json(path)
    if not isinstance(rows, list) or not rows or len(rows) > 1000:
        raise EvalError("invalid_seed")
    seen = set()
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get("id"), str) or not ID_RE.fullmatch(row["id"]):
            raise EvalError("invalid_seed")
        if row["id"] in seen or not isinstance(row.get("question"), str) or not 1 <= len(row["question"].strip()) <= 8000:
            raise EvalError("invalid_seed")
        seen.add(row["id"])
        for field in ("expected_contains", "forbidden_contains", "expected_sources"):
            values = row.get(field, [])
            if not isinstance(values, list) or len(values) > 100 or any(
                not isinstance(item, str) or not item.strip() or len(item) > 2000 for item in values
            ):
                raise EvalError("invalid_seed")
        if "expected_source" in row and (not isinstance(row["expected_source"], str) or not row["expected_source"].strip()):
            raise EvalError("invalid_seed")
    return rows, digest(raw)


def select_cases(seed, case_ids):
    requested = set(case_ids or [])
    if len(requested) != len(case_ids or []) or requested - {row["id"] for row in seed}:
        raise EvalError("invalid_case_selection")
    return [row for row in seed if not requested or row["id"] in requested]


def load_key(args):
    filename = args.key_file or os.environ.get("LOCALRAG_API_KEY_FILE")
    try:
        if filename:
            path = Path(filename)
            if os.name == "posix" and path.stat().st_mode & 0o027:
                raise EvalError("unsafe_key_file_permissions")
            with path.open("rb") as stream:
                raw = stream.read(4097)
            if len(raw) > 4096:
                raise EvalError("invalid_api_key")
            key = raw.decode("utf-8-sig").strip()
        else:
            key = os.environ.get(args.key_env, "").strip()
    except (OSError, UnicodeError):
        raise EvalError("unreadable_key_file") from None
    if not 16 <= len(key) <= 512 or not key.isascii() or any(ord(char) < 33 or ord(char) > 126 for char in key) or key.startswith(("{", "[")):
        raise EvalError("invalid_or_missing_api_key")
    return key


def _read_http_body(response, limit):
    """Read one bounded response, including the byte count promised by HTTP."""
    lengths = response.headers.get_all("Content-Length", [])
    transfers = response.headers.get_all("Transfer-Encoding", [])
    if len(lengths) > 1 or (lengths and transfers):
        raise EvalError("invalid_http_response", response.status)
    if transfers and (len(transfers) != 1 or transfers[0].lower() != "chunked"):
        raise EvalError("invalid_http_response", response.status)

    expected = None
    if lengths:
        value = lengths[0].strip(" \t")
        if not value.isascii() or not value.isdecimal():
            raise EvalError("invalid_http_response", response.status)
        digits = value.lstrip("0") or "0"
        # Compare as decimal text before converting untrusted lengths to int.
        maximum = str(limit)
        if (len(digits), digits) > (len(maximum), maximum):
            raise EvalError("response_too_large", response.status)
        expected = int(digits)

    # HTTPResponse.read(n) can return a short body without raising IncompleteRead.
    # Keep a bounded read for chunked and connection-delimited messages too.
    raw = response.read(limit + 1)
    if len(raw) > limit:
        raise EvalError("response_too_large", response.status)
    if expected is not None and len(raw) != expected:
        raise EvalError("incomplete_response", response.status)
    return raw


class V1Client:
    def __init__(self, base_url, key, timeout):
        try:
            parts = urlsplit(base_url)
            if parts.scheme not in {"http", "https"} or not parts.hostname or parts.username is not None or parts.password is not None:
                raise ValueError
            if parts.path not in {"", "/"} or parts.query or parts.fragment or parts.port == 0:
                raise ValueError
        except ValueError:
            raise EvalError("invalid_base_url") from None
        self.base_url = base_url.rstrip("/")
        self.key, self.timeout = key, timeout
        self.opener = build_opener(NoRedirect())

    def request(self, path, payload=None, *, authenticated=True, request_id=None):
        request_id = request_id or "server-eval-" + uuid.uuid4().hex
        headers = {"Accept": "application/json", "X-Request-ID": request_id}
        if authenticated:
            headers["Authorization"] = "Bearer " + self.key
        data = None
        if payload is not None:
            data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json"
        else:
            headers["Cache-Control"] = "no-cache, no-store"
        request = Request(self.base_url + path, data=data, headers=headers)
        try:
            with self.opener.open(request, timeout=self.timeout) as response:
                if response.status != 200:
                    raise EvalError("unexpected_http_status", response.status)
                raw = _read_http_body(response, MAX_RESPONSE)
                header_ids = response.headers.get_all("X-Request-ID", [])
                header_id = header_ids[0] if len(header_ids) == 1 else None
                value = strict_json(raw)
                if not isinstance(value, dict):
                    raise EvalError("invalid_json_shape", 200)
                return value, request_id, header_id
        except HTTPError as error:
            api_code = None
            try:
                value = strict_json(_read_http_body(error, 4096))
                code = value.get("error", {}).get("code")
                if code in API_CODES:
                    api_code = code
            except (EvalError, ValueError, UnicodeError, AttributeError, TypeError, RecursionError, OSError, HTTPException):
                # The status is still usable even when the error body is not.
                pass
            finally:
                error.close()
            code = "redirect_refused" if 300 <= error.code < 400 else "http_error"
            raise EvalError(code, error.code, api_code) from None
        except (TimeoutError, socket.timeout):
            raise EvalError("timeout") from None
        except URLError as error:
            code = "timeout" if isinstance(error.reason, (TimeoutError, socket.timeout)) else "network_error"
            raise EvalError(code) from None
        except (UnicodeError, ValueError, RecursionError):
            raise EvalError("invalid_json", 200) from None
        except OSError:
            raise EvalError("network_error") from None
        except HTTPException:
            raise EvalError("invalid_http_response") from None


def valid_source_path(value):
    if not isinstance(value, str) or not value or len(value) > 2000:
        return False
    # Also reject encoded traversal/drive paths, without treating API paths as
    # a proof of actual server filesystem confinement.
    path = value
    for _ in range(4):
        if "\\" in path or any(ord(char) < 32 for char in path) or PureWindowsPath(path).drive:
            return False
        if path.startswith("/") or any(part in {"", ".", ".."} for part in path.split("/")):
            return False
        decoded = unquote(path)
        if decoded == path:
            return True
        path = decoded
    return False


def valid_source(source):
    fields = {"file", "synthetic", "excerpt", "page", "line_start", "line_end", "score", "score_kind"}
    if not isinstance(source, dict) or not fields.issubset(source) or not valid_source_path(source.get("file")):
        return False
    if type(source.get("synthetic")) is not bool or not isinstance(source.get("excerpt"), str) or len(source["excerpt"]) > 2000:
        return False
    for field in ("page", "line_start", "line_end"):
        if field not in source or (source[field] is not None and (type(source[field]) is not int or source[field] < 1)):
            return False
    start, end = source["line_start"], source["line_end"]
    if (start is None) != (end is None) or (start is not None and end < start):
        return False
    if source["synthetic"] and any(source[field] is not None for field in ("page", "line_start", "line_end")):
        return False
    score = source.get("score")
    if score is None:
        return "score" in source and source.get("score_kind") is None
    try:
        return type(score) in (int, float) and math.isfinite(score) and source.get("score_kind") == "hybrid_rank"
    except OverflowError:
        return False


def validate_answer(value, model, revision, request_id, header_id, role, language, *, top_k=8):
    violations = []
    if value.get("request_id") != request_id or header_id != request_id:
        violations.append("request_id_mismatch")
    if value.get("model") != model:
        violations.append("model_mismatch")
    if value.get("index_revision") != revision:
        violations.append("index_revision_mismatch")
    valid_top_k = type(top_k) is int and 1 <= top_k <= 50
    if (value.get("role") != role or value.get("role_style") != "balanced"
            or value.get("answer_language") != language or not valid_top_k):
        violations.append("query_policy_mismatch")
    if not isinstance(value.get("answer"), str) or not value["answer"].strip() or len(value["answer"]) > 64000:
        violations.append("invalid_answer")
    if type(value.get("duration_ms")) is not int or value["duration_ms"] < 0:
        violations.append("invalid_duration")
    sources = value.get("sources")
    if not valid_top_k:
        return violations
    if isinstance(sources, list) and len(sources) > top_k:
        # Count retrieval slots, including repeated paths and filename headers.
        violations.append("source_count_exceeds_top_k")
    elif not isinstance(sources, list) or not sources or not all(valid_source(source) for source in sources):
        violations.append("invalid_sources")
    elif not any(not source["synthetic"] and source["excerpt"].strip() for source in sources):
        violations.append("no_extracted_source_content")
    return violations


def bounded_checks(case, answer, sources):
    normalized = normalize_text(answer)
    expected = case.get("expected_contains", [])
    forbidden = case.get("forbidden_contains", [])
    hits = [text for text in expected if normalize_text(text) in normalized]
    forbidden_hits = [text for text in forbidden if normalize_text(text) in normalized]
    expected_sources = case.get("expected_sources") or ([case["expected_source"]] if case.get("expected_source") else [])
    actual = [source["file"] for source in sources]
    matches = [name for name in expected_sources if any(
        normalize_text(name) == normalize_text(file if "/" in name else PurePosixPath(file).name)
        for file in actual
    )]
    configured = bool(expected and expected_sources)
    passed = configured and len(hits) == len(expected) and bool(matches) and not forbidden_hits
    return {"status": "passed" if passed else ("failed" if configured or forbidden_hits else "unknown"),
            "expected_count": len(expected), "answer_hits": hits, "forbidden_hits": forbidden_hits,
            "source_matches": matches, "scope": "normalized_substrings_and_metadata_filenames_only"}


def ready_index(value):
    return (value.get("ready") is True and value.get("status") in ("ready_ask", "ready_loaded", "changes_detected") and
            type(value.get("indexed_file_count")) is int and value["indexed_file_count"] > 0 and
            type(value.get("needs_reindex")) is bool and isinstance(value.get("index_revision"), str) and
            bool(REVISION_RE.fullmatch(value["index_revision"])))


def _clean_v2_index(value):
    # An index can still answer queries after the corpus has changed.
    return (ready_index(value) and value["status"] in ("ready_ask", "ready_loaded")
            and value["needs_reindex"] is False)


def _model_available(data, model):
    models = data.get("models")
    if not isinstance(models, list):
        return False
    available = {}
    for row in models:
        name = row.get("name") if isinstance(row, dict) else None
        if (not isinstance(name, str) or not MODEL_RE.fullmatch(name) or name in available
                or type(row.get("available")) is not bool):
            return False
        available[name] = row["available"]
    return available.get(model) is True


def _role_available(data, role, language):
    roles = data.get("roles")
    if not isinstance(roles, list):
        return False
    ids = set()
    for row in roles:
        name = row.get("id") if isinstance(row, dict) else None
        if not isinstance(name, str) or not ROLE_RE.fullmatch(name) or name in ids:
            return False
        ids.add(name)
    for field, selected in (("languages", language), ("styles", "balanced")):
        options = data.get(field)
        if (not isinstance(options, list) or not all(isinstance(item, str) for item in options)
                or selected not in options):
            return False
    return role in ids


def preflight(client, model, role, language, expected_revision, checks):
    def check(name, path, verify, authenticated=True):
        try:
            payload, _, _ = client.request(path, authenticated=authenticated)
            if not verify(payload):
                raise EvalError(name + "_not_ready")
            checks.append({"name": name, "status": "passed", "error": None})
            return payload
        except EvalError as error:
            checks.append({"name": name, "status": "failed", "error": error.as_dict()})
            raise

    check("live", "/health/live", lambda data: data.get("status") == "live", False)
    check("ready", "/health/ready", lambda data: data.get("status") == "ready", False)
    index = check("index", "/api/v1/index", lambda data: ready_index(data) and
                  (expected_revision is None or data["index_revision"] == expected_revision))
    check("model", "/api/v1/models", lambda data: _model_available(data, model))
    check("role", "/api/v1/roles", lambda data: _role_available(data, role, language))
    return index["index_revision"]


def contains_secret(value, key):
    if isinstance(value, str):
        return key in value or key in unquote(value)
    if isinstance(value, dict):
        return any(contains_secret(str(name), key) or contains_secret(item, key) for name, item in value.items())
    if isinstance(value, list):
        return any(contains_secret(item, key) for item in value)
    return False


def read_restore_control(path):
    control, raw = read_json(path, limit=65536)
    fields = {"index_revision", "indexed_file_count", "model", "role", "answer_language",
              "question", "answer_contains", "source_file", "excerpt_contains"}
    if (not isinstance(control, dict) or set(control) != fields
            or type(control["indexed_file_count"]) is not int or control["indexed_file_count"] < 1
            or any(not isinstance(control[k], str) or not control[k].strip()
                   for k in fields - {"indexed_file_count"})
            or not REVISION_RE.fullmatch(control["index_revision"]) or not MODEL_RE.fullmatch(control["model"])
            or not ROLE_RE.fullmatch(control["role"]) or control["answer_language"] not in ("en", "ru", "nl", "zh", "he")
            or not valid_source_path(control["source_file"]) or len(control["question"]) > 8000
            or len(control["excerpt_contains"]) > 2000):
        raise EvalError("invalid_restore_control")
    return control, digest(raw)


def check_restored(args):
    """Compare one restored service with a saved control. Never collect benchmark answers."""
    ids = []
    step = "settings"

    def exchange(name, path, payload=None, *, authenticated=True):
        nonlocal step
        step = name
        rid = "restore-" + uuid.uuid4().hex
        ids.append(rid)  # Keep the local ID even if the request times out.
        data, _, echo = client.request(path, payload, authenticated=authenticated, request_id=rid)
        if echo != rid:
            raise EvalError("request_id_mismatch")
        if contains_secret(data, key):
            raise EvalError("secret_in_response")
        return data, rid, echo

    def read(name, path, *, authenticated=True):
        return exchange(name, path, authenticated=authenticated)[0]

    def check_index(name):
        index = read(name, "/api/v1/index")
        if (not ready_index(index) or index["status"] != "ready_loaded" or index["needs_reindex"]
                or index["index_revision"] != control["index_revision"]
                or index["indexed_file_count"] != control["indexed_file_count"]):
            raise EvalError("restored_index_mismatch")

    try:
        control, control_sha256 = read_restore_control(args.control_file)
        if args.control_sha256 is not None and args.control_sha256 != control_sha256:
            raise EvalError("control_sha256_mismatch")
        key = load_key(args)
        if contains_secret([args.base_url, control], key):
            raise EvalError("secret_in_request_settings")
        client = V1Client(args.base_url, key, args.timeout)
        for name in ("live", "ready"):
            if read(name, "/health/" + name, authenticated=False).get("status") != name:
                raise EvalError("service_unavailable")
        check_index("index")
        model, role, language = control["model"], control["role"], control["answer_language"]
        models = read("models", "/api/v1/models")
        if models.get("default_model") != model or not _model_available(models, model):
            raise EvalError("default_model_unavailable")
        roles = read("roles", "/api/v1/roles")
        if not _role_available(roles, role, language):
            raise EvalError("role_unavailable")
        selected = next(row for row in roles["roles"] if row["id"] == role)
        if selected.get("custom") is not role.startswith("custom-"):
            raise EvalError("role_unavailable")
        query = {"question": control["question"], "model": model, "role": role, "role_style": "balanced",
                 "answer_language": language, "include_sources": True}
        answer, request_id, header_id = exchange("query", "/api/v1/query", query)
        violations = validate_answer(answer, model, control["index_revision"], request_id, header_id, role, language)
        if violations:
            raise EvalError(violations[0])
        if control["answer_contains"] not in answer["answer"]:
            raise EvalError("answer_mismatch")
        if not any(not row["synthetic"] and row["file"] == control["source_file"]
                   and control["excerpt_contains"] in row["excerpt"] for row in answer["sources"]):
            raise EvalError("source_mismatch")
        check_index("after")
        step, error = "complete", None
    except EvalError as exc:
        error = exc.code
    except (ValueError, RecursionError, OSError):
        error = "invalid_control_or_response"
    result = {"ok": error is None, "step": step, "error": error, "correlation_ids": ids,
              "qualification_eligible": False}
    if error is None:
        result.update(control_sha256=control_sha256, control_sha256_verified=args.control_sha256 is not None)
    return result


def summarize(report):
    rows = report["cases"]
    executed = [row for row in rows if row["execution"] == "attempted"]
    failed = sum(row["structural"]["status"] != "passed" or
                 (report["gate"] == "bounded" and row["bounded"]["status"] != "passed") for row in executed)
    return {"total": report["benchmark"]["total"], "selected": len(rows), "executed": len(executed),
            "omitted": report["benchmark"]["total"] - len(rows), "not_executed": len(rows) - len(executed),
            "answered": sum(row["result"] is not None for row in rows), "failed": failed,
            "structural_passed": sum(row["structural"]["status"] == "passed" for row in rows),
            "bounded_passed": sum(row["bounded"]["status"] == "passed" for row in rows),
            "factual_passed": 0, "factual_unknown": len(rows),
            "full_seed_executed": len(executed) == report["benchmark"]["total"]}


def run_evaluation(args, seed, seed_hash, key):
    selected = select_cases(seed, args.case_ids)
    report = {"schema_version": SCHEMA, "report_id": uuid.uuid4().hex,
              "created_at": datetime.now(timezone.utc).isoformat(),
              "evidence": {"kind": args.evidence_kind, "basis": "operator_declared_not_attested"},
              "gate": args.gate, "model": args.model, "candidate_ref": args.candidate_ref,
              "policy": {"role": args.role, "answer_language": args.language, "role_style": "balanced", "top_k": args.top_k},
              "benchmark": {"seed_sha256": seed_hash, "total": len(seed),
                            "selected_ids": [row["id"] for row in selected],
                            "omitted_ids": [row["id"] for row in seed if row not in selected]},
              "index_revision": None, "preflight": [], "postflight": {"status": "not_run"},
              "cases": [], "error": None, "outcome": "not_run", "exit_code": 2,
              "factual_grounding": {"status": "unknown", "automatically_verified": False}}
    for case in selected:
        report["cases"].append({"id": case["id"], "execution": "not_run", "request_id": None,
            "latency_ms": None, "result": None, "answer_sha256": None, "sources_sha256": None,
            "structural": {"status": "not_run", "violations": []},
            "bounded": {"status": "not_run"}, "factual_grounding": "unknown", "error": None})
    try:
        client = V1Client(args.base_url, key, args.timeout)
        report["target"] = {"base_url": client.base_url, "build_identity": "candidate_ref_is_operator_declared"}
        revision = preflight(client, args.model, args.role, args.language, args.index_revision, report["preflight"])
        report["index_revision"] = revision
        for case, row in zip(selected, report["cases"]):
            row["execution"] = "attempted"
            started = time.perf_counter()
            try:
                value, request_id, header_id = client.request("/api/v1/query", {
                    "question": case["question"], "model": args.model, "role": args.role,
                    "role_style": "balanced", "answer_language": args.language,
                    "top_k": args.top_k, "include_sources": True})
                row["request_id"] = request_id
                if contains_secret(value, key):
                    raise EvalError("secret_in_response")
                violations = validate_answer(value, args.model, revision, request_id, header_id, args.role, args.language,
                                             top_k=args.top_k)
                row["structural"] = {"status": "failed" if violations else "passed", "violations": violations}
                if {"model_mismatch", "index_revision_mismatch", "request_id_mismatch",
                    "source_count_exceeds_top_k"}.intersection(violations):
                    # Stop on the first unbound/incorrect snapshot, particularly
                    # when the backend ignores the explicitly selected model.
                    raise EvalError("snapshot_mismatch")
                if not violations:
                    # Store only documented fields; never echo arbitrary errors,
                    # headers or extra metadata returned by a server/proxy.
                    row["result"] = {name: value[name] for name in (
                        "request_id", "answer", "model", "answer_language", "role", "role_style",
                        "sources", "index_revision", "duration_ms")}
                    row["result"]["sources"] = [{name: source[name] for name in (
                        "file", "page", "line_start", "line_end", "excerpt", "score", "score_kind", "synthetic")}
                        for source in value["sources"]]
                    row["answer_sha256"] = digest(value["answer"])
                    row["sources_sha256"] = digest(row["result"]["sources"])
                    row["bounded"] = bounded_checks(case, value["answer"], row["result"]["sources"])
            except EvalError as error:
                row["error"] = error.as_dict()
                if row["structural"]["status"] != "failed":
                    row["structural"] = {"status": "failed", "violations": [error.code]}
                # No retry, including after timeout: inference can still own its
                # server slot. Untouched selected cases remain not_executed.
                raise
            finally:
                row["latency_ms"] = int((time.perf_counter() - started) * 1000)
        final_index, _, _ = client.request("/api/v1/index")
        stable = ready_index(final_index) and final_index.get("index_revision") == revision
        report["postflight"] = {"status": "passed" if stable else "failed", "revision_unchanged": stable}
        if not stable:
            raise EvalError("index_revision_changed")
        report["exit_code"] = 0
    except EvalError as error:
        report["error"] = error.as_dict()
    except KeyboardInterrupt:
        report["error"] = EvalError("interrupted").as_dict()
        report["exit_code"] = 130
    report["summary"] = summarize(report)
    if report["exit_code"] == 0 and report["summary"]["failed"]:
        report["exit_code"] = 1
    if report["exit_code"] == 0 and args.require_full and not report["summary"]["full_seed_executed"]:
        report["error"] = EvalError("partial_seed_not_full_gate").as_dict()
        report["exit_code"] = 1
    report["outcome"] = "passed_selected_" + args.gate if report["exit_code"] == 0 else "failed"
    return report


def check_quality(report, raw_report, seed, seed_hash, review, model):
    """Fail closed; recompute matches/coverage instead of trusting summary rates."""
    reasons = []
    expected_ids = [row["id"] for row in seed]
    if report.get("schema_version") != SCHEMA or report.get("evidence", {}).get("kind") != "real_model":
        reasons.append("real_model_evidence_required")
    if (report.get("model") != model or not isinstance(report.get("candidate_ref"), str) or
        not re.fullmatch(r"[0-9a-f]{40}", report["candidate_ref"])):
        reasons.append("model_and_candidate_required")
    benchmark = report.get("benchmark", {})
    cases = report.get("cases", [])
    if (benchmark.get("seed_sha256") != seed_hash or benchmark.get("total") != len(seed) or
        benchmark.get("selected_ids") != expected_ids or benchmark.get("omitted_ids") != [] or
        not isinstance(cases, list) or [row.get("id") for row in cases] != expected_ids):
        reasons.append("full_original_seed_required")
        cases = []
    preflight_checks = report.get("preflight", [])
    if ([row.get("name") for row in preflight_checks] != ["live", "ready", "index", "model", "role"] or
        any(row.get("status") != "passed" for row in preflight_checks) or report.get("error") is not None or
        report.get("postflight", {}).get("status") != "passed" or report.get("exit_code") != 0):
        reasons.append("successful_execution_required")
    revision = report.get("index_revision")
    if not isinstance(revision, str) or not REVISION_RE.fullmatch(revision):
        reasons.append("index_revision_required")
    review_valid = (isinstance(review, dict) and review.get("schema_version") == REVIEW_SCHEMA and
                    review.get("report_sha256") == digest(raw_report) and
                    isinstance(review.get("reviewer"), str) and bool(review["reviewer"].strip()))
    reviewed = review.get("cases", []) if review_valid else []
    if not isinstance(reviewed, list) or [item.get("id") for item in reviewed] != expected_ids:
        reviewed = []
        review_valid = False
    if not review_valid:
        reasons.append("report_bound_full_manual_review_required")
    policy = report.get("policy")
    if not isinstance(policy, dict):
        policy = {}
    for index, (case, row) in enumerate(zip(seed, cases)):
        value = row.get("result")
        if (row.get("execution") != "attempted" or row.get("error") is not None or not isinstance(value, dict) or
            row.get("structural", {}).get("status") != "passed"):
            reasons.append("case_execution_failed")
            continue
        request_id = row.get("request_id")
        if not isinstance(request_id, str) or not request_id.startswith("server-eval-") or validate_answer(
            value, model, revision, request_id, request_id, policy.get("role"), policy.get("answer_language"),
            top_k=policy.get("top_k")
        ):
            reasons.append("case_contract_failed")
            continue
        bounded = bounded_checks(case, value["answer"], value["sources"])
        if bounded["status"] != "passed":
            reasons.append("bounded_assertions_failed_or_unknown")
        if row.get("answer_sha256") != digest(value["answer"]) or row.get("sources_sha256") != digest(value["sources"]):
            reasons.append("case_snapshot_hash_mismatch")
        if review_valid:
            item = reviewed[index]
            evidence = item.get("evidence", [])
            if (item.get("verdict") != "pass" or item.get("answer_sha256") != row.get("answer_sha256") or
                item.get("sources_sha256") != row.get("sources_sha256") or not isinstance(evidence, list) or not evidence or
                not all(isinstance(ref, dict) and valid_source_path(ref.get("file")) and
                        type(ref.get("line_start")) is int and type(ref.get("line_end")) is int and
                        1 <= ref["line_start"] <= ref["line_end"] and isinstance(ref.get("note"), str) and ref["note"].strip()
                        for ref in evidence)):
                reasons.append("manual_review_failed_or_unknown")
    reasons = sorted(set(reasons))
    return {"schema_version": "localrag.server-quality-check.v1", "reasons": reasons,
            "status": "failed_or_incomplete" if reasons else "passed_with_manual_attestation",
            "automatically_verified_factual_accuracy": False,
            "review_basis": "operator_attestation_not_automatic_entailment",
            "total": len(seed), "report_sha256": digest(raw_report), "exit_code": 1 if reasons else 0}


def v2_shape(value, fields):
    if type(value) is not dict or set(value) != set(fields):
        raise EvalError("invalid_v2_schema")


def v2_text(value, limit=2000):
    return type(value) is str and 0 < len(value.strip()) <= limit and not any(ord(c) < 32 for c in value)


def v2_hash(value):
    return type(value) is str and re.fullmatch(r"[0-9a-f]{64}", value) is not None


def contract_module():
    global benchmark
    if benchmark is None:
        import importlib
        import importlib.util
        if __package__:
            benchmark = importlib.import_module(__package__ + ".benchmark_contract")
        else:
            spec = importlib.util.spec_from_file_location("benchmark_contract", Path(__file__).with_name("benchmark_contract.py"))
            module = importlib.util.module_from_spec(spec)
            sys.modules[spec.name] = module
            spec.loader.exec_module(module)
            benchmark = module
    return benchmark


def load_v2_bundle(args):
    module = contract_module()
    # Bound input reads before delegating to the frozen file contract.
    seed, _ = read_json(args.seed_file)
    read_json(args.benchmark_manifest)
    try:
        for name in module.packet_files(seed):
            if (Path(args.source_packet_dir) / name).stat().st_size > MAX_REPORT:
                raise EvalError("input_too_large")
        return module.load_benchmark(args.seed_file, args.benchmark_manifest,
                                     source_packet_dir=args.source_packet_dir)
    except module.BenchmarkContractError:
        raise EvalError("benchmark_contract_rejected") from None


def load_v2_corpus(path, bundle, model):
    corpus, raw = read_json(path)
    validate_v2_corpus(corpus, bundle, model)
    return corpus, digest(raw)


def validate_v2_corpus(corpus, bundle, model):
    """Validate the operator declaration and return its literal filename to SHA-256 map."""
    v2_shape(corpus, {"schema_version", "model", "model_digest", "embedding_model", "embedding_digest", "files", "attestation"})
    v2_shape(corpus["attestation"], {"kind", "reviewer"})
    if (corpus["schema_version"] != V2_CORPUS_SCHEMA or corpus["model"] != model or
        not v2_hash(corpus["model_digest"]) or not v2_hash(corpus["embedding_digest"]) or
        not v2_text(corpus["embedding_model"]) or corpus["attestation"]["kind"] != "operator_declared" or
        not v2_text(corpus["attestation"]["reviewer"], 200) or type(corpus["files"]) is not list or not corpus["files"]):
        raise EvalError("invalid_v2_corpus")
    actual = {}
    for source in corpus["files"]:
        v2_shape(source, {"file", "sha256", "bytes"})
        file = source["file"]
        if (not valid_source_path(file) or "/" in file or file in actual or not v2_hash(source["sha256"]) or
            type(source["bytes"]) is not int or source["bytes"] < 1):
            raise EvalError("invalid_v2_corpus")
        actual[file] = source["sha256"]
    if any(actual.get(s["file"]) != s["sha256"] for s in bundle.manifest["sources"]):
        raise EvalError("v2_corpus_source_mismatch")
    return actual


def v2_source_mismatch(sources, corpus_files, observed_paths, indexed_count):
    """Check each SourceRef's location and its identity across the entire report."""
    for source in sources:
        path = source["file"]
        name = PurePosixPath(path).name
        if name not in corpus_files:
            return "source_not_in_corpus"
        # A v1 inventory has a single digest per literal filename. Repeated
        # chunks are fine, but two distinct paths cannot share this identity.
        if observed_paths.setdefault(name, path) != path:
            return "ambiguous_source_path"
        if type(indexed_count) is int and len(observed_paths) > indexed_count:
            return "source_count_exceeds_index"
        if name.lower().endswith(".txt") and source["page"] is not None:
            return "source_locator_mismatch"
        # PDF line numbers restart on each page. An unknown location makes no line claim.
        if name.lower().endswith(".pdf") and source["line_start"] is not None and source["page"] is None:
            return "source_locator_mismatch"
    return None


def validate_v2_expected(model, candidate, policy, corpus_hash, revision, *, diagnostic=False):
    v2_shape(policy, {"role", "answer_language", "role_style", "top_k"})
    if (type(model) is not str or not MODEL_RE.fullmatch(model) or
        type(candidate) is not str or not re.fullmatch(r"[0-9a-f]{40}", candidate) or
        type(policy["role"]) is not str or not ROLE_RE.fullmatch(policy["role"]) or
        policy["answer_language"] not in ("en", "ru", "nl", "zh", "he") or policy["role_style"] != "balanced" or
        type(policy["top_k"]) is not int or not 1 <= policy["top_k"] <= 50 or not v2_hash(corpus_hash) or
        not ((diagnostic and revision is None) or (type(revision) is str and REVISION_RE.fullmatch(revision)))):
        raise EvalError("invalid_v2_expected_identity")


def v2_policy(args):
    return {"role": args.role, "answer_language": args.language, "role_style": "balanced", "top_k": args.top_k}


def v2_identity(bundle, model, candidate, policy, corpus, corpus_hash, revision=None, index_hash=None):
    return {"benchmark": {"schema_version": bundle.seed["schema_version"], "version": bundle.seed["version"],
                          "matcher_version": bundle.seed["matcher_version"], "seed_sha256": bundle.seed_sha256,
                          "manifest_sha256": bundle.manifest_sha256, "source_packet_sha256": bundle.source_packet_sha256},
            "candidate_ref": candidate, "model": model, "policy": policy,
            "corpus_input_sha256": corpus_hash, "corpus_snapshot_sha256": digest(corpus),
            "model_digest": corpus["model_digest"], "embedding_model": corpus["embedding_model"],
            "embedding_digest": corpus["embedding_digest"], "index_revision": revision,
            "index_snapshot_sha256": index_hash}


def v2_request(case, model, policy):
    return {"question": case["question"], "model": model, **policy, "include_sources": True}


def v2_bounded(case, value):
    module = contract_module()
    try:
        return module.match_case(case, value["answer"], [PurePosixPath(s["file"]).name for s in value["sources"]])
    except module.BenchmarkContractError:
        raise EvalError("invalid_v2_match_input") from None


def v2_summary(report):
    rows = report["cases"]
    attempted = [r for r in rows if r["execution"] == "attempted"]
    ids = report["selection"]["ordered_ids"]
    return {"total": 30, "selected": len(rows), "executed": len(attempted), "omitted": 30-len(rows),
            "not_executed": len(rows)-len(attempted), "answered": sum(r["result"] is not None for r in rows),
            "structural_passed": sum(r["structural"]["status"] == "passed" for r in rows),
            "bounded_passed": sum(r["bounded"].get("passed") is True for r in rows),
            "bounded_unknown": sum(r["bounded"].get("status") == "unknown" for r in rows),
            "factual_passed": 0, "factual_unknown": 30,
            "full_seed_executed": [r["id"] for r in attempted] == ids,
            "executed_ids": [r["id"] for r in attempted]}


def run_evaluation_v2(args, bundle, corpus, corpus_hash, key):
    source_check = contract_module().release_preflight(bundle)
    selected = select_cases(bundle.seed["cases"], args.case_ids)
    diagnostic = args.diagnostic
    if not diagnostic and (not source_check["approved"] or args.evidence_kind != "real_model" or
                           len(selected) != 30 or not args.index_revision):
        raise EvalError("benchmark_not_approved_for_qualification")
    if args.require_full and len(selected) != 30:
        raise EvalError("partial_seed_not_full_gate")
    validate_v2_expected(args.model, args.candidate_ref, v2_policy(args), corpus_hash, args.index_revision, diagnostic=diagnostic)
    corpus_files = validate_v2_corpus(corpus, bundle, args.model)
    identity = v2_identity(bundle, args.model, args.candidate_ref, v2_policy(args), corpus, corpus_hash)
    if contains_secret([identity, args.base_url], key):
        raise EvalError("secret_in_request_settings")
    report = {"schema_version": V2_SCHEMA, "report_id": uuid.uuid4().hex,
              "created_at": datetime.now(timezone.utc).isoformat(), "purpose": "diagnostic" if diagnostic else "qualification",
              "qualification_eligible": not diagnostic and source_check["approved"] and args.evidence_kind == "real_model",
              "evidence": {"kind": args.evidence_kind, "basis": "operator_declared_not_attested"},
              "identity": identity, "identity_sha256": digest(identity), "source_preflight": source_check,
              "corpus_snapshot": corpus, "target": {"base_url": None, "build_identity": "operator_declared_not_attested"},
              "selection": {"ordered_ids": list(bundle.case_ids), "selected_ids": [c["id"] for c in selected],
                            "omitted_ids": [c for c in bundle.case_ids if c not in {r["id"] for r in selected}]},
              "index": {"revision": None, "preflight_snapshot": None, "preflight_sha256": None,
                        "postflight_snapshot": None, "postflight_sha256": None},
              "preflight": [], "cases": [], "error": None, "outcome": "not_run", "exit_code": 2,
              "factual_grounding": {"status": "unknown", "automatically_verified": False}}
    records = {r["id"]: r for r in bundle.manifest["cases"]}
    for case in selected:
        request = v2_request(case, args.model, identity["policy"])
        report["cases"].append({"id": case["id"], "case_sha256": records[case["id"]]["case_sha256"],
            "request": request, "request_sha256": digest(request), "execution": "not_run", "request_id": None,
            "header_request_id": None, "latency_ms": None, "result": None, "answer_sha256": None,
            "sources_sha256": None, "result_sha256": None, "structural": {"status": "not_run", "violations": []},
            "bounded": {"status": "not_run"}, "factual_grounding": "unknown", "error": None})

    class CaptureClient:
        def __init__(self):
            self.client = V1Client(args.base_url, key, args.timeout)
            self.base_url = self.client.base_url
            self.index_snapshot = None

        def request(self, path, payload=None, *, authenticated=True):
            value, request_id, header = self.client.request(path, payload, authenticated=authenticated)
            # Query rows validate both the body and the header in validate_answer.
            if payload is None and (not request_id or header != request_id):
                raise EvalError("request_id_mismatch")
            if contains_secret(value, key):
                raise EvalError("secret_in_response")
            if path == "/api/v1/index":
                if not _clean_v2_index(value):
                    raise EvalError("index_not_ready")
                if self.index_snapshot is None and value["indexed_file_count"] > len(corpus_files):
                    raise EvalError("index_count_exceeds_corpus")
                self.index_snapshot = {name: value[name] for name in (
                    "status", "ready", "indexed_file_count", "index_revision", "needs_reindex")}
            return value, request_id, header

    try:
        client = CaptureClient()
        report["target"]["base_url"] = client.base_url
        revision = preflight(client, args.model, args.role, args.language, args.index_revision, report["preflight"])
        snapshot = client.index_snapshot
        report["index"].update(revision=revision, preflight_snapshot=snapshot, preflight_sha256=digest(snapshot))
        identity.update(index_revision=revision, index_snapshot_sha256=digest(snapshot))
        report["identity_sha256"] = digest(identity)
        seen_request_ids = set()
        observed_paths = {}
        for case, row in zip(selected, report["cases"]):
            row["execution"] = "attempted"
            started = time.perf_counter()
            try:
                value, rid, header = client.request("/api/v1/query", row["request"])
                # Keep the local ID for diagnostics, never a foreign header value.
                row.update(request_id=rid, header_request_id=header if header == rid else None)
                violations = validate_answer(value, args.model, revision, rid, header, args.role, args.language,
                                             top_k=identity["policy"]["top_k"])
                if rid in seen_request_ids:
                    violations.append("duplicate_request_id")
                seen_request_ids.add(rid)
                mismatch = None
                if not {"invalid_sources", "source_count_exceeds_top_k"}.intersection(violations):
                    mismatch = v2_source_mismatch(
                        value["sources"], corpus_files, observed_paths, snapshot["indexed_file_count"])
                if mismatch:
                    violations.append(mismatch)
                row["structural"] = {"status": "failed" if violations else "passed", "violations": violations}
                if mismatch or {"model_mismatch", "index_revision_mismatch", "query_policy_mismatch",
                                "request_id_mismatch", "duplicate_request_id",
                                "source_count_exceeds_top_k"}.intersection(violations):
                    raise EvalError("snapshot_mismatch")
                if not violations:
                    result = {name: value[name] for name in ("request_id", "answer", "model", "answer_language", "role",
                              "role_style", "sources", "index_revision", "duration_ms")}
                    result["sources"] = [{name: source[name] for name in ("file", "page", "line_start", "line_end",
                                          "excerpt", "score", "score_kind", "synthetic")} for source in value["sources"]]
                    row.update(result=result, answer_sha256=digest(value["answer"].encode("utf-8")),
                               sources_sha256=digest(result["sources"]), result_sha256=digest(result),
                               bounded=v2_bounded(case, result))
            except EvalError as error:
                row["error"] = error.as_dict()
                if row["structural"]["status"] != "failed":
                    row["structural"] = {"status": "failed", "violations": [error.code]}
                raise
            finally:
                row["latency_ms"] = int((time.perf_counter()-started)*1000)
        client.request("/api/v1/index")
        final = client.index_snapshot
        report["index"].update(postflight_snapshot=final, postflight_sha256=digest(final))
        if digest(final) != report["index"]["preflight_sha256"]:
            raise EvalError("index_snapshot_changed")
        report["exit_code"] = 3 if diagnostic else 0
    except EvalError as error:
        report["error"] = error.as_dict()
    except KeyboardInterrupt:
        report["error"] = EvalError("interrupted").as_dict()
        report["exit_code"] = 130
    report["summary"] = v2_summary(report)
    if report["exit_code"] == 0 and report["summary"]["bounded_passed"] != 30:
        report["exit_code"] = 1
    report["outcome"] = {0: "collected_pending_manual_review", 3: "diagnostic_collected",
                         130: "interrupted"}.get(report["exit_code"], "failed")
    return report


def validate_v2_review(review, raw_report, report, bundle):
    v2_shape(review, {"schema_version", "report_sha256", "identity_sha256", "seed_sha256", "manifest_sha256",
                     "source_packet_sha256", "reviewer", "basis", "cases"})
    if (type(report["cases"]) is not list or len(report["cases"]) != 30 or
        review["schema_version"] != V2_REVIEW_SCHEMA or not v2_text(review["reviewer"], 200) or
        review["basis"] != "operator_attestation_not_automatic_entailment" or
        review["report_sha256"] != digest(raw_report) or review["identity_sha256"] != report["identity_sha256"] or
        review["seed_sha256"] != bundle.seed_sha256 or review["manifest_sha256"] != bundle.manifest_sha256 or
        review["source_packet_sha256"] != bundle.source_packet_sha256 or type(review["cases"]) is not list or
        [r.get("id") if type(r) is dict else None for r in review["cases"]] != list(bundle.case_ids)):
        raise EvalError("v2_review_identity_or_coverage")
    source_hashes = {s["file"]: s["sha256"] for s in bundle.manifest["sources"]}
    passes = True
    for case, row, item in zip(bundle.seed["cases"], report["cases"], review["cases"]):
        v2_shape(item, {"id", "case_sha256", "request_sha256", "answer_sha256", "sources_sha256", "result_sha256",
                        "verdict", "covers_entire_answer", "assessment", "claims"})
        if any(item[name] != row[name] for name in ("id", "case_sha256", "request_sha256", "answer_sha256", "sources_sha256", "result_sha256")):
            raise EvalError("v2_review_case_snapshot_mismatch")
        if (item["verdict"] not in ("pass", "fail", "unknown") or type(item["covers_entire_answer"]) is not bool or
            not v2_text(item["assessment"], 8000) or type(item["claims"]) is not list or not item["claims"]):
            raise EvalError("invalid_v2_review_case")
        claims_pass = True
        for claim in item["claims"]:
            v2_shape(claim, {"claim", "verdict", "evidence", "note"})
            if (not v2_text(claim["claim"], 8000) or not v2_text(claim["note"], 8000) or
                claim["verdict"] not in ("supported", "contradicted", "unknown") or type(claim["evidence"]) is not list or
                (claim["verdict"] != "unknown" and not claim["evidence"])):
                raise EvalError("invalid_v2_claim_review")
            claims_pass = claims_pass and claim["verdict"] == "supported"
            for ref in claim["evidence"]:
                v2_shape(ref, {"file", "source_sha256", "locator", "note"})
                file, locator = ref["file"], ref["locator"]
                if (not isinstance(file, str) or file not in case["expected_sources"] or
                    ref["source_sha256"] != source_hashes.get(file) or not v2_text(ref["note"], 8000)):
                    raise EvalError("invalid_v2_review_source")
                if file.lower().endswith(".pdf"):
                    v2_shape(locator, {"kind", "physical_page", "printed_page"})
                    if (locator["kind"] != "pdf" or type(locator["physical_page"]) is not int or locator["physical_page"] < 1 or
                        (locator["printed_page"] is not None and not v2_text(locator["printed_page"], 80))):
                        raise EvalError("invalid_v2_pdf_locator")
                else:
                    v2_shape(locator, {"kind", "line_range"})
                    lines = locator["line_range"]
                    if (locator["kind"] != "txt" or type(lines) is not list or len(lines) != 2 or
                        any(type(n) is not int or n < 1 for n in lines) or lines[0] > lines[1]):
                        raise EvalError("invalid_v2_txt_locator")
        if item["verdict"] == "pass" and (not item["covers_entire_answer"] or not claims_pass):
            raise EvalError("v2_pass_has_unverified_claims")
        if item["verdict"] == "fail" and not any(c["verdict"] == "contradicted" for c in item["claims"]):
            raise EvalError("v2_negative_review_needs_claim_evidence")
        passes = passes and item["verdict"] == "pass" and item["covers_entire_answer"] and claims_pass
    return passes


def check_quality_v2(report, raw_report, bundle, review, *, model, candidate_ref, policy, corpus, corpus_hash, index_revision):
    """Offline exact-input recomputation; human review is attributed, never inferred."""
    validate_v2_expected(model, candidate_ref, policy, corpus_hash, index_revision)
    corpus_files = validate_v2_corpus(corpus, bundle, model)
    reasons = []
    source_check = contract_module().release_preflight(bundle)
    if not source_check["approved"]:
        reasons.append("benchmark_not_approved")
    v2_shape(report, {"schema_version", "report_id", "created_at", "purpose", "qualification_eligible", "evidence",
        "identity", "identity_sha256", "source_preflight", "corpus_snapshot", "target", "selection", "index",
        "preflight", "cases", "error", "outcome", "exit_code", "factual_grounding", "summary"})
    if report["schema_version"] != V2_SCHEMA:
        raise EvalError("wrong_server_v2_protocol")
    if digest(strict_json(raw_report)) != digest(report):
        reasons.append("report_raw_identity_mismatch")
    if (report["purpose"] != "qualification" or report["qualification_eligible"] is not True or
        report["evidence"] != {"kind": "real_model", "basis": "operator_declared_not_attested"}):
        reasons.append("nonqualifying_evidence")
    selection = report["selection"]
    ids = list(bundle.case_ids)
    v2_shape(selection, {"ordered_ids", "selected_ids", "omitted_ids"})
    if selection != {"ordered_ids": ids, "selected_ids": ids, "omitted_ids": []}:
        reasons.append("full_thirty_coverage_required")
    if type(report["cases"]) is not list or [r.get("id") if type(r) is dict else None for r in report["cases"]] != ids:
        raise EvalError("v2_case_coverage_mismatch")
    v2_shape(report["index"], {"revision", "preflight_snapshot", "preflight_sha256", "postflight_snapshot", "postflight_sha256"})
    index = report["index"]
    for field in ("preflight", "postflight"):
        snapshot = index[field+"_snapshot"]
        v2_shape(snapshot, {"status", "ready", "indexed_file_count", "index_revision", "needs_reindex"})
        if (not _clean_v2_index(snapshot) or snapshot["index_revision"] != index_revision or
            index[field+"_sha256"] != digest(snapshot)):
            reasons.append("index_snapshot_mismatch")
        elif snapshot["indexed_file_count"] > len(corpus_files):
            reasons.append("index_count_exceeds_corpus")
    if index["revision"] != index_revision or index["preflight_sha256"] != index["postflight_sha256"]:
        reasons.append("index_snapshot_mismatch")
    identity = v2_identity(bundle, model, candidate_ref, policy, corpus, corpus_hash, index_revision, digest(index["preflight_snapshot"]))
    if digest(report["identity"]) != digest(identity) or report["identity_sha256"] != digest(identity):
        reasons.append("run_identity_mismatch")
    if digest(report["corpus_snapshot"]) != digest(corpus) or digest(report["source_preflight"]) != digest(source_check):
        reasons.append("source_or_corpus_snapshot_mismatch")
    expected_checks = [{"name": name, "status": "passed", "error": None} for name in ("live", "ready", "index", "model", "role")]
    if digest(report["preflight"]) != digest(expected_checks) or report["error"] is not None:
        reasons.append("successful_execution_required")
    v2_shape(report["target"], {"base_url", "build_identity"})
    target = urlsplit(report["target"]["base_url"])
    if (target.scheme not in ("http", "https") or not target.hostname or target.username or target.password or
        target.query or target.fragment or target.path not in ("", "/") or
        report["target"]["build_identity"] != "operator_declared_not_attested"):
        raise EvalError("invalid_v2_target")
    if (type(report["report_id"]) is not str or not re.fullmatch(r"[0-9a-f]{32}", report["report_id"]) or
        not v2_text(report["created_at"], 80) or type(report["exit_code"]) is not int):
        raise EvalError("invalid_v2_report_metadata")
    try:
        if datetime.fromisoformat(report["created_at"]).utcoffset() is None:
            raise ValueError
    except ValueError:
        raise EvalError("invalid_v2_report_metadata") from None
    records = {r["id"]: r for r in bundle.manifest["cases"]}
    seen_request_ids = set()
    observed_paths = {}
    indexed_count = index["preflight_snapshot"]["indexed_file_count"]
    for case, row in zip(bundle.seed["cases"], report["cases"]):
        v2_shape(row, {"id", "case_sha256", "request", "request_sha256", "execution", "request_id", "header_request_id",
                      "latency_ms", "result", "answer_sha256", "sources_sha256", "result_sha256", "structural", "bounded",
                      "factual_grounding", "error"})
        v2_shape(row["structural"], {"status", "violations"})
        if type(row["bounded"]) is not dict or type(row["structural"]["violations"]) is not list:
            raise EvalError("invalid_v2_schema")
        request = v2_request(case, model, policy)
        if (row["case_sha256"] != records[case["id"]]["case_sha256"] or digest(row["request"]) != digest(request) or
            row["request_sha256"] != digest(request)):
            reasons.append("case_request_identity_mismatch")
        if (row["execution"] != "attempted" or row["error"] is not None or type(row["result"]) is not dict or
            type(row["latency_ms"]) is not int or row["latency_ms"] < 0):
            reasons.append("case_execution_failed")
            continue
        value = row["result"]
        v2_shape(value, {"request_id", "answer", "model", "answer_language", "role", "role_style", "sources", "index_revision", "duration_ms"})
        rid = row["request_id"]
        if not isinstance(rid, str) or not re.fullmatch(r"server-eval-[A-Za-z0-9_.-]{1,80}", rid):
            raise EvalError("invalid_v2_request_id")
        if rid in seen_request_ids:
            reasons.append("duplicate_request_id")
        seen_request_ids.add(rid)
        violations = validate_answer(value, model, index_revision, rid, row["header_request_id"],
                                     policy["role"], policy["answer_language"], top_k=policy["top_k"])
        if violations:
            reasons.append("source_count_exceeds_top_k" if "source_count_exceeds_top_k" in violations
                           else "case_contract_failed")
            continue
        for source in value["sources"]:
            v2_shape(source, {"file", "synthetic", "excerpt", "page", "line_start", "line_end", "score", "score_kind"})
        mismatch = v2_source_mismatch(value["sources"], corpus_files, observed_paths, indexed_count)
        if mismatch:
            reasons.append(mismatch)
        structural = {"status": "passed", "violations": []}
        bounded = v2_bounded(case, value)
        if digest(row["structural"]) != digest(structural) or digest(row["bounded"]) != digest(bounded):
            reasons.append("case_stored_result_forged")
        if not bounded["passed"]:
            reasons.append("bounded_failed_or_unknown")
        # A filename hit and a passage from another document can coexist.
        # Check the two properties on the same source, outside the frozen matcher.
        if bounded["source_ok"] and not any(
            not source["synthetic"] and source["excerpt"].strip()
            and PurePosixPath(source["file"]).name in bounded["source_matches"]
            for source in value["sources"]
        ):
            reasons.append("expected_source_without_content")
        if (row["answer_sha256"] != digest(value["answer"].encode("utf-8")) or row["sources_sha256"] != digest(value["sources"]) or
            row["result_sha256"] != digest(value) or row["factual_grounding"] != "unknown"):
            reasons.append("case_snapshot_hash_mismatch")
    if (digest(report["summary"]) != digest(v2_summary(report)) or report["exit_code"] != 0 or
        report["outcome"] != "collected_pending_manual_review" or
        digest(report["factual_grounding"]) != digest({"status": "unknown", "automatically_verified": False})):
        reasons.append("summary_or_outcome_mismatch")
    try:
        if not validate_v2_review(review, raw_report, report, bundle):
            reasons.append("manual_review_failed_or_unknown")
    except EvalError as error:
        reasons.append(error.code)
    reasons = sorted(set(reasons))
    return {"schema_version": V2_QUALITY_SCHEMA, "status": "failed_or_incomplete" if reasons else "passed_with_manual_attestation",
            "reasons": reasons, "report_sha256": digest(raw_report), "identity_sha256": digest(identity), "total": 30,
            "automatically_verified_factual_accuracy": False, "review_basis": "operator_attestation_not_automatic_entailment",
            "resource_approval": "not_granted", "exit_code": 1 if reasons else 0}


def write_report(path, report, *, replace=True):
    path = validate_output(path)
    temporary = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        # mkdir may have created the anchor/parents; verify them before opening
        # a private temporary file, and again before publishing the report.
        path = validate_output(path)
        fd, temporary = tempfile.mkstemp(prefix=".server-eval-", suffix=".json", dir=path.parent)
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(report, stream, ensure_ascii=False, indent=2, allow_nan=False)
            stream.write("\n")
        path = validate_output(path)
        if replace:
            os.replace(temporary, path)
            temporary = None
        else:
            # The destination may have appeared during collection.
            try:
                _publish_new(temporary, path)
                if _publish_new is os.rename:
                    temporary = None  # Only hard-link publication leaves a name to remove.
            except OSError as exc:
                code = "report_output_conflict" if isinstance(exc, FileExistsError) else "report_write_failed"
                recovery = Path(temporary).name
                temporary = None  # Keep the complete private file beside the requested output.
                raise EvalError(code, recovery_file=recovery) from None
    except (OSError, ValueError, TypeError, RecursionError):
        raise EvalError("report_write_failed") from None
    finally:
        if temporary:
            try:
                # Do not follow a changed anchor to remove an unrelated file.
                # If it changed, preserve the private temp for operator recovery.
                anchor = verified_report_root()
                pending = Path(temporary)
                if pending.is_relative_to(anchor):
                    require_plain_components(pending)
                    pending.unlink(missing_ok=True)
            except (EvalError, OSError, ValueError, RuntimeError):
                pass


def require_plain_components(path, *, directory=False):
    """Reject existing symlinks and all Windows reparse-point components.

    lstat is deliberate: resolving first could redefine an allowed anchor.
    Missing components may be created later; write_report rechecks afterward.
    These checks do not make arbitrary concurrent filesystem mutations atomic.
    """
    for component in reversed((path, *path.parents)):
        try:
            info = component.lstat()
        except FileNotFoundError:
            continue
        if (stat.S_ISLNK(info.st_mode) or
            getattr(info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)):
            raise EvalError("redirected_report_path")
        if component != path or directory:
            if not stat.S_ISDIR(info.st_mode):
                raise EvalError("invalid_report_directory")
        elif not stat.S_ISREG(info.st_mode):
            raise EvalError("invalid_report_path")


def verified_report_root():
    # abspath normalizes lexical components without following junctions/links.
    # Never use REPORT_ROOT.resolve() as the authority for containment.
    anchor = Path(os.path.abspath(REPORT_ROOT))
    require_plain_components(anchor, directory=True)
    if anchor.resolve() != anchor:
        raise EvalError("redirected_report_root")
    return anchor


def validate_output(path):
    try:
        anchor = verified_report_root()
        path = Path(os.path.abspath(path))
        if not path.is_relative_to(anchor) or path.suffix != ".json":
            raise EvalError("report_must_be_in_ignored_temp")
        require_plain_components(path)
        resolved = path.resolve()
        # Resolve only after rejecting redirects; this also catches platform
        # aliases/normalization that would escape the fixed lexical anchor.
        if not resolved.is_relative_to(anchor):
            raise EvalError("report_must_be_in_ignored_temp")
        require_plain_components(resolved)
        return resolved
    except (OSError, ValueError, RuntimeError):
        raise EvalError("invalid_report_path") from None


def check_new_output(path):
    if path and validate_output(path).exists():
        raise EvalError("report_output_exists")


def parse_args(argv=None):
    parser = SafeParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True, parser_class=SafeParser)
    restore = commands.add_parser("check-restored", help="Check a restored index and send one control question.")
    restore.add_argument("--base-url", required=True)
    restore.add_argument("--control-file", type=Path, required=True, help="Private JSON saved before the update.")
    restore.add_argument("--control-sha256", help="Expected lowercase SHA-256 of the file recorded before the update.")
    restore.add_argument("--key-file", type=Path, required=True, help="Current query token file.")
    restore.add_argument("--timeout", type=float, default=360)
    run = commands.add_parser("run", help="Run a structural smoke or bounded match evaluation.")
    run.add_argument("--base-url", default="http://127.0.0.1:7860")
    run.add_argument("--model", required=True, help="Exact installed/allowed model; no implicit model choice.")
    run.add_argument("--seed-file", default=str(ROOT / "eval" / "rag_eval_extended.json"))
    run.add_argument("--case-id", action="append", dest="case_ids", default=[])
    run.add_argument("--evidence-kind", choices=("real_model", "fixture"), required=True)
    run.add_argument("--gate", choices=("structural", "bounded"), default="structural")
    run.add_argument("--require-full", action="store_true")
    run.add_argument("--candidate-ref", default=None, help="Operator-declared exact candidate SHA (not remotely attested).")
    run.add_argument("--role", default="archivist")
    run.add_argument("--language", choices=("en", "ru", "nl", "zh", "he"), default="ru")
    run.add_argument("--top-k", type=int, default=6)
    run.add_argument("--timeout", type=float, default=30)
    run.add_argument("--index-revision", default=None)
    run.add_argument("--key-file", default=None, help="Protected plaintext client token file, not server hashes JSON.")
    run.add_argument("--key-env", default="LOCALRAG_API_KEY")
    run.add_argument("--output", default=None, help="New JSON file below repository temp/ only.")
    run.add_argument("--historical", action="store_true", help="Explicit nonqualifying v1 historical/diagnostic mode.")
    check = commands.add_parser("check-quality", help="Offline full-seed check with report-bound manual review.")
    check.add_argument("--report", required=True)
    check.add_argument("--review-file", required=True)
    check.add_argument("--seed-file", default=str(ROOT / "eval" / "rag_eval_extended.json"))
    check.add_argument("--model", required=True)
    check.add_argument("--historical", action="store_true", help="Inspect legacy v1 only; never v2 qualification.")
    run2 = commands.add_parser("run-v2", help="Explicit benchmark-v2 collection against runtime API v1.")
    check2 = commands.add_parser("check-quality-v2", help="Offline Server-v2 report/review recomputation.")
    for command in (run2, check2):
        command.add_argument("--seed-file", default=str(ROOT / "eval/benchmarks/rag_eval_extended.v2.json"))
        command.add_argument("--benchmark-manifest", required=True)
        command.add_argument("--source-packet-dir", required=True)
        command.add_argument("--corpus-inventory", required=True)
        command.add_argument("--model", required=True)
        command.add_argument("--candidate-ref", required=True)
        command.add_argument("--index-revision", required=command is check2)
        command.add_argument("--role", default="archivist")
        command.add_argument("--language", choices=("en", "ru", "nl", "zh", "he"), default="ru")
        command.add_argument("--top-k", type=int, default=6)
    run2.add_argument("--base-url", default="http://127.0.0.1:7860")
    run2.add_argument("--evidence-kind", choices=("real_model", "fixture"), required=True)
    run2.add_argument("--diagnostic", action="store_true", help="Nonqualifying collection; success exits 3, never factual pass.")
    run2.add_argument("--case-id", action="append", dest="case_ids", default=[])
    run2.add_argument("--require-full", action="store_true")
    run2.add_argument("--timeout", type=float, default=30)
    run2.add_argument("--key-file", default=None)
    run2.add_argument("--key-env", default="LOCALRAG_API_KEY")
    run2.add_argument("--output", default=None, help="New JSON file below repository temp/ only.")
    check2.add_argument("--report", required=True)
    check2.add_argument("--review-file", required=True)
    args = parser.parse_args(argv)
    if args.command == "check-restored":
        if not 0 < args.timeout <= 3600:
            parser.error("timeout")
        if args.control_sha256 is not None and not v2_hash(args.control_sha256):
            parser.error("control SHA-256")
        return args
    if not MODEL_RE.fullmatch(args.model):
        parser.error("model")
    if args.command in ("run", "run-v2"):
        if (not 1 <= args.top_k <= 50 or not math.isfinite(args.timeout) or not 0 < args.timeout <= 3600 or
             not ROLE_RE.fullmatch(args.role) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", args.key_env) or
            (args.candidate_ref is not None and not re.fullmatch(r"[0-9a-f]{40}", args.candidate_ref))):
            parser.error("settings")
    if args.command in ("run-v2", "check-quality-v2"):
        if (not re.fullmatch(r"[0-9a-f]{40}", args.candidate_ref) or not ROLE_RE.fullmatch(args.role) or
            not 1 <= args.top_k <= 50 or (args.index_revision is not None and not REVISION_RE.fullmatch(args.index_revision))):
            parser.error("v2 settings")
    return args


def main(argv=None):
    try:
        args = parse_args(argv)
        if args.command == "check-restored":
            result = check_restored(args)
            print(json.dumps(result))
            return 0 if result["ok"] else 1
        if args.command in ("run-v2", "check-quality-v2"):
            bundle = load_v2_bundle(args)
            corpus, corpus_hash = load_v2_corpus(args.corpus_inventory, bundle, args.model)
            if args.command == "check-quality-v2":
                report, raw = read_json(args.report)
                review, raw_review = read_json(args.review_file)
                outcome = check_quality_v2(report, raw, bundle, review, model=args.model, candidate_ref=args.candidate_ref,
                    policy=v2_policy(args), corpus=corpus, corpus_hash=corpus_hash, index_revision=args.index_revision)
                if outcome["exit_code"] == 0:
                    outcome.update(candidate=args.candidate_ref, model_sha256=corpus["model_digest"],
                                   review_sha256=digest(raw_review), benchmark={
                                       "seed_sha256": bundle.seed_sha256,
                                       "manifest_sha256": bundle.manifest_sha256,
                                       "source_packet_sha256": bundle.source_packet_sha256,
                                   })
                print(json.dumps(outcome, ensure_ascii=True, allow_nan=False))
                return outcome["exit_code"]
            selected = select_cases(bundle.seed["cases"], args.case_ids)
            if not args.diagnostic and (not benchmark.release_preflight(bundle)["approved"] or
                args.evidence_kind != "real_model" or len(selected) != 30 or not args.index_revision):
                raise EvalError("benchmark_not_approved_for_qualification")
            check_new_output(args.output)
            key = load_key(args)
            if contains_secret([bundle.seed, bundle.manifest, corpus], key):
                raise EvalError("secret_in_seed_or_corpus")
            report = run_evaluation_v2(args, bundle, corpus, corpus_hash, key)
            if contains_secret(report, key):
                raise EvalError("secret_in_report")
            output = args.output or str(REPORT_ROOT / ("server-eval-" + report["report_id"] + ".json"))
            write_report(output, report, replace=False)
            print(json.dumps({"schema_version": V2_SCHEMA, "outcome": report["outcome"], "report_id": report["report_id"],
                              "qualification_eligible": report["qualification_eligible"], "summary": report["summary"],
                              "exit_code": report["exit_code"]}, ensure_ascii=True, allow_nan=False))
            return report["exit_code"]
        if not args.historical:
            raise EvalError("explicit_historical_mode_required")
        seed, seed_hash = load_seed(args.seed_file)
        if args.command == "check-quality":
            report, raw = read_json(args.report)
            review, _ = read_json(args.review_file)
            if not isinstance(report, dict):
                raise EvalError("invalid_report")
            outcome = check_quality(report, raw, seed, seed_hash, review, args.model)
            outcome.update(historical=True, qualification_eligible=False, status="historical_" + outcome["status"])
            # Do not echo review text, answers, target URL, paths or keys.
            print(json.dumps(outcome, ensure_ascii=True))
            return outcome["exit_code"]
        check_new_output(args.output)
        key = load_key(args)
        if contains_secret(seed, key):
            raise EvalError("secret_in_seed")
        report = run_evaluation(args, seed, seed_hash, key)
        report.update(historical=True, qualification_eligible=False)
        # Never echo a credential accidentally supplied as another option.
        if contains_secret(report, key):
            raise EvalError("secret_in_report")
        output = args.output or str(REPORT_ROOT / ("server-eval-" + report["report_id"] + ".json"))
        write_report(output, report, replace=False)
        print(json.dumps({"outcome": "historical_" + report["outcome"], "historical": True, "qualification_eligible": False,
                          "report_id": report["report_id"], "evidence_kind": args.evidence_kind,
                          "gate": args.gate, "summary": report["summary"], "exit_code": report["exit_code"]}, ensure_ascii=True))
        return report["exit_code"]
    except EvalError as error:
        print(json.dumps({"outcome": "failed", "error": error.as_dict(), "exit_code": 2}), file=sys.stderr)
        return 2
    except (TypeError, KeyError, AttributeError, ValueError, RecursionError, OSError):
        print('{"outcome":"failed","error":{"code":"invalid_input_or_report"},"exit_code":2}', file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
