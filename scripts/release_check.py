#!/usr/bin/env python3
"""Release smoke checks for a running LocalRAG instance."""

from __future__ import annotations

import argparse
import json
import sys
import uuid
from dataclasses import asdict, dataclass
from pathlib import Path

import requests

if __package__:
    from .web_response import (WebResponseError, decode_web_json, normalize_host_path, parse_web_health,
                               parse_web_response, require_installed_model, valid_web_model_name, web_app_identity)
else:
    from web_response import (WebResponseError, decode_web_json, normalize_host_path, parse_web_health,
                              parse_web_response, require_installed_model, valid_web_model_name, web_app_identity)


DEFAULT_BASE_URL = "http://localhost:7860"
DEFAULT_MODEL = "gemma4:12b-it-qat"
DEFAULT_QUESTION = "Куда поехал Айболит?"
DEFAULT_ANSWER_PREFIX = "Айболит поехал в Африку."
ROOT_DIR = Path(__file__).resolve().parent.parent


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Run release smoke checks against LocalRAG")
    parser.add_argument("--base-url", default=DEFAULT_BASE_URL, help="App base URL")
    parser.add_argument("--expected-model", default=DEFAULT_MODEL, help="Expected default model")
    parser.add_argument(
        "--expected-docs-path",
        default=None,
        help="Expected documents path in /api/health and /api/meta",
    )
    parser.add_argument("--question", default=DEFAULT_QUESTION, help="Smoke-test question")
    parser.add_argument(
        "--answer-substring",
        help="Require this substring in the answer instead of the default opening sentence",
    )
    parser.add_argument("--topk", type=int, help="Top-k for ask (standalone default 8, required with a gate)")
    parser.add_argument("--web-gate-result", help="JSON stdout from the preceding Web v2 quality check")
    parser.add_argument("--runtime-binding", help="Independent Web v2 binding used for that check")
    parser.add_argument("--candidate", help="Independently expected full Git commit SHA")
    return parser.parse_args()


@dataclass
class CheckResult:
    name: str
    ok: bool
    detail: str
    correlation_id: str = ""


@dataclass(frozen=True)
class WebGate:
    binding: dict[str, str]
    binding_sha256: str
    result_sha256: str
    topk: int


def _web_checker():
    # Keep the standalone probe independent of the offline benchmark modules.
    if __package__:
        from . import assert_eval_gate
    else:
        import assert_eval_gate
    return assert_eval_gate


def load_web_gate(args: argparse.Namespace) -> WebGate | None:
    if args.web_gate_result is None and args.runtime_binding is None and args.candidate is None:
        return None
    if not (args.web_gate_result and args.runtime_binding and args.candidate):
        raise ValueError("Incomplete Web gate parameters")
    if args.question != DEFAULT_QUESTION or args.answer_substring is not None:
        raise ValueError("Release requires the standard Web question and prefix")

    gate = _web_checker()
    gate.require_topk(args.topk)
    expected = gate.binding_identity(gate.read_json(args.runtime_binding))
    raw = Path(args.web_gate_result).read_bytes()
    result = gate.decode_json(raw)
    gate.obj(result, {"quality", "model", "candidate", "model_sha256", "benchmark", "binding_sha256",
                      "report_sha256", "review_sha256", "topk", "topk_explicit", "summary"}, "Web gate")
    gate.require_topk(result["topk"])
    binding_hash = gate.sha(gate.canonical(expected))
    if (result["quality"] != "passed" or result["topk_explicit"] is not True or result["topk"] != args.topk
            or result["candidate"] != args.candidate or expected["candidate"] != args.candidate
            or not valid_web_model_name(args.expected_model)
            or result["model"] != args.expected_model or expected["model"] != args.expected_model
            or result["model_sha256"] != expected["model_sha256"] or result["binding_sha256"] != binding_hash):
        raise ValueError("Web gate and target disagree")
    gate.obj(result["benchmark"], {"seed_sha256", "manifest_sha256", "source_packet_sha256"}, "benchmark")
    for key, value in result["benchmark"].items():
        gate.digest(value, key)
    for key in ("report_sha256", "review_sha256"):
        gate.digest(result[key], key)
    # Check the result shape here. Only the preceding checker sees the private answers and review.
    summary = result["summary"]
    counts = {"total", "strict_passed", "loose_passed"}
    rates = {"strict_pass_rate", "loose_pass_rate", "avg_answer_hit_ratio"}
    gate.obj(summary, counts | rates | {"avg_latency_ms"}, "summary")
    for key, value in summary.items():
        gate.number(value, key, integer=key in counts)
        if (key in counts and value != 30) or (key in rates and value != 1.0):
            raise ValueError("Incomplete Web result")
    return WebGate(expected, binding_hash, gate.sha(raw), args.topk)


def check_response(
    name: str, response: requests.Response, args: argparse.Namespace, health_identity: dict[str, str],
    gate: WebGate | None,
) -> str | None:
    if name == "ask":
        if gate and (response.headers.get("X-LocalRAG-Web-Eval-Binding-SHA256") != gate.binding_sha256
                     or response.headers.get("X-LocalRAG-Index-Revision") != gate.binding["index_revision"]
                     or response.headers.get("X-LocalRAG-Evidence-Truncated") != "false"):
            return "Web answer binding or completeness mismatch"
        fragment = response.content.decode("utf-8")
        if gate:
            # Matching headers alone cannot establish that the reply fits the recorded limit.
            answer, contexts, _ = _web_checker().extract_evidence(fragment, topk=gate.topk)
            if not contexts:
                return "Missing Web sources"
        else:
            answer, _ = parse_web_response(fragment)
        if args.answer_substring is None:
            if not answer.startswith(DEFAULT_ANSWER_PREFIX):
                return "Unexpected answer prefix"
        elif args.answer_substring not in answer:
            return "Expected text missing from answer"
        return None

    if name == "models":
        try:
            require_installed_model(response.content, args.expected_model, require_default=True)
        except WebResponseError as exc:
            return str(exc)
        return None

    if name == "health":
        payload, ready = parse_web_health(response.content)
        if not ready:
            return "Index not ready for the smoke question"
        app = payload.get("app")
    else:
        app = decode_web_json(response.content)
    if not isinstance(app, dict):
        return "Expected Web application metadata"
    if gate:
        checker = _web_checker()
        try:
            checker.verify_app_metadata(app, gate.binding, health=name == "health")
        except checker.WebEvidenceError:
            return "Web runtime binding missing or mismatched"
    if app.get("default_model") != args.expected_model:
        return "Default model mismatch"
    identity = web_app_identity(app)
    if identity.get("docs_path") != normalize_host_path(args.expected_docs_path):
        return "Document path mismatch"

    if name == "health":
        health_identity.update(identity)
    elif identity != health_identity:
        return "Web application changed between health and metadata"
    return None


def run_check(
    session: requests.Session, args: argparse.Namespace, name: str, request_id: str, health_identity: dict[str, str],
    gate: WebGate | None,
) -> str | None:
    route = {"models": "models/data", "meta_after": "meta"}.get(name, name)
    url = f"{args.base_url.rstrip('/')}/api/{route}"
    headers = {"X-Request-ID": request_id}
    try:
        if name == "ask":
            form = {
                "question": args.question, "model": args.expected_model, "require_selected_model": "1",
                "topk": str(args.topk),
                "lang": "ru", "answer_language": "ru", "role": "analyst",
            }
            if gate:
                # Align with the documented Web v2 release collection.
                form.update(role="archivist", role_style="balanced")
            response = session.post(url, data=form, headers=headers, timeout=240, allow_redirects=False)
        else:
            headers["Cache-Control"] = "no-cache, no-store"
            response = session.get(url, headers=headers, timeout=30, allow_redirects=False)
        if response.status_code != 200:
            return f"Expected HTTP 200, got {response.status_code}"
        if response.headers.get("X-Request-ID") != request_id:
            return "Request ID missing or mismatched"
        return check_response(name, response, args, health_identity, gate)
    except requests.Timeout:
        return "Request timed out"
    except requests.RequestException:
        return "HTTP request failed"
    except (ValueError, RecursionError):
        return "Invalid Web response"


def main() -> int:
    args = parse_args()
    rows: list[CheckResult] = []
    try:
        gate = load_web_gate(args)
    except (OSError, ValueError, RecursionError):
        print_report([CheckResult("settings", False, "Invalid Web gate inputs")])
        return 1
    if args.topk is None:
        args.topk = 8
    if args.expected_docs_path is None:
        args.expected_docs_path = detect_expected_docs_path()
    if args.topk < 1:
        rows.append(CheckResult("settings", False, "Expected a positive top-k value"))
    elif (not args.expected_docs_path.strip() or not args.expected_model.strip() or not args.question.strip()
          or (args.answer_substring is not None and not args.answer_substring.strip())):
        rows.append(CheckResult("settings", False, "Required smoke parameter is blank"))
    else:
        health_identity: dict[str, str] = {}
        with requests.Session() as session:
            steps = ["health", "meta", "models", "ask"]
            if gate:
                steps.append("meta_after")
            for name in steps:
                request_id = f"release-check-{name}-{uuid.uuid4()}"
                failure = run_check(session, args, name, request_id, health_identity, gate)
                rows.append(CheckResult(name, failure is None, failure or "OK", correlation_id=request_id))
                if failure:
                    break
    print_report(rows, gate)
    return 0 if all(row.ok for row in rows) else 1


def print_report(rows: list[CheckResult], gate: WebGate | None = None) -> None:
    # CI stores stdout. Keep the report shape but omit raw target and response data.
    report = {
        "base_url": None,
        "ok": all(row.ok for row in rows),
        "correlation_ids": [row.correlation_id for row in rows if row.correlation_id],
        "checks": [{**asdict(row), "payload": None} for row in rows],
    }
    if gate:
        report["web_gate"] = {
            "candidate": gate.binding["candidate"], "binding_sha256": gate.binding_sha256,
            "result_sha256": gate.result_sha256, "topk": gate.topk,
        }
    payload = json.dumps(report, ensure_ascii=False, indent=2) + "\n"
    if hasattr(sys.stdout, "buffer"):
        sys.stdout.buffer.write(payload.encode("utf-8", errors="replace"))
    else:
        sys.stdout.write(payload)


def detect_expected_docs_path() -> str:
    for candidate in (ROOT_DIR / ".env", ROOT_DIR / ".env.example"):
        if not candidate.exists():
            continue
        values: dict[str, str] = {}
        for line in candidate.read_text(encoding="utf-8").splitlines():
            raw = line.strip()
            if not raw or raw.startswith("#") or "=" not in raw:
                continue
            key, value = raw.split("=", 1)
            values[key.strip()] = value.strip()
        for preferred_key in ("HOST_DOCS_PATH", "DOCS_PATH"):
            preferred_value = values.get(preferred_key, "").strip()
            if preferred_value:
                return preferred_value
    return "./files"


if __name__ == "__main__":
    raise SystemExit(main())
