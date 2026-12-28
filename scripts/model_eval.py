from __future__ import annotations

import argparse
import html
import importlib.util
import json
import os
import re
import sys
import tempfile
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

import requests

if TYPE_CHECKING:
    from fastapi.testclient import TestClient


ANSWER_RE = re.compile(
    r'<textarea id="answer"[^>]*>(?P<value>.*?)</textarea>',
    re.IGNORECASE | re.DOTALL,
)
PRE_RE = re.compile(r"<pre>(?P<value>.*?)</pre>", re.IGNORECASE | re.DOTALL)
TAG_RE = re.compile(r"<[^>]+>")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Run LocalRAG model eval against seed questions.")
    parser.add_argument(
        "--mode",
        choices=("http", "inprocess"),
        default="http",
        help="Evaluate against a running server or import the app in-process.",
    )
    parser.add_argument(
        "--base-url",
        default="http://127.0.0.1:7860",
        help="Running LocalRAG base URL.",
    )
    parser.add_argument(
        "--seed-file",
        default="eval/benchmarks/rag_eval_extended.v2.json",
        help="Path to eval seed JSON file.",
    )
    parser.add_argument(
        "--models",
        nargs="+",
        required=True,
        help="One or more Ollama model tags to evaluate.",
    )
    parser.add_argument(
        "--topk",
        type=int,
        default=6,
        help="Top-k used for retrieval (Web v2 accepts 1-50, default 6).",
    )
    parser.add_argument(
        "--role",
        default="archivist",
        help="Response role to use during eval.",
    )
    parser.add_argument(
        "--answer-language",
        default="ru",
        help="Preferred answer language.",
    )
    parser.add_argument(
        "--timeout",
        type=int,
        default=420,
        help="Per-question request timeout in seconds.",
    )
    parser.add_argument(
        "--output",
        default="",
        help="New report file. Defaults to temp/model_eval_<timestamp>_<id>.json",
    )
    parser.add_argument(
        "--startup-wait-timeout",
        type=int,
        default=900,
        help="Maximum time to wait for index readiness before evaluation.",
    )
    parser.add_argument(
        "--startup-poll-interval",
        type=float,
        default=2.0,
        help="Polling interval in seconds while waiting for index readiness.",
    )
    parser.add_argument(
        "--min-documents",
        type=int,
        default=1,
        help="Minimum indexed documents required before eval starts (at least one).",
    )
    parser.add_argument(
        "--docs-path",
        default="",
        help="Optional docs path override for in-process mode.",
    )
    parser.add_argument(
        "--host-docs-path",
        default="",
        help="Optional host docs path display override for in-process mode.",
    )
    parser.add_argument(
        "--ollama-base-url",
        default="",
        help="Optional Ollama base URL override. In in-process mode defaults to http://127.0.0.1:11434.",
    )
    parser.add_argument("--benchmark-manifest", default="eval/benchmarks/rag_eval_extended.v2.manifest.json")
    parser.add_argument("--source-packet-dir")
    parser.add_argument("--runtime-binding", help="External expected Web runtime binding JSON; never inferred from a model tag.")
    parser.add_argument("--candidate", help="Independently expected exact candidate SHA for qualification.")
    parser.add_argument("--diagnostic", action="store_true", help="Explicit nonqualifying v2 collection despite source/runtime approval gaps.")
    parser.add_argument("--legacy-diagnostic", action="store_true", help="Explicit nonqualifying legacy collection; never a quality pass.")
    return parser.parse_args()


def load_seed(path: str) -> list[dict[str, Any]]:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def extract_answer(fragment: str) -> str:
    match = ANSWER_RE.search(fragment or "")
    if not match:
        return ""
    return html.unescape(match.group("value")).strip()


def extract_context_blocks(fragment: str) -> list[str]:
    blocks = []
    for match in PRE_RE.finditer(fragment or ""):
        value = TAG_RE.sub("", match.group("value"))
        text = html.unescape(value).strip()
        if text:
            blocks.append(text)
    return blocks


def normalize_text(value: str) -> str:
    normalized = str(value or "").casefold()
    normalized = re.sub(r"\b([a-zа-яё])\.\s*", r"\1.", normalized)
    return " ".join(normalized.split())


def evaluate_case(
    session: requests.Session,
    base_url: str,
    model: str,
    question_case: dict[str, Any],
    *,
    topk: int,
    role: str,
    answer_language: str,
    timeout: int,
) -> dict[str, Any]:
    payload = {
        "question": question_case["question"],
        "model": model,
        "require_selected_model": "1",
        "topk": str(topk),
        "lang": answer_language,
        "answer_language": answer_language,
        "role": role,
        "response_role": role,
        "role_style": "balanced",
        "debug_mode": "1",
    }
    started = time.perf_counter()
    response = session.post(f"{base_url.rstrip('/')}/api/ask", data=payload, timeout=timeout)
    latency_ms = int((time.perf_counter() - started) * 1000)
    response.raise_for_status()

    answer = extract_answer(response.text)
    context_blocks = extract_context_blocks(response.text)
    context_text = "\n---\n".join(context_blocks)

    answer_normalized = normalize_text(answer)
    context_normalized = normalize_text(context_text)
    expected_contains = [str(item) for item in question_case.get("expected_contains", [])]
    expected_contains_hits = [
        item for item in expected_contains if normalize_text(item) in answer_normalized
    ]
    raw_expected_sources = question_case.get("expected_sources")
    if isinstance(raw_expected_sources, list) and raw_expected_sources:
        expected_sources = [str(item) for item in raw_expected_sources if str(item).strip()]
    else:
        expected_sources = [str(question_case.get("expected_source") or "")]
    expected_sources = [item for item in expected_sources if item]
    source_hit = any(normalize_text(item) in context_normalized for item in expected_sources)
    hit_ratio = (
        len(expected_contains_hits) / len(expected_contains)
        if expected_contains
        else 1.0
    )
    pass_loose = bool(expected_contains_hits) and source_hit
    pass_strict = len(expected_contains_hits) == len(expected_contains) and source_hit
    return {
        "id": question_case.get("id"),
        "question": question_case.get("question"),
        "expected_contains": expected_contains,
        "expected_source": expected_sources[0] if expected_sources else "",
        "expected_sources": expected_sources,
        "answer": answer,
        "context_excerpt": context_blocks[:3],
        "latency_ms": latency_ms,
        "answer_hits": expected_contains_hits,
        "answer_hit_ratio": round(hit_ratio, 3),
        "source_hit": source_hit,
        "pass_loose": pass_loose,
        "pass_strict": pass_strict,
        "notes": question_case.get("notes", ""),
    }


def summarize_model(results: list[dict[str, Any]]) -> dict[str, Any]:
    if not results:
        return {
            "loose_pass_rate": 0.0,
            "strict_pass_rate": 0.0,
            "avg_latency_ms": 0,
            "avg_answer_hit_ratio": 0.0,
        }
    count = len(results)
    loose = sum(1 for row in results if row["pass_loose"])
    strict = sum(1 for row in results if row["pass_strict"])
    avg_latency = int(sum(int(row["latency_ms"]) for row in results) / count)
    avg_hit_ratio = round(sum(float(row["answer_hit_ratio"]) for row in results) / count, 3)
    return {
        "loose_pass_rate": round(loose / count, 3),
        "strict_pass_rate": round(strict / count, 3),
        "avg_latency_ms": avg_latency,
        "avg_answer_hit_ratio": avg_hit_ratio,
        "loose_passed": loose,
        "strict_passed": strict,
        "total": count,
    }


def default_output_path() -> Path:
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    return Path("temp") / f"model_eval_{stamp}_{uuid.uuid4().hex}.json"


# Windows rename is exclusive. On POSIX, link creates a name without replacing.
_publish_new = os.rename if os.name == "nt" else os.link


class ReportOutputError(Exception):
    """Local error code and, after a late conflict, a generated basename only."""


def new_output_path(value: str) -> Path:
    path = Path(value) if value else default_output_path()
    try:
        path.lstat()  # A dangling symlink also occupies the destination.
    except FileNotFoundError:
        return path
    except (OSError, ValueError):
        raise ReportOutputError("invalid_report_path") from None
    raise ReportOutputError("report_output_exists")


def save_report(path: Path, report: dict) -> None:
    pending = None
    try:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", prefix=".web-eval-",
                                         suffix=".json", dir=path.parent, delete=False) as stream:
            pending = Path(stream.name)
            json.dump(report, stream, ensure_ascii=False, indent=2, allow_nan=False)
        # Publish only complete JSON. A preflight existence check alone cannot
        # protect a report created by another collector during the HTTP calls.
        try:
            _publish_new(pending, path)
            if _publish_new is os.rename:
                pending = None  # Only hard-link publication leaves a name to remove.
        except OSError as exc:
            code = "report_output_conflict" if isinstance(exc, FileExistsError) else "report_write_failed"
            recovery = pending.name
            pending = None
            raise ReportOutputError(f"{code} recovery_file={recovery}") from None
    except (OSError, ValueError, TypeError, RecursionError):
        raise ReportOutputError("report_write_failed") from None
    finally:
        if pending is not None:
            try:
                pending.unlink(missing_ok=True)
            except OSError:
                raise ReportOutputError("report_cleanup_failed") from None


class ResponseAdapter:
    def __init__(self, response):
        self._response = response
        self.text = response.text

    def raise_for_status(self) -> None:
        status = getattr(self._response, "status_code", 200)
        if status >= 400:
            raise requests.HTTPError(f"HTTP {status}: {self.text[:500]}")

    def json(self) -> Any:
        return self._response.json()


class TestClientSession:
    def __init__(self, client: TestClient):
        self._client = client

    def _path(self, url: str) -> str:
        parsed = urlsplit(url)
        return parsed.path or "/"

    def get(self, url: str, timeout: int | None = None) -> ResponseAdapter:
        _ = timeout
        return ResponseAdapter(self._client.get(self._path(url)))

    def post(self, url: str, data: dict[str, Any] | None = None, timeout: int | None = None) -> ResponseAdapter:
        _ = timeout
        return ResponseAdapter(self._client.post(self._path(url), data=data or {}))


def load_inprocess_session(args: argparse.Namespace) -> tuple[TestClientSession, dict[str, Any]]:
    from fastapi.testclient import TestClient

    root_dir = Path(__file__).resolve().parent.parent
    app_dir = root_dir / "app"
    main_path = root_dir / "main.py"

    if str(app_dir) not in sys.path:
        sys.path.insert(0, str(app_dir))
    if str(root_dir) not in sys.path:
        sys.path.insert(0, str(root_dir))

    os.environ["LOCALRAG_SKIP_STARTUP"] = "1"
    if args.docs_path:
        os.environ["DOCS_PATH"] = args.docs_path
    if args.host_docs_path:
        os.environ["HOST_DOCS_PATH"] = args.host_docs_path
    os.environ["OLLAMA_BASE_URL"] = (
        args.ollama_base_url.strip() or "http://127.0.0.1:11434"
    )

    spec = importlib.util.spec_from_file_location("localrag_eval_main", main_path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Failed to load main module from {main_path}")
    main_mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(main_mod)

    if not main_mod.load_persisted_index():
        main_mod.rebuild_index()
    status_code, status_params = main_mod.get_index_status_meta()
    indexed_documents = int(main_mod.get_indexed_file_count())
    health_payload = {
        "ok": status_code in {"ready_ask", "ready_loaded"},
        "mode": "inprocess",
        "index": {
            "ready": status_code in {"ready_ask", "ready_loaded"},
            "status": status_code,
            "documents": indexed_documents,
            "params": status_params,
        },
        "docs_path": main_mod.get_docs_path_display(),
    }
    if indexed_documents < max(1, int(args.min_documents or 1)):
        details = json.dumps(health_payload, ensure_ascii=False)
        raise RuntimeError(f"In-process LocalRAG index is not ready for eval. {details}")

    client = TestClient(main_mod.app)
    return TestClientSession(client), health_payload


class WebCollectionError(RuntimeError):
    """Local collection failure safe to include in a Web report."""


def web_request_headers(run_id: str | None, step: str) -> dict[str, str]:
    """Make each qualification request traceable from the report without logging questions."""
    if run_id is None:
        return {}  # Diagnostics still work with older Web servers.
    return {"X-Request-ID": f"web-eval-{run_id}-{step}", "Cache-Control": "no-cache, no-store"}


def require_web_response(response: requests.Response, phase: str, sent: dict[str, str]) -> None:
    if response.status_code != 200:
        raise WebCollectionError(f"{phase} returned HTTP {response.status_code}, expected 200")
    # Requests combines duplicate response headers with commas, which cannot match our ID.
    if "X-Request-ID" in sent and response.headers.get("X-Request-ID") != sent["X-Request-ID"]:
        raise WebCollectionError(f"{phase} request ID missing or mismatched")


def wait_until_ready(
    session: requests.Session,
    base_url: str,
    *,
    timeout: int,
    poll_interval: float,
    min_documents: int,
    run_id: str | None = None,
) -> dict[str, Any]:
    if __package__:
        from . import web_response
    elif __name__ == "__main__":
        import web_response
    else:
        # A standalone diagnostic may load this script by path outside the checkout.
        spec = importlib.util.spec_from_file_location("web_response", Path(__file__).with_name("web_response.py"))
        web_response = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(web_response)

    min_documents = max(1, min_documents)
    deadline = time.monotonic() + timeout
    attempt = 0
    while (remaining := deadline - time.monotonic()) > 0:
        attempt += 1
        headers = web_request_headers(run_id, f"health-{attempt}")
        try:
            response = session.get(f"{base_url.rstrip('/')}/api/health", timeout=min(15, remaining),
                                   headers=headers, allow_redirects=False)
            response.raise_for_status()
        except requests.RequestException:
            pass  # The Web process may still be starting.
        else:
            require_web_response(response, "Web health", headers)
            try:
                payload, ready = web_response.parse_web_health(response.content, min_documents)
            except web_response.WebResponseError as exc:
                raise WebCollectionError(str(exc)) from exc
            # Requests limits individual I/O waits, not the whole exchange.
            if ready and time.monotonic() < deadline:
                return payload
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        time.sleep(min(poll_interval, remaining))

    raise WebCollectionError(
        "LocalRAG did not reach a ready index state before eval "
        f"(timeout={timeout}s, min_documents={min_documents})"
    )


def legacy_main(args: argparse.Namespace) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    seed = load_seed(args.seed_file)
    if not isinstance(seed, list):
        raise ValueError("legacy-diagnostic requires an explicit legacy array --seed-file")
    output_path = new_output_path(args.output)
    if args.mode == "inprocess":
        session, health_payload = load_inprocess_session(args)
    else:
        session = requests.Session()
        health_payload = wait_until_ready(
            session,
            args.base_url,
            timeout=args.startup_wait_timeout,
            poll_interval=args.startup_poll_interval,
            min_documents=args.min_documents,
        )
    report: dict[str, Any] = {
        "qualification": False,
        "collection": "legacy-diagnostic",
        "mode": args.mode,
        "base_url": args.base_url,
        "seed_file": args.seed_file,
        "health": health_payload,
        "models": {},
    }
    for model in args.models:
        rows = []
        print(f"\n=== {model} ===")
        for index, question_case in enumerate(seed, start=1):
            row = evaluate_case(
                session,
                args.base_url,
                model,
                question_case,
                topk=args.topk,
                role=args.role,
                answer_language=args.answer_language,
                timeout=args.timeout,
            )
            rows.append(row)
            status = "PASS" if row["pass_loose"] else "FAIL"
            print(
                f"[{status}] {index:02d}/{len(seed)} {row['id']} "
                f"lat={row['latency_ms']}ms hits={row['answer_hits']} source={row['source_hit']}"
            )
        report["models"][model] = {
            "summary": summarize_model(rows),
            "cases": rows,
        }

    save_report(output_path, report)

    print("\n=== summary ===")
    for model, payload in report["models"].items():
        summary = payload["summary"]
        print(
            f"{model}: loose={summary['loose_passed']}/{summary['total']} "
            f"strict={summary['strict_passed']}/{summary['total']} "
            f"avg_hit_ratio={summary['avg_answer_hit_ratio']} "
            f"avg_latency={summary['avg_latency_ms']}ms"
        )
    print(f"\nSaved report: {output_path}")
    return 0


def run_web_v2(args: argparse.Namespace) -> int:
    # The checker/shared matcher are stdlib-only; TestClient remains inprocess-only.
    if __package__:
        from . import assert_eval_gate as evidence
        from .benchmark_contract import load_benchmark, match_case, release_preflight
        from .web_response import WebResponseError, require_installed_model
    else:
        import assert_eval_gate as evidence
        from benchmark_contract import load_benchmark, match_case, release_preflight
        from web_response import WebResponseError, require_installed_model

    evidence.require(args.mode == "http", "Web-v2 supports HTTP only; inprocess is explicit legacy diagnostic")
    evidence.require(len(args.models) == 1, "Web-v2 requires one exact model per report")
    evidence.require_topk(args.topk)
    bundle = load_benchmark(args.seed_file, args.benchmark_manifest, source_packet_dir=args.source_packet_dir)
    preflight = release_preflight(bundle)
    if not args.diagnostic:
        evidence.require(preflight["approved"] is True, "benchmark/source approval blocked before requests: " + json.dumps(preflight["errors"]))
        evidence.require(args.runtime_binding, "expected runtime binding unavailable")
    binding = evidence.binding_identity(evidence.read_json(args.runtime_binding)) if args.runtime_binding else None
    evidence.require(binding is None or binding["model"] == args.models[0], "requested model differs from runtime binding")
    if not args.diagnostic:
        evidence.require(args.candidate == binding["candidate"], "independently expected candidate mismatch/missing")

    output = new_output_path(args.output)
    session = requests.Session()
    report = {
        "schema_version": evidence.REPORT_SCHEMA, "protocol": "web-html",
        "collection": "diagnostic" if args.diagnostic else "qualification",
        "run_id": uuid.uuid4().hex, "benchmark": evidence.benchmark_identity(bundle), "binding": binding,
        "runtime_pre": None, "runtime_post": None,
        "ordered_case_ids": list(bundle.case_ids), "selected_case_ids": list(bundle.case_ids),
        "executed_case_ids": [], "omitted_case_ids": list(bundle.case_ids),
        "cases": [], "summary": evidence.summarize([]), "complete": False,
        "truncated": False, "factual_status": "unknown", "runtime_attestation": "unavailable", "collection_errors": [],
    }
    run_id = None if args.diagnostic else report["run_id"]
    error = None
    try:
        health = wait_until_ready(session, args.base_url, timeout=args.startup_wait_timeout,
                                  poll_interval=args.startup_poll_interval, min_documents=args.min_documents,
                                  run_id=run_id)
        identity = None
        if not args.diagnostic and "app" in health:
            identity = evidence.verify_app_metadata(health["app"], binding, health=True)

        def runtime_snapshot(step):
            headers = web_request_headers(run_id, step)
            response = session.get(args.base_url.rstrip("/") + "/api/meta", timeout=args.timeout,
                                   headers=headers, allow_redirects=False)
            require_web_response(response, "Web metadata", headers)
            return evidence.byte_snapshot(response.content, status_code=response.status_code)

        report["runtime_pre"] = runtime_snapshot("meta-before")
        if not args.diagnostic:
            identity = evidence.verify_runtime(report["runtime_pre"], binding, previous=identity)
            # Reject an absent model before the first question. Also request
            # that exact selection on every POST in case the inventory changes.
            headers = web_request_headers(run_id, "models")
            inventory = session.get(args.base_url.rstrip("/") + "/api/models/data", timeout=args.timeout,
                                    headers=headers, allow_redirects=False)
            require_web_response(inventory, "Web model inventory", headers)
            require_installed_model(inventory.content, binding["model"])
        for position, case in enumerate(bundle.seed["cases"], start=1):
            payload = {"question": case["question"], "model": args.models[0], "require_selected_model": "1",
                "topk": str(args.topk),
                "lang": args.answer_language, "answer_language": args.answer_language, "role": args.role,
                "response_role": args.role, "role_style": "balanced", "debug_mode": "1"}
            headers = web_request_headers(run_id, f"ask-{position}")
            started = time.perf_counter()
            response = session.post(args.base_url.rstrip("/") + "/api/ask", data=payload, timeout=args.timeout,
                                    headers=headers, allow_redirects=False)
            latency = int((time.perf_counter() - started) * 1000)
            require_web_response(response, "Web answer", headers)
            binding_hash = response.headers.get("X-LocalRAG-Web-Eval-Binding-SHA256")
            revision = response.headers.get("X-LocalRAG-Index-Revision")
            truncated = response.headers.get("X-LocalRAG-Evidence-Truncated") != "false"
            report["truncated"] = report["truncated"] or truncated
            if not args.diagnostic:
                evidence.require(binding_hash == evidence.sha(evidence.canonical(binding)),
                                 "Web answer runtime binding missing or mismatched")
                evidence.require(revision == binding["index_revision"],
                                 "Web answer index revision missing or mismatched")
                evidence.require(not truncated, "Web answer may be truncated")
            answer, contexts, files = evidence.extract_evidence(response.content.decode("utf-8"), topk=args.topk)
            snapshot = evidence.byte_snapshot(response.content, status_code=response.status_code)
            snapshot.update(binding_sha256=binding_hash, index_revision=revision, truncated=truncated)
            report["cases"].append({"id": case["id"], "question": case["question"], "response": snapshot,
                "answer": evidence.text_snapshot(answer), "contexts": [evidence.text_snapshot(c) for c in contexts],
                "source_files": files, "bounded": match_case(case, answer, files), "latency_ms": latency})
            report["executed_case_ids"].append(case["id"])
            report["omitted_case_ids"] = list(bundle.case_ids[len(report["cases"]):])
        report["runtime_post"] = runtime_snapshot("meta-after")
        if not args.diagnostic:
            evidence.verify_runtime(report["runtime_post"], binding, previous=identity)
            report["runtime_attestation"] = "verified"
        else:
            report["runtime_attestation"] = "diagnostic_unverified"
        report["complete"] = len(report["cases"]) == 30
    except (WebCollectionError, WebResponseError, evidence.WebEvidenceError) as exc:
        error = str(exc)
    except requests.RequestException:
        error = "Web HTTP request failed"
    except (ValueError, TypeError, KeyError):
        error = "Invalid Web response"
    finally:
        session.close()
        if error is not None:
            report["collection_errors"].append(error)
        report["summary"] = evidence.summarize(report["cases"])
        save_report(output, report)
    if error is not None:
        print("Web collection incomplete/unavailable: " + error, file=sys.stderr)
        return 1
    print("Saved Web-v2 collection (whole-answer factual status unknown): " + str(output))
    return 0


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    args = parse_args()
    try:
        if args.legacy_diagnostic:
            if args.diagnostic:
                print("Select only one diagnostic mode", file=sys.stderr)
                return 1
            return legacy_main(args)
        return run_web_v2(args)
    except ReportOutputError as exc:
        print("Web report error: " + str(exc), file=sys.stderr)
        return 1
    except WebCollectionError as exc:
        print("Web collection stopped: " + str(exc), file=sys.stderr)
        return 1
    except (OSError, ValueError, TypeError, KeyError) as exc:
        print("Web collection rejected before requests: " + str(exc), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
