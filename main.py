import sys
import contextvars
import hashlib
import json
import html
import inspect
import logging
import asyncio
import os
import re
import socket
import tempfile
import threading
import time
import uuid
from collections import deque
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable
from urllib.parse import urlsplit, urlunsplit

import uvicorn
from uvicorn.importer import ImportFromStringError
from fastapi import BackgroundTasks, Body, Cookie, FastAPI, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import ValidationError

from localrag.adapters.boundary import ServerBoundary
from localrag.adapters.http_api_v1 import error_response, install_api
from localrag.domain.errors import AnswerProviderError, IndexNotReady, ServiceError
from localrag.domain.models import ContextPreview, QueryRequest
from localrag.runtime.auth import KeyStore
from localrag.runtime.execution import QueryTimings, query_timings
from localrag.runtime.jobs import current_job_id
from localrag.runtime.privacy import protect_access_logs, route_template, safe_http_method
from localrag.runtime.server import ServerRuntime
from localrag.runtime.settings import DEFAULT_LLM_MODEL, LIGHT_LLM_MODEL, ServerSettings


class StartupConfigurationError(ValueError, ImportFromStringError):
    """Keep normal import errors catchable and let Uvicorn report one safe line."""


# Both validators expose fixed messages without configuration values. Keep
# the handler limited to validation so unrelated startup failures stay visible.
try:
    server_settings = ServerSettings.from_env()
    server_keys = KeyStore.load(server_settings.keys_file) if server_settings.auth_enabled else None
except ValueError as exc:
    if __name__ == "__main__":
        raise SystemExit(f"LocalRAG startup failed. {exc}") from None
    raise StartupConfigurationError(str(exc)) from None

if server_settings.mode != "web":
    protect_access_logs()

model_apis = {
    "answer": server_settings.answer_api.host if server_settings.answer_api else "",
    "embedding": server_settings.embedding_api.host if server_settings.embedding_api else "",
}

sys.path.append(str((Path(__file__).parent / "app").resolve()))
from app import (  # noqa: E402
    DEFAULT_TOP_K,
    PROMPT_LANGUAGE_RULES,
    build_server_preview,
    fetch_model_inventory,
    model_backend,
    get_default_model,
    get_default_embedding_model_name,
    is_embedding_model_available_locally,
    get_default_docs_path_display,
    get_docs_path_display,
    get_embedding_model_name,
    get_embedding_runtime_info,
    get_index_status,
    get_index_status_meta,
    get_index_snapshot,
    get_indexed_file_count,
    list_available_embedding_models,
    normalize_embedding_model_name,
    fetch_model_names as get_ollama_models,
    prepare_embedding_model_artifact,
    get_retrieval_debug_snapshot,
    list_browsable_directories,
    load_persisted_index,
    rag_query_result as rag_query,
    _rag_query_with_evidence,
    rebuild_index,
    set_embedding_model,
    set_docs_path,
    set_ollama_request_id_provider,
    set_ollama_request_observer,
)

BASE_DIR = Path(__file__).resolve().parent
LOCALES_DIR = BASE_DIR / "app" / "locales"
VERSION_FILE = BASE_DIR / "VERSION"
SERVER_PROFILE_FILE = BASE_DIR / "server_profile.json"
LANGS = ["en", "ru", "nl", "zh", "he"]
DEFAULT_LANG = "en"
DEFAULT_ANSWER_LANGUAGE_SETTING = "interface"
STATUS_KEY_MAP = {
    "loading": "status_loading",
    "ready_loaded": "status_ready_loaded",
    "indexing": "status_indexing",
    "build_failed": "status_build_failed",
    "ready_ask": "status_ready_ask",
    "no_documents": "status_no_documents",
    "saved_failed": "status_saved_failed",
    "changes_detected": "status_changes_detected",
}
ROLE_PRESETS = {
    "analyst": {
        "label_key": "role_analyst",
    },
    "engineer": {
        "label_key": "role_engineer",
    },
    "archivist": {
        "label_key": "role_archivist",
    },
}
DEFAULT_ROLE = "analyst"
ROLE_STYLE_PRESETS = {
    "concise": {"label_key": "style_concise"},
    "balanced": {"label_key": "style_balanced"},
    "detailed": {"label_key": "style_detailed"},
}
CUSTOM_ROLE_STYLE_OPTIONS = {"", "inherit", "concise", "balanced", "detailed"}


def load_app_version() -> str:
    version = os.environ.get("APP_VERSION", "").strip()
    if version:
        return version
    try:
        version = VERSION_FILE.read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        version = ""
    return version or "0.11.1"


APP_NAME = "LocalRAG"
APP_VERSION = load_app_version()
BUILD_DATE_UTC = os.environ.get("BUILD_DATE_UTC", "").strip()
SERVICE_NAME = os.environ.get("SERVICE_NAME", "localrag").strip() or "localrag"
APP_ENV = os.environ.get("APP_ENV", "dev").strip() or "dev"
APP_RELEASE = os.environ.get("APP_RELEASE", "").strip() or APP_VERSION
APP_INSTANCE_ID = (
    os.environ.get("APP_INSTANCE_ID", "").strip()
    or f"{SERVICE_NAME}-{APP_ENV}"
)
SEO_PUBLIC_BASE_URL = (
    os.environ.get("SEO_PUBLIC_BASE_URL", "https://localrag.dev").strip().rstrip("/")
    or "https://localrag.dev"
)
SEO_INDEX_APP = os.environ.get("SEO_INDEX_APP", "").strip().lower() in {
    "1",
    "true",
    "yes",
    "on",
}
SEO_LAST_VERIFIED_AT = "2026-06-06"
DEFAULT_ROLE_STYLE = "balanced"
MODEL_NAME_PATTERN = re.compile(r"^[A-Za-z0-9._:/-]+$")
ROLE_ID_PATTERN = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
REQUEST_ID_PATTERN = re.compile(r"^[A-Za-z0-9._:/=-]{1,128}$")
PLACEHOLDER_TRANSLATION_PATTERNS = {
    "ru": re.compile(r"^[\?\s:;,\.\-\(\)\{\}\[\]!/0-9A-Za-z]+$"),
    "zh": re.compile(r"^[\?\s:;,\.\-\(\)\{\}\[\]!/0-9A-Za-z]+$"),
    "he": re.compile(r"^[\?\s:;,\.\-\(\)\{\}\[\]!/0-9A-Za-z]+$"),
}
CONTEXT_HEADER_PAGE_RE = re.compile(r"\bpage\s+(?P<page>\d+)\b", re.IGNORECASE)
CONTEXT_HEADER_LINES_RE = re.compile(
    r"\blines\s+(?P<start>\d+)\s*-\s*(?P<end>\d+)\b",
    re.IGNORECASE,
)
CONTEXT_HEADER_LINE_RE = re.compile(r"\bline\s+(?P<line>\d+)\b", re.IGNORECASE)
CORRELATION_ID_HEADER = "X-Request-ID"
CURRENT_CORRELATION_ID: contextvars.ContextVar[str] = contextvars.ContextVar(
    "localrag_correlation_id",
    default="",
)
STRUCTURED_LOGGER = logging.getLogger("localrag.observability")
INDEX_STATUS_VALUES = (
    "loading",
    "ready_loaded",
    "indexing",
    "build_failed",
    "ready_ask",
    "no_documents",
    "saved_failed",
    "changes_detected",
)
HTTP_DURATION_BUCKETS = (
    0.005,
    0.01,
    0.025,
    0.05,
    0.1,
    0.25,
    0.5,
    1.0,
    2.5,
    5.0,
    10.0,
    30.0,
    60.0,
    120.0,
    300.0,
)
CONTEXT_CHUNK_BUCKETS = (0.0, 1.0, 2.0, 4.0, 8.0, 16.0, 32.0, 64.0)
METRIC_HELP = {
    "localrag_http_requests_total": (
        "counter",
        "HTTP requests by route, method, and status class.",
    ),
    "localrag_http_request_duration_seconds": (
        "histogram",
        "HTTP request duration in seconds.",
    ),
    "localrag_rag_queries_total": (
        "counter",
        "RAG ask workflow attempts by outcome and selected model settings.",
    ),
    "localrag_rag_query_duration_seconds": (
        "histogram",
        "End-to-end RAG ask workflow duration in seconds.",
    ),
    "localrag_retrieval_context_chunks": (
        "histogram",
        "Returned retrieval context chunk count for successful RAG responses.",
    ),
    "localrag_ollama_requests_total": (
        "counter",
        "Ollama dependency calls by endpoint, outcome, and model.",
    ),
    "localrag_ollama_request_duration_seconds": (
        "histogram",
        "Ollama dependency call duration in seconds.",
    ),
    "localrag_index_status": (
        "gauge",
        "One-hot gauge for the current LocalRAG index status.",
    ),
    "localrag_indexed_file_count": (
        "gauge",
        "Number of source files currently represented in the index.",
    ),
    "localrag_reindex_jobs_total": (
        "counter",
        "Reindex jobs by outcome and trigger.",
    ),
    "localrag_reindex_duration_seconds": (
        "histogram",
        "Reindex job duration in seconds.",
    ),
    "localrag_model_pull_active": (
        "gauge",
        "Whether an Ollama model pull is currently active.",
    ),
    "localrag_query_slot_occupied": ("gauge", "Whether the single query execution slot is reserved."),
    "localrag_query_queue_depth": ("gauge", "Reserved waiting slots, including abandoned items until consumed."),
    "localrag_query_queue_capacity": ("gauge", "Waiting slots allowed in addition to the execution slot."),
    "localrag_structured_log_failures_total": ("counter", "Structured event writes that raised an exception."),
    "localrag_model_pull_failures_total": (
        "counter",
        "Failed Ollama model pull attempts.",
    ),
    "localrag_embedding_prepare_failures_total": (
        "counter",
        "Failed embedding model preparation attempts.",
    ),
    "localrag_observability_contract_violations_total": (
        "counter",
        "Observed missing telemetry fields or unsafe telemetry payloads.",
    ),
}


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def get_current_correlation_id() -> str:
    return CURRENT_CORRELATION_ID.get("")


set_ollama_request_id_provider(get_current_correlation_id)


def normalize_correlation_id(raw_value: str | None) -> str:
    candidate = str(raw_value or "").strip()
    if candidate and REQUEST_ID_PATTERN.match(candidate):
        return candidate
    return str(uuid.uuid4())


def metric_label_value(value: Any, fallback: str = "unknown") -> str:
    text = str(value if value is not None else "").strip()
    if not text:
        return fallback
    text = " ".join(text.split())
    return text[:120]


def base_metric_labels(extra: dict[str, Any] | None = None) -> dict[str, str]:
    labels = {
        "service_name": SERVICE_NAME,
        "app_env": APP_ENV,
        "app_release": APP_RELEASE,
    }
    if extra:
        labels.update({key: metric_label_value(value) for key, value in extra.items()})
    return labels


def prometheus_escape(value: str) -> str:
    return str(value).replace("\\", "\\\\").replace("\n", "\\n").replace('"', '\\"')


def format_prometheus_labels(labels: tuple[tuple[str, str], ...]) -> str:
    if not labels:
        return ""
    return "{" + ",".join(
        f'{key}="{prometheus_escape(value)}"' for key, value in labels
    ) + "}"


class MetricsRegistry:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._counters: dict[str, dict[tuple[tuple[str, str], ...], float]] = {}
        self._histograms: dict[
            str,
            dict[tuple[tuple[str, str], ...], dict[str, Any]],
        ] = {}

    def _label_key(self, labels: dict[str, Any] | None) -> tuple[tuple[str, str], ...]:
        safe_labels = labels or {}
        return tuple(
            sorted((str(key), metric_label_value(value)) for key, value in safe_labels.items())
        )

    def inc_counter(
        self,
        name: str,
        labels: dict[str, Any] | None = None,
        amount: float = 1.0,
    ) -> None:
        key = self._label_key(labels)
        with self._lock:
            metric = self._counters.setdefault(name, {})
            metric[key] = metric.get(key, 0.0) + float(amount)

    def observe_histogram(
        self,
        name: str,
        value: float,
        labels: dict[str, Any] | None = None,
        buckets: tuple[float, ...] = HTTP_DURATION_BUCKETS,
    ) -> None:
        key = self._label_key(labels)
        safe_value = max(0.0, float(value))
        with self._lock:
            metric = self._histograms.setdefault(name, {})
            data = metric.setdefault(
                key,
                {
                    "buckets": {bucket: 0 for bucket in buckets},
                    "inf": 0,
                    "sum": 0.0,
                    "count": 0,
                },
            )
            for bucket in data["buckets"]:
                if safe_value <= bucket:
                    data["buckets"][bucket] += 1
            data["inf"] += 1
            data["sum"] += safe_value
            data["count"] += 1

    def render_prometheus(self, samples: Iterable[tuple[str, float, dict[str, str]]] = ()) -> str:
        # Gauges belong to this scrape. Never retain a previous model label
        # or interleave snapshots from two concurrent scrapes.
        gauges = {}
        for name, value, labels in samples:
            gauges.setdefault(name, {})[self._label_key(labels)] = float(value)
        with self._lock:
            counters = {
                name: dict(series)
                for name, series in self._counters.items()
            }
            histograms = {
                name: {
                    labels: {
                        "buckets": dict(data["buckets"]),
                        "inf": data["inf"],
                        "sum": data["sum"],
                        "count": data["count"],
                    }
                    for labels, data in series.items()
                }
                for name, series in self._histograms.items()
            }

        lines: list[str] = []
        emitted: set[str] = set()

        def emit_header(name: str) -> None:
            if name in emitted:
                return
            metric_type, help_text = METRIC_HELP.get(
                name,
                ("gauge", f"{name} metric."),
            )
            lines.append(f"# HELP {name} {help_text}")
            lines.append(f"# TYPE {name} {metric_type}")
            emitted.add(name)

        for name in sorted(counters):
            emit_header(name)
            for labels, value in sorted(counters[name].items()):
                lines.append(f"{name}{format_prometheus_labels(labels)} {value:g}")

        for name in sorted(gauges):
            emit_header(name)
            for labels, value in sorted(gauges[name].items()):
                lines.append(f"{name}{format_prometheus_labels(labels)} {value:g}")

        for name in sorted(histograms):
            emit_header(name)
            for labels, data in sorted(histograms[name].items()):
                for bucket, value in sorted(data["buckets"].items()):
                    bucket_labels = tuple(sorted(labels + (("le", f"{bucket:g}"),)))
                    lines.append(
                        f"{name}_bucket{format_prometheus_labels(bucket_labels)} {value:g}"
                    )
                inf_labels = tuple(sorted(labels + (("le", "+Inf"),)))
                lines.append(
                    f"{name}_bucket{format_prometheus_labels(inf_labels)} {data['inf']:g}"
                )
                lines.append(f"{name}_count{format_prometheus_labels(labels)} {data['count']:g}")
                lines.append(f"{name}_sum{format_prometheus_labels(labels)} {data['sum']:g}")

        return "\n".join(lines) + "\n"


METRICS = MetricsRegistry()


def hash_private_value(value: str | None) -> str:
    text = str(value or "").strip()
    if not text:
        return ""
    digest = hashlib.sha256(
        f"{SERVICE_NAME}|{APP_ENV}|{text}".encode("utf-8", errors="ignore")
    ).hexdigest()
    return digest[:16]


def user_agent_family(user_agent: str | None) -> str:
    value = str(user_agent or "").lower()
    if "pytest" in value or "testclient" in value:
        return "testclient"
    if "chrome" in value:
        return "chrome"
    if "firefox" in value:
        return "firefox"
    if "safari" in value:
        return "safari"
    if "curl" in value:
        return "curl"
    if "python" in value:
        return "python"
    return "unknown"


def status_class(status_code: int) -> str:
    try:
        code = int(status_code)
    except Exception:
        return "unknown"
    return f"{code // 100}xx"


def build_structured_log_payload(
    *,
    event_name: str,
    event_domain: str,
    event_outcome: str,
    severity: str,
    message: str,
    correlation_id: str | None = None,
    **fields: Any,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "service_name": SERVICE_NAME,
        "app_env": APP_ENV,
        "app_release": APP_RELEASE,
        "app_version": APP_VERSION,
        "app_instance_id": APP_INSTANCE_ID,
        "correlation_id": correlation_id or get_current_correlation_id() or str(uuid.uuid4()),
        "event_name": event_name,
        "event_domain": event_domain,
        "event_outcome": event_outcome,
        "severity": severity,
        "message": message,
        "timestamp_utc": utc_now_iso(),
        "host": socket.gethostname(),
    }
    for key, value in fields.items():
        if value is None:
            continue
        if isinstance(value, (str, int, float, bool)):
            payload[key] = value
        else:
            payload[key] = str(value)
    return payload


def log_structured_event(
    event_name: str,
    event_domain: str,
    event_outcome: str,
    *,
    severity: str = "info",
    message: str = "",
    correlation_id: str | None = None,
    **fields: Any,
) -> None:
    payload = build_structured_log_payload(
        event_name=event_name,
        event_domain=event_domain,
        event_outcome=event_outcome,
        severity=severity,
        message=message or event_name,
        correlation_id=correlation_id,
        **fields,
    )
    missing = [
        key
        for key in (
            "service_name",
            "app_env",
            "app_release",
            "correlation_id",
            "event_name",
            "event_domain",
            "event_outcome",
            "severity",
            "timestamp_utc",
            "host",
        )
        if not payload.get(key)
    ]
    if missing:
        METRICS.inc_counter(
            "localrag_observability_contract_violations_total",
            base_metric_labels({"field": ",".join(missing)}),
        )
    level = getattr(logging, severity.upper(), logging.INFO)
    try:
        STRUCTURED_LOGGER.log(level, json.dumps(payload, ensure_ascii=False, sort_keys=True))
    except Exception:
        # Never retry a completed operation because its log sink failed.
        # Avoid recursively logging the error or the event contents.
        METRICS.inc_counter("localrag_structured_log_failures_total", base_metric_labels())


def record_admin_job(*, job_id, kind, request_id, duration_seconds, error_code):
    failed = error_code is not None
    log_structured_event(
        "admin_job_completed", "index" if kind == "index_rebuild" else "model",
        "failure" if failed else "success",
        severity="error" if failed else "info",
        message="Administrative job completed",
        correlation_id=request_id, job_id=job_id, job_kind=kind,
        duration_ms=int(duration_seconds * 1000), error_code=error_code,
    )


def record_ollama_request(
    endpoint: str,
    outcome: str,
    duration_seconds: float,
    *,
    model_name: str = "",
    correlation_id: str | None = None,
    error_type: str = "",
    generation_phase: str | None = None,
    usage: dict[str, int] | None = None,
) -> None:
    labels = base_metric_labels(
        {
            "endpoint": endpoint,
            "outcome": outcome,
            "model_name": model_name or "none",
        }
    )
    METRICS.inc_counter("localrag_ollama_requests_total", labels)
    METRICS.observe_histogram(
        "localrag_ollama_request_duration_seconds",
        duration_seconds,
        base_metric_labels({"endpoint": endpoint, "model_name": model_name or "none"}),
    )
    log_structured_event(
        "ollama_request_completed",
        "ollama",
        outcome,
        severity="error" if outcome == "failure" else "info",
        message="Ollama request completed",
        correlation_id=correlation_id,
        job_id=current_job_id.get(),
        endpoint=endpoint,
        model_name=model_name or "none",
        duration_ms=int(duration_seconds * 1000),
        error_type=error_type,
        generation_phase=generation_phase,
        **(usage or {}),
    )


set_ollama_request_observer(record_ollama_request)


def runtime_gauges() -> Iterable[tuple[str, float, dict[str, str]]]:
    code, _ = get_index_status_meta()
    for status in INDEX_STATUS_VALUES:
        yield "localrag_index_status", float(code == status), base_metric_labels({"status": status})
    labels = base_metric_labels()
    yield "localrag_indexed_file_count", get_indexed_file_count(), labels
    occupied, queued, capacity = server_runtime.gate.query_load()
    yield "localrag_query_slot_occupied", occupied, labels
    yield "localrag_query_queue_depth", queued, labels
    yield "localrag_query_queue_capacity", capacity, labels
    pull_state = get_model_pull_state()
    model_name = str(pull_state.get("model") or "none")
    yield ("localrag_model_pull_active", float(bool(pull_state.get("active"))),
           base_metric_labels({"model_name": model_name}))


RECOMMENDED_MODEL_CATALOG = [
    {
        "name": DEFAULT_LLM_MODEL,
        "summary_key": "model_catalog_gemma4_12b_qat",
        "profile_key": "models_profile_standard",
        "download_size": "7.2 GB",
        "context_window": "256K",
        "status": "stable",
    },
    {
        "name": LIGHT_LLM_MODEL,
        "summary_key": "model_catalog_gemma4_e4b_qat",
        "profile_key": "models_profile_compact",
        "download_size": "6.1 GB",
        "context_window": "128K",
        "status": "stable",
    },
    {
        "name": "qwen3.5:4b",
        "summary_key": "model_catalog_qwen3_5_4b",
        "profile_key": "models_profile_light",
        "download_size": "3.3–4.0 GB",
        "context_window": "256K",
        "status": "stable",
    },
    {
        "name": "qwen3.5:9b",
        "summary_key": "model_catalog_qwen3_5_9b",
        "profile_key": "models_profile_balanced",
        "download_size": "6.6–7.6 GB",
        "context_window": "256K",
        "status": "stable",
    },
    {
        "name": "gemma4:12b",
        "summary_key": "model_catalog_gemma4_12b",
        "profile_key": "models_profile_quality",
        "download_size": "7.7–8.0 GB",
        "context_window": "256K",
        "status": "stable",
    },
    {
        "name": "granite4.2:8b",
        "summary_key": "model_catalog_granite4_2_8b",
        "profile_key": "models_profile_rag",
        "download_size": "5.3 GB",
        "context_window": "128K",
        "status": "experimental",
        "language_note_key": "model_catalog_granite4_2_8b_language_note",
    },
    {
        "name": "qwen3.8:27b",
        "summary_key": "model_catalog_qwen3_8_27b",
        "profile_key": "models_profile_workstation",
        "download_size": "18–19 GB",
        "context_window": "256K",
        "status": "experimental",
    },
    {
        "name": "qwen4:35b-a3b",
        "summary_key": "model_catalog_qwen4_35b_a3b",
        "profile_key": "models_profile_large",
        "download_size": "37 GB",
        "context_window": "1M",
        "status": "experimental",
    },
]
RECOMMENDED_EMBEDDING_MODEL_CATALOG = [
    {
        "name": "intfloat/multilingual-e5-large",
        "summary_key": "embedding_model_catalog_e5_large",
        "parameters": "560M",
        "context_window": "512",
        "status": "stable",
    },
    {
        "name": "BAAI/bge-m3",
        "summary_key": "embedding_model_catalog_bge_m3",
        "parameters": "568M",
        "context_window": "8192",
        "status": "stable",
    },
    {
        "name": "Alibaba-NLP/gte-multilingual-base",
        "summary_key": "embedding_model_catalog_gte_multilingual_base",
        "parameters": "305M",
        "context_window": "8192",
        "status": "stable",
    },
    {
        "name": "Qwen/Qwen3-Embedding-0.6B",
        "summary_key": "embedding_model_catalog_qwen3_0_6b",
        "parameters": "0.6B",
        "context_window": "32K",
        "status": "experimental",
    },
    {
        "name": "google/embeddinggemma-300m",
        "summary_key": "embedding_model_catalog_embeddinggemma_300m",
        "parameters": "300M",
        "context_window": "2048",
        "status": "experimental",
        "license_ack_required": True,
    },
]
ROLE_IMAGE_LIBRARY = [
    {"value": "analyst", "path": "roles/analyst.png"},
    {"value": "engineer", "path": "roles/engineer.png"},
    {"value": "archivist", "path": "roles/archivist.png"},
    {"value": "strategist", "path": "roles/strategist.png"},
    {"value": "scout", "path": "roles/scout.png"},
    {"value": "alchemist", "path": "roles/alchemist.png"},
    {"value": "inquisitor", "path": "roles/inquisitor.png"},
    {"value": "bard", "path": "roles/bard.png"},
    {"value": "mentor", "path": "roles/mentor.png"},
    {"value": "summoner", "path": "roles/summoner.png"},
    {"value": "scribe", "path": "roles/scribe.png"},
    {"value": "astrologer", "path": "roles/astrologer.png"},
    {"value": "oracle", "path": "roles/oracle.png"},
    {"value": "blacksmith", "path": "roles/blacksmith.png"},
    {"value": "curator", "path": "roles/curator.png"},
    {"value": "guardian", "path": "roles/guardian.png"},
]
ROLE_IMAGE_DEFAULTS = {
    "analyst": "analyst",
    "engineer": "engineer",
    "archivist": "archivist",
}
ROLE_PROMPT_PARTS = {
    "en": {
        "analyst": (
            "Role: Analyst.\n"
            "Use only the provided context and avoid speculation.",
            "Preferred structure:\n"
            "Short conclusion:\n"
            "Facts from context:\n"
            "Risks or uncertainties:"
        ),
        "engineer": (
            "Role: Engineer.\n"
            "Use only the provided context and stay implementation-oriented.",
            "Preferred structure:\n"
            "Short answer:\n"
            "Steps:\n"
            "Validation:"
        ),
        "archivist": (
            "Role: Archivist.\n"
            "Preserve source intent and be precise about what is explicitly known from context.",
            "Preferred structure:\n"
            "Direct answer:\n"
            "Context evidence:\n"
            "Missing data:"
        ),
    },
    "ru": {
        "analyst": (
            "\u0420\u043e\u043b\u044c: \u0410\u043d\u0430\u043b\u0438\u0442\u0438\u043a.\n"
            "\u0418\u0441\u043f\u043e\u043b\u044c\u0437\u0443\u0439 \u0442\u043e\u043b\u044c\u043a\u043e \u043f\u0440\u0435\u0434\u043e\u0441\u0442\u0430\u0432\u043b\u0435\u043d\u043d\u044b\u0439 \u043a\u043e\u043d\u0442\u0435\u043a\u0441\u0442 \u0438 \u043d\u0435 \u0434\u043e\u0434\u0443\u043c\u044b\u0432\u0430\u0439 \u0444\u0430\u043a\u0442\u044b.",
            "\u041f\u0440\u0435\u0434\u043f\u043e\u0447\u0442\u0438\u0442\u0435\u043b\u044c\u043d\u044b\u0439 \u0444\u043e\u0440\u043c\u0430\u0442:\n"
            "\u041a\u0440\u0430\u0442\u043a\u0438\u0439 \u0432\u044b\u0432\u043e\u0434:\n"
            "\u0424\u0430\u043a\u0442\u044b \u0438\u0437 \u043a\u043e\u043d\u0442\u0435\u043a\u0441\u0442\u0430:\n"
            "\u041d\u0435\u043e\u043f\u0440\u0435\u0434\u0435\u043b\u0435\u043d\u043d\u043e\u0441\u0442\u0438 \u0438\u043b\u0438 \u0440\u0438\u0441\u043a\u0438:"
        ),
        "engineer": (
            "\u0420\u043e\u043b\u044c: \u0418\u043d\u0436\u0435\u043d\u0435\u0440.\n"
            "\u0418\u0441\u043f\u043e\u043b\u044c\u0437\u0443\u0439 \u0442\u043e\u043b\u044c\u043a\u043e \u043f\u0440\u0435\u0434\u043e\u0441\u0442\u0430\u0432\u043b\u0435\u043d\u043d\u044b\u0439 \u043a\u043e\u043d\u0442\u0435\u043a\u0441\u0442 \u0438 \u043e\u0442\u0432\u0435\u0447\u0430\u0439 \u043f\u0440\u0430\u043a\u0442\u0438\u0447\u043d\u043e.",
            "\u041f\u0440\u0435\u0434\u043f\u043e\u0447\u0442\u0438\u0442\u0435\u043b\u044c\u043d\u044b\u0439 \u0444\u043e\u0440\u043c\u0430\u0442:\n"
            "\u041a\u043e\u0440\u043e\u0442\u043a\u0438\u0439 \u043e\u0442\u0432\u0435\u0442:\n"
            "\u0428\u0430\u0433\u0438:\n"
            "\u041f\u0440\u043e\u0432\u0435\u0440\u043a\u0430:"
        ),
        "archivist": (
            "\u0420\u043e\u043b\u044c: \u0410\u0440\u0445\u0438\u0432\u0430\u0440\u0438\u0443\u0441.\n"
            "\u0421\u043e\u0445\u0440\u0430\u043d\u044f\u0439 \u0441\u043c\u044b\u0441\u043b \u0438\u0441\u0442\u043e\u0447\u043d\u0438\u043a\u0430 \u0438 \u0442\u043e\u0447\u043d\u043e \u043e\u0442\u0434\u0435\u043b\u044f\u0439 \u0438\u0437\u0432\u0435\u0441\u0442\u043d\u043e\u0435 \u043e\u0442 \u043d\u0435\u0438\u0437\u0432\u0435\u0441\u0442\u043d\u043e\u0433\u043e.",
            "\u041f\u0440\u0435\u0434\u043f\u043e\u0447\u0442\u0438\u0442\u0435\u043b\u044c\u043d\u044b\u0439 \u0444\u043e\u0440\u043c\u0430\u0442:\n"
            "\u041f\u0440\u044f\u043c\u043e\u0439 \u043e\u0442\u0432\u0435\u0442:\n"
            "\u041e\u043f\u043e\u0440\u0430 \u043d\u0430 \u043a\u043e\u043d\u0442\u0435\u043a\u0441\u0442:\n"
            "\u0427\u0435\u0433\u043e \u043d\u0435 \u0445\u0432\u0430\u0442\u0430\u0435\u0442:"
        ),
    },
}
STYLE_PROMPT_LIBRARY = {
    "en": {
        "concise": (
            "Style: concise. If one sentence fully answers the question, give just that sentence "
            "without headings or repetition."
        ),
        "balanced": (
            "Style: balanced. Use moderate detail and clear section breaks."
        ),
        "detailed": (
            "Style: detailed. Be thorough, but stay grounded strictly in the context."
        ),
    },
    "ru": {
        "concise": (
            "Стиль: кратко. Если для полного ответа достаточно одного предложения, "
            "ограничься им. Пиши без заголовков и повторов."
        ),
        "balanced": (
            "\u0421\u0442\u0438\u043b\u044c: \u0441\u0431\u0430\u043b\u0430\u043d\u0441\u0438\u0440\u043e\u0432\u0430\u043d\u043d\u043e. \u0414\u0430\u0439 \u0434\u043e\u0441\u0442\u0430\u0442\u043e\u0447\u043d\u043e \u0434\u0435\u0442\u0430\u043b\u0435\u0439, \u043d\u043e \u0431\u0435\u0437 \u043b\u0438\u0448\u043d\u0435\u0439 \u0432\u043e\u0434\u044b."
        ),
        "detailed": (
            "\u0421\u0442\u0438\u043b\u044c: \u043f\u043e\u0434\u0440\u043e\u0431\u043d\u043e. \u0414\u0430\u0439 \u043f\u043e\u043b\u043d\u044b\u0439 \u0440\u0430\u0437\u0431\u043e\u0440, \u043d\u043e \u0441\u0442\u0440\u043e\u0433\u043e \u0432 \u0440\u0430\u043c\u043a\u0430\u0445 \u043a\u043e\u043d\u0442\u0435\u043a\u0441\u0442\u0430."
        ),
    },
}


def load_translations(lang: str):
    lang = normalize_lang(lang)
    with open(LOCALES_DIR / f"{DEFAULT_LANG}.json", "r", encoding="utf-8") as fh:
        fallback = json.load(fh)
    if lang == DEFAULT_LANG:
        return fallback
    locale_file = LOCALES_DIR / f"{lang}.json"
    if locale_file.exists():
        with open(locale_file, "r", encoding="utf-8") as fh:
            current = json.load(fh)
        if lang in PLACEHOLDER_TRANSLATION_PATTERNS:
            pattern = PLACEHOLDER_TRANSLATION_PATTERNS[lang]
            for key, value in list(current.items()):
                if not isinstance(value, str):
                    continue
                if value.count("?") < 3:
                    continue
                if pattern.match(value.strip()):
                    current[key] = fallback.get(key, value)
        merged = dict(fallback)
        merged.update(current)
        return merged
    return fallback


def translate(key: str, lang: str) -> str:
    return load_translations(lang).get(key, key)


def localize_context_header(header: str, t_local) -> str:
    # A filename can itself contain words like "page 3".
    name, separator, localized = header.partition(" | ")
    if name.startswith("[[unknown source]") or name == "[unknown source]":
        name = name.replace("[unknown source]", f"[{t_local('context_source_unknown')}]")
    localized = CONTEXT_HEADER_PAGE_RE.sub(
        lambda match: t_local("context_source_page").format(page=match.group("page")),
        localized,
    )
    localized = CONTEXT_HEADER_LINES_RE.sub(
        lambda match: t_local("context_source_lines").format(
            start=match.group("start"),
            end=match.group("end"),
        ),
        localized,
    )
    localized = CONTEXT_HEADER_LINE_RE.sub(
        lambda match: t_local("context_source_line").format(line=match.group("line")),
        localized,
    )
    return name + separator + localized


def legacy_web_preview(text: str) -> ContextPreview:
    """Only historical Web extensions supply prejoined text without boundaries."""
    blocks = []
    for chunk in text.split("\n---\n"):
        lines = chunk.strip().splitlines()
        if lines:
            blocks.append((lines[0], "\n".join(lines[1:])))
    return ContextPreview(tuple(blocks))


logging.basicConfig(
    filename=str(BASE_DIR / "localrag.log"),
    encoding="utf-8",
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
)

_index_bootstrap_lock = threading.Lock()
_index_bootstrap_done = False


def run_reindex_job(
    *,
    trigger: str,
    correlation_id: str | None = None,
    job_id: str | None = None,
) -> str:
    resolved_correlation_id = correlation_id or get_current_correlation_id() or str(uuid.uuid4())
    resolved_job_id = job_id or str(uuid.uuid4())
    token = CURRENT_CORRELATION_ID.set(resolved_correlation_id)
    started = time.perf_counter()
    outcome = "success"
    error_type = ""
    result = ""
    try:
        result = rebuild_index(startup=True) if trigger == "startup" else rebuild_index()
        code, _ = get_index_status_meta()
        if code in {"build_failed", "saved_failed"}:
            outcome = "failure"
        return result
    except Exception as exc:  # noqa: BLE001
        outcome = "failure"
        error_type = type(exc).__name__
        raise
    finally:
        duration_seconds = time.perf_counter() - started
        code, _ = get_index_status_meta()
        METRICS.inc_counter(
            "localrag_reindex_jobs_total",
            base_metric_labels({"outcome": outcome, "trigger": trigger}),
        )
        METRICS.observe_histogram(
            "localrag_reindex_duration_seconds",
            duration_seconds,
            base_metric_labels({"trigger": trigger}),
        )
        log_structured_event(
            "reindex_job_completed",
            "index",
            outcome,
            severity="error" if outcome == "failure" else "info",
            message="Reindex job completed",
            correlation_id=resolved_correlation_id,
            job_id=resolved_job_id,
            trigger=trigger,
            index_status=code,
            indexed_file_count=get_indexed_file_count(),
            duration_ms=int(duration_seconds * 1000),
            error_type=error_type,
        )
        CURRENT_CORRELATION_ID.reset(token)


def ensure_index_ready_on_startup() -> None:
    global _index_bootstrap_done
    if _index_bootstrap_done:
        return
    with _index_bootstrap_lock:
        if _index_bootstrap_done:
            return
        if os.environ.get("SKIP_INDEX_BOOTSTRAP", "").strip().lower() in {
            "1",
            "true",
            "yes",
            "on",
        }:
            logging.info("Skipping index bootstrap due to SKIP_INDEX_BOOTSTRAP")
            log_structured_event(
                "startup_index_bootstrap_skipped",
                "index",
                "skipped",
                severity="info",
                message="Startup index bootstrap skipped",
                correlation_id=f"startup:{APP_INSTANCE_ID}",
                trigger="startup",
            )
            _index_bootstrap_done = True
            return
        if load_persisted_index():
            logging.info("Loaded persisted index on startup")
            log_structured_event(
                "startup_index_bootstrap_completed",
                "index",
                "success",
                severity="info",
                message="Loaded persisted index on startup",
                correlation_id=f"startup:{APP_INSTANCE_ID}",
                trigger="startup",
                index_status=get_index_status_meta()[0],
                indexed_file_count=get_indexed_file_count(),
            )
        else:
            run_reindex_job(
                trigger="startup",
                correlation_id=f"startup:{APP_INSTANCE_ID}",
            )
            logging.info("Startup index rebuild finished (%s)", get_index_status_meta()[0])
        _index_bootstrap_done = True


@asynccontextmanager
async def lifespan(app: FastAPI):
    skip = os.environ.get("LOCALRAG_SKIP_STARTUP", "").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }
    await server_runtime.start(skip=skip)
    try:
        yield
    finally:
        await server_runtime.close()


TEMPLATES_DIR = BASE_DIR / "web" / "templates"
STATIC_DIR = BASE_DIR / "web" / "static"
APP_STATIC_DIR = BASE_DIR / "app" / "static"
app = FastAPI(title=APP_NAME, version=APP_VERSION, lifespan=lifespan)
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")
if APP_STATIC_DIR.exists():
    app.mount(
        "/app-static",
        StaticFiles(directory=str(APP_STATIC_DIR)),
        name="app-static",
    )


def record_http_outcome(
    *, correlation_id: str, method: str, route: str, status_code: int | None,
    duration_seconds: float, client_host: str, user_agent: str | None,
    lang: str | None = None, timings: QueryTimings | None = None, error_type: str = "",
) -> None:
    # Method tokens on untrusted requests must not create arbitrary series.
    method = safe_http_method(method)
    # A cancelled ASGI task never supplied an HTTP response to this middleware.
    # Count the request without inventing a status or triggering the 5xx alert.
    if status_code is None:
        event, message, outcome = "http_request_cancelled", "HTTP request cancelled", "skipped"
        status_class_value = None
    else:
        event, message = "http_request_completed", "HTTP request completed"
        outcome = "success" if status_code < 400 else "validation_error" if status_code < 500 else "failure"
        status_class_value = status_class(status_code)
    labels = {"route": route, "method": method}
    METRICS.inc_counter(
        "localrag_http_requests_total", base_metric_labels({**labels, "status_class": status_class_value or "cancelled"}),
    )
    METRICS.observe_histogram(
        "localrag_http_request_duration_seconds", duration_seconds, base_metric_labels(labels),
    )
    log_structured_event(
        event, "http", outcome,
        severity="error" if outcome == "failure" else "info",
        message=message,
        correlation_id=correlation_id,
        http_method=method,
        http_route=route,
        http_status_code=status_code,
        http_status_class=status_class_value,
        duration_ms=int(duration_seconds * 1000),
        queue_wait_ns=timings.queue_wait_ns if timings is not None else None,
        corpus_filter_ns=timings.corpus_filter_ns if timings is not None else None,
        retrieval_ns=timings.retrieval_ns if timings is not None else None,
        client_ip_hash=hash_private_value(client_host),
        user_agent_family=user_agent_family(user_agent),
        lang=lang,
        error_type=error_type,
    )


@app.middleware("http")
async def observability_middleware(request: Request, call_next):
    correlation_id = normalize_correlation_id(request.headers.get(CORRELATION_ID_HEADER))
    token = CURRENT_CORRELATION_ID.set(correlation_id)
    timings = QueryTimings() if request.scope["path"] in {"/api/ask", "/api/v1/query"} else None
    timing_token = query_timings.set(timings)
    started = time.perf_counter()
    status_code = 500
    error_type = ""
    try:
        response = await call_next(request)
        status_code = int(response.status_code)
    except asyncio.CancelledError:
        status_code = None
        raise
    except Exception as exc:  # noqa: BLE001
        error_type = type(exc).__name__
        logging.error("Unhandled HTTP request exception (%s)", error_type)
        response = error_response(ServiceError("internal_error", "Internal server error.", 500), correlation_id)
    finally:
        query_timings.reset(timing_token)
        CURRENT_CORRELATION_ID.reset(token)
        record_http_outcome(
            correlation_id=correlation_id, method=request.method, route=route_template(request.scope),
            status_code=status_code, duration_seconds=time.perf_counter() - started,
            client_host=request.client.host if request.client else "",
            user_agent=request.headers.get("user-agent"),
            lang=normalize_lang(request.cookies.get("lang") or request.query_params.get("lang")),
            timings=timings, error_type=error_type,
        )
    response.headers[CORRELATION_ID_HEADER] = correlation_id
    return response


templates = Jinja2Templates(directory=str(TEMPLATES_DIR))
STATIC_VERSION = os.environ.get("STATIC_VERSION")
HISTORY_COOKIE_NAME = "localrag_session_id"
HISTORY_MAX_ITEMS = max(1, int(os.environ.get("HISTORY_MAX_ITEMS", "25")))
HISTORY_TEXT_LIMIT = max(200, int(os.environ.get("HISTORY_TEXT_LIMIT", "4000")))
DEFAULT_HISTORY_LIMIT = max(
    1,
    min(
        HISTORY_MAX_ITEMS,
        int(os.environ.get("DEFAULT_HISTORY_LIMIT", str(min(12, HISTORY_MAX_ITEMS)))),
    ),
)


def static_url(path: str) -> str:
    url = app.url_path_for("static", path=path)
    version = STATIC_VERSION
    if version is None:
        try:
            target = (STATIC_DIR / path).resolve()
            version = str(int(target.stat().st_mtime))
        except FileNotFoundError:
            version = None
    if version:
        separator = "&" if "?" in url else "?"
        url = f"{url}{separator}v={version}"
    return url


templates.env.globals["static_url"] = static_url
templates.env.globals["default_history_limit"] = DEFAULT_HISTORY_LIMIT
templates.env.globals["history_max_items"] = HISTORY_MAX_ITEMS
templates.env.globals["default_role_style"] = DEFAULT_ROLE_STYLE
templates.env.globals["default_answer_language_setting"] = (
    DEFAULT_ANSWER_LANGUAGE_SETTING
)
templates.env.globals["app_version"] = APP_VERSION

_history_lock = threading.Lock()
_history_store: dict[str, deque[dict[str, Any]]] = {}
_model_pull_lock = threading.Lock()
_server_profile_lock = threading.Lock()
_model_pull_state: dict[str, Any] = {
    "active": False,
    "model": "",
    "status": "idle",
    "completed": None,
    "total": None,
    "error": "",
    "started_at": None,
    "finished_at": None,
}
_embedding_model_pull_lock = threading.Lock()
_embedding_model_pull_state: dict[str, Any] = {
    "active": False,
    "model": "",
    "status": "idle",
    "error": "",
    "started_at": None,
    "finished_at": None,
}


def normalize_role(raw_role: str | None) -> str:
    role = (raw_role or "").strip().lower()
    if role in ROLE_PRESETS:
        return role
    return DEFAULT_ROLE


def normalize_role_id(raw_role: Any) -> str:
    role = str(raw_role or "").strip().lower()
    if role in ROLE_PRESETS:
        return role
    if role.startswith("custom-") and ROLE_ID_PATTERN.match(role):
        return role
    return DEFAULT_ROLE


def trim_role_label(raw_value: Any) -> str:
    value = str(raw_value or "").strip()
    if len(value) <= 80:
        return value
    return value[:77] + "..."


def get_role_display_name(role: str, t_local, fallback_label: str | None = None) -> str:
    role_value = normalize_role_id(role)
    if role_value in ROLE_PRESETS:
        return t_local(ROLE_PRESETS[role_value]["label_key"])
    fallback = trim_role_label(fallback_label)
    if fallback:
        return fallback
    return role_value.replace("_", " ").replace("-", " ").title()


def normalize_role_style(raw_style: str | None) -> str:
    style = (raw_style or "").strip().lower()
    if style in ROLE_STYLE_PRESETS:
        return style
    return DEFAULT_ROLE_STYLE


def normalize_lang(raw_lang: str | None) -> str:
    lang = (raw_lang or "").strip().lower()
    if lang in LANGS:
        return lang
    return DEFAULT_LANG


def normalize_answer_language_setting(raw_value: Any) -> str:
    value = str(raw_value or "").strip().lower()
    if value in {"", "inherit", "interface", "ui", "default"}:
        return DEFAULT_ANSWER_LANGUAGE_SETTING
    if value in LANGS:
        return value
    return DEFAULT_ANSWER_LANGUAGE_SETTING


def get_app_meta() -> dict[str, Any]:
    workspace_files_path = str((BASE_DIR / "files").resolve())
    meta: dict[str, Any] = {
        "name": APP_NAME,
        "service_name": SERVICE_NAME,
        "app_env": APP_ENV,
        "app_release": APP_RELEASE,
        "app_instance_id": APP_INSTANCE_ID,
        "version": APP_VERSION,
        "author_name": "Sergey360",
        "author_url": "https://github.com/Sergey360",
        "github_url": "https://github.com/Sergey360/LocalRAG",
        "default_model": get_default_model([]),
        "embedding_model": get_embedding_model_name(),
        "default_embedding_model": get_default_embedding_model_name(),
        "docs_path": get_docs_path_display(),
        "default_docs_path": get_default_docs_path_display(),
        "workspace_files_path": workspace_files_path,
        "supported_languages": list(LANGS),
        "default_answer_language_setting": DEFAULT_ANSWER_LANGUAGE_SETTING,
        "history_max_items": HISTORY_MAX_ITEMS,
        "default_history_limit": DEFAULT_HISTORY_LIMIT,
        "embedding_runtime": get_embedding_runtime_info(),
        "model_apis": model_apis,
    }
    if BUILD_DATE_UTC:
        meta["build_date_utc"] = BUILD_DATE_UTC
    return meta


SEO_LOCALE_META = {
    "en": {
        "html_lang": "en",
        "og_locale": "en_US",
        "title": "Local AI Search for Private Documents - LocalRAG",
        "description": (
            "Ask grounded questions over PDFs, notes, tables, and code with "
            "local RAG on Ollama, then inspect the source passages behind each answer."
        ),
    },
    "ru": {
        "html_lang": "ru",
        "og_locale": "ru_RU",
        "title": "Локальный ИИ-поиск по документам - LocalRAG",
        "description": (
            "Задавайте вопросы по PDF, заметкам, таблицам и коду через локальный "
            "RAG на Ollama. Проверяйте ответы по найденным фрагментам источников."
        ),
    },
    "nl": {
        "html_lang": "nl",
        "og_locale": "nl_NL",
        "title": "Lokale AI-zoekfunctie voor prive documenten - LocalRAG",
        "description": (
            "Stel vragen over PDF's, notities, tabellen en code met lokale RAG op "
            "Ollama en controleer antwoorden aan de hand van gevonden bronfragmenten."
        ),
    },
    "zh": {
        "html_lang": "zh-CN",
        "og_locale": "zh_CN",
        "title": "本地私有文档 AI 搜索 - LocalRAG",
        "description": (
            "用基于 Ollama 的本地 RAG 询问 PDF、笔记、表格和代码，并查看支撑答案的来源片段。"
        ),
    },
    "he": {
        "html_lang": "he",
        "og_locale": "he_IL",
        "title": "חיפוש AI מקומי במסמכים פרטיים - LocalRAG",
        "description": (
            "שאלו שאלות על PDF, הערות, טבלאות וקוד באמצעות RAG מקומי עם Ollama, "
            "ובדקו את קטעי המקור שעליהם מבוססת התשובה."
        ),
    },
}

SEO_APP_CLAIM_STATUSES = {
    "local_first_document_workflow": "implemented",
    "source_provenance_where_available": "implemented",
    "supported_formats": "implemented",
    "multilingual_ui": "implemented",
    "separate_answer_language": "implemented",
    "ollama_model_control": "implemented",
    "retrieval_quality_checks": "implemented",
    "ocr_heavy_pdf_quality": "implemented_with_limitation",
}

SEO_APP_FEATURE_LIST = [
    "Local folder indexing for PDF, DOCX, TXT, Markdown, HTML, JSON, CSV, YAML, and code files",
    "Ollama-backed answer generation with FAISS retrieval",
    "Retrieved source context with file path, page, and line metadata where available",
    "Multilingual interface in English, Russian, Dutch, Chinese, and Hebrew",
    "Separate answer-language control and response roles",
    "Release checks and evaluation scripts for retrieval quality",
]


def _strip_query_and_fragment(raw_url: str) -> str:
    parsed = urlsplit(raw_url)
    return urlunsplit((parsed.scheme, parsed.netloc, parsed.path or "/", "", ""))


def _absolute_url(path_or_url: str, base_url: str | None = None) -> str:
    value = str(path_or_url or "").strip()
    if value.startswith(("http://", "https://")):
        return _strip_query_and_fragment(value)
    base = (base_url or SEO_PUBLIC_BASE_URL).rstrip("/")
    path = value if value.startswith("/") else f"/{value}"
    return _strip_query_and_fragment(f"{base}{path}")


def is_seo_indexing_enabled() -> bool:
    return bool(SEO_INDEX_APP)


def get_seo_base_url() -> str:
    return SEO_PUBLIC_BASE_URL.rstrip("/") or "https://localrag.dev"


def build_seo_context(request: Request, lang: str, route: str = "/") -> dict[str, Any]:
    locale = normalize_lang(lang)
    locale_meta = SEO_LOCALE_META.get(locale, SEO_LOCALE_META[DEFAULT_LANG])
    canonical_url = _absolute_url(route, get_seo_base_url())
    open_graph_image = _absolute_url(static_url("logo.png"), get_seo_base_url())
    robots = "index,follow" if is_seo_indexing_enabled() else "noindex,follow"
    app_meta = get_app_meta()
    schema = {
        "@context": "https://schema.org",
        "@type": "SoftwareApplication",
        "name": APP_NAME,
        "url": canonical_url,
        "description": locale_meta["description"],
        "applicationCategory": "DeveloperApplication",
        "softwareVersion": app_meta["version"],
        "operatingSystem": "Windows, Linux",
        "inLanguage": locale_meta["html_lang"],
        "image": open_graph_image,
        "sameAs": [app_meta["github_url"]],
        "featureList": SEO_APP_FEATURE_LIST,
    }
    return {
        "locale": locale,
        "html_lang": locale_meta["html_lang"],
        "dir": "rtl" if locale == "he" else "ltr",
        "route": route,
        "canonical_url": canonical_url,
        "alternate_urls": [],
        "robots": robots,
        "title": locale_meta["title"],
        "description": locale_meta["description"],
        "open_graph_type": "website",
        "open_graph_title": locale_meta["title"],
        "open_graph_description": locale_meta["description"],
        "open_graph_url": canonical_url,
        "open_graph_locale": locale_meta["og_locale"],
        "open_graph_image": open_graph_image,
        "twitter_card": "summary",
        "schema": schema,
        "claim_statuses": SEO_APP_CLAIM_STATUSES,
        "last_verified_at": SEO_LAST_VERIFIED_AT,
    }


def build_robots_txt() -> str:
    if not is_seo_indexing_enabled():
        return "\n".join(
            [
                "User-agent: *",
                "Disallow: /",
                "",
                (
                    "# LocalRAG serves an interactive app UI; indexing is disabled by "
                    "default. Set SEO_INDEX_APP=1 only for an intentionally public surface."
                ),
                "",
            ]
        )
    return "\n".join(
        [
            "User-agent: *",
            "Allow: /",
            "Disallow: /api/",
            "Disallow: /docs",
            "Disallow: /redoc",
            f"Sitemap: {_absolute_url('/sitemap.xml', get_seo_base_url())}",
            "",
        ]
    )


def build_sitemap_xml(request: Request) -> str:
    url_entries: list[str] = []
    if is_seo_indexing_enabled():
        canonical_url = _absolute_url("/", get_seo_base_url())
        loc = html.escape(canonical_url, quote=True)
        lastmod = html.escape(SEO_LAST_VERIFIED_AT, quote=True)
        url_entries.append(
            "  <url>\n"
            f"    <loc>{loc}</loc>\n"
            f"    <lastmod>{lastmod}</lastmod>\n"
            "    <changefreq>weekly</changefreq>\n"
            "    <priority>0.6</priority>\n"
            "  </url>"
        )
    body = "\n".join(url_entries)
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
        f"{body}\n"
        "</urlset>\n"
    )


def resolve_answer_language(raw_answer_language: str | None, ui_lang: str) -> str:
    value = (raw_answer_language or "").strip().lower()
    if value in {"", "interface", "ui", "default"}:
        return normalize_lang(ui_lang)
    return normalize_lang(value)


def resolve_role_style_for_request(
    raw_style: Any,
    custom_role: dict[str, str] | None = None,
) -> str:
    value = str(raw_style or "").strip().lower()
    if value in ROLE_STYLE_PRESETS:
        return value
    if custom_role:
        fallback = normalize_custom_role_style(custom_role.get("default_style"))
        if fallback:
            return fallback
    return DEFAULT_ROLE_STYLE


def resolve_answer_language_for_request(
    raw_answer_language: Any,
    ui_lang: str,
    custom_role: dict[str, str] | None = None,
) -> str:
    value = str(raw_answer_language or "").strip().lower()
    if value and value not in {"interface", "ui", "default", "inherit"}:
        return normalize_lang(value)
    if custom_role:
        role_setting = normalize_answer_language_setting(custom_role.get("answer_language"))
        if role_setting != DEFAULT_ANSWER_LANGUAGE_SETTING:
            return normalize_lang(role_setting)
    return normalize_lang(ui_lang)


def resolve_model_for_request(
    raw_model: Any,
    available_models: list[str],
    custom_role: dict[str, str] | None = None,
) -> str:
    model = normalize_model_name(raw_model)
    if model and model in available_models:
        return model
    if custom_role:
        role_model = normalize_model_name(custom_role.get("default_model"))
        if role_model and role_model in available_models:
            return role_model
    default_model = get_default_model(available_models)
    if default_model in available_models:
        return default_model
    return available_models[0] if available_models else ""


def normalize_model_name(raw_value: Any) -> str:
    value = str(raw_value or "").strip()
    if not value:
        return ""
    if not MODEL_NAME_PATTERN.match(value):
        return ""
    return value


def get_role_image_values() -> set[str]:
    return {
        str(item.get("value") or "").strip()
        for item in ROLE_IMAGE_LIBRARY
        if str(item.get("value") or "").strip()
    }


def normalize_custom_role_style(raw_value: Any) -> str:
    value = str(raw_value or "").strip().lower()
    if value in {"", "inherit"}:
        return ""
    if value in ROLE_STYLE_PRESETS:
        return value
    return ""


def normalize_custom_role_profile(raw_role: Any) -> dict[str, str] | None:
    if not isinstance(raw_role, dict):
        return None
    role_id = normalize_role_id(raw_role.get("id"))
    if role_id in ROLE_PRESETS:
        return None
    if not role_id.startswith("custom-"):
        return None
    name = trim_role_label(raw_role.get("name") or raw_role.get("label") or "").strip()
    prompt = str(raw_role.get("prompt") or "").strip()
    if not name or not prompt:
        return None
    image = str(raw_role.get("image") or "").strip()
    if image not in get_role_image_values():
        image = ROLE_IMAGE_LIBRARY[0]["value"] if ROLE_IMAGE_LIBRARY else ""
    return {
        "id": role_id,
        "name": name,
        "description": str(raw_role.get("description") or "").strip(),
        "prompt": prompt,
        "image": image,
        "answer_language": normalize_answer_language_setting(
            raw_role.get("answerLanguage") or raw_role.get("answer_language") or "interface"
        ),
        "default_model": normalize_model_name(
            raw_role.get("defaultModel") or raw_role.get("default_model") or ""
        ),
        "default_style": normalize_custom_role_style(
            raw_role.get("defaultStyle") or raw_role.get("default_style") or ""
        ),
    }


def normalize_custom_roles_payload(raw_roles: Any) -> list[dict[str, str]]:
    source = raw_roles if isinstance(raw_roles, list) else []
    normalized: list[dict[str, str]] = []
    used_ids: set[str] = set()
    for raw_role in source:
        role = normalize_custom_role_profile(raw_role)
        if not role:
            continue
        role_id = role["id"]
        if role_id in used_ids:
            continue
        used_ids.add(role_id)
        normalized.append(role)
    return normalized


def get_default_server_profile() -> dict[str, Any]:
    return {"custom_roles": []}


def load_server_profile() -> dict[str, Any]:
    with _server_profile_lock:
        if not SERVER_PROFILE_FILE.exists():
            return get_default_server_profile()
        try:
            payload = json.loads(SERVER_PROFILE_FILE.read_text(encoding="utf-8"))
        except Exception:
            logging.warning("Failed to read server profile")
            return get_default_server_profile()
        if not isinstance(payload, dict):
            return get_default_server_profile()
        return {
            "custom_roles": normalize_custom_roles_payload(payload.get("custom_roles")),
        }


def _validate_profile_roles(raw_roles: Any) -> list[dict[str, str]]:
    # Keep tolerant reads of older profiles, but never silently drop part of a replacement.
    if not isinstance(raw_roles, list):
        raise ValueError("Missing role list")
    text_fields = {
        "id", "name", "label", "description", "prompt", "image",
        "answerLanguage", "answer_language", "defaultModel", "default_model",
        "defaultStyle", "default_style",
    }
    for role in raw_roles:
        if not isinstance(role, dict) or any(
            not isinstance(role[key], str) for key in text_fields.intersection(role)
        ):
            raise ValueError("Invalid role field")
        for camel, snake in (("answerLanguage", "answer_language"), ("defaultModel", "default_model"),
                             ("defaultStyle", "default_style")):
            if camel in role and snake in role and role[camel] != role[snake]:
                raise ValueError("Conflicting role settings")
        language = role.get("answerLanguage", role.get("answer_language", "")).strip().lower()
        style = role.get("defaultStyle", role.get("default_style", "")).strip().lower()
        model = role.get("defaultModel", role.get("default_model", "")).strip()
        if (language not in {"", "inherit", "interface", "ui", "default", *LANGS}
                or (style not in {"", "inherit"} and style not in ROLE_STYLE_PRESETS)
                or (model and not normalize_model_name(model))):
            raise ValueError("Invalid role setting")
    normalized = normalize_custom_roles_payload(raw_roles)
    if len(normalized) != len(raw_roles):
        raise ValueError("Incomplete or duplicate role")
    return normalized


def save_server_profile(profile: dict[str, Any]) -> dict[str, Any]:
    normalized = {"custom_roles": _validate_profile_roles(profile.get("custom_roles"))}
    content = (json.dumps(normalized, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    with _server_profile_lock:
        # Docker links the application path to the persistent profile volume.
        destination = SERVER_PROFILE_FILE.resolve()
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(dir=destination.parent, prefix=".server-profile-", delete=False) as file:
                temporary = Path(file.name)
                file.write(content)
                file.flush()
                os.fsync(file.fileno())
            os.replace(temporary, destination)
            temporary = None
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
    return normalized


def get_server_profile() -> dict[str, Any]:
    return load_server_profile()


def get_server_custom_roles() -> list[dict[str, str]]:
    return list(get_server_profile().get("custom_roles") or [])


def get_server_custom_role(role_id: str | None) -> dict[str, str] | None:
    normalized_role = normalize_role_id(role_id)
    for role in get_server_custom_roles():
        if role.get("id") == normalized_role:
            return dict(role)
    return None


def set_server_custom_roles(raw_roles: Any) -> list[dict[str, str]]:
    profile = save_server_profile({"custom_roles": raw_roles})
    return list(profile.get("custom_roles") or [])


def translate_model_manager_message(message_key: str, t_local, **params: Any) -> str:
    mapping = {
        "invalid_model_name": "models_invalid_name",
        "pull_busy": "models_pull_busy",
        "pull_started": "models_pull_started",
        "model_deleted": "models_delete_success",
    }
    translation_key = mapping.get(message_key)
    if translation_key:
        try:
            return t_local(translation_key).format(**params)
        except Exception:
            return t_local(translation_key)
    raw_text = str(message_key or "").strip()
    if not raw_text:
        return t_local("models_unavailable")
    if "pull model manifest: file does not exist" in raw_text:
        try:
            return t_local("models_not_found_in_ollama").format(**params)
        except Exception:
            return t_local("models_not_found_in_ollama")
    if raw_text.startswith(t_local("error_prefix")):
        return raw_text
    return f"{t_local('error_prefix')}{raw_text}"


def get_pull_status_label(
    status: str,
    t_local,
    error: str = "",
    *,
    model: str = "",
) -> str:
    normalized = str(status or "idle").strip().lower()
    mapping = {
        "idle": "models_pull_status_idle",
        "starting": "models_pull_status_starting",
        "pulling": "models_pull_status_pulling",
        "success": "models_pull_status_success",
        "completed": "models_pull_status_success",
        "error": "models_pull_status_error",
    }
    key = mapping.get(normalized, "models_pull_status_pulling")
    template = t_local(key)
    if normalized == "error" and "pull model manifest: file does not exist" in str(error or ""):
        try:
            return t_local("models_not_found_in_ollama").format(model=model or "-")
        except Exception:
            return t_local("models_not_found_in_ollama")
    if "{error}" in template:
        return template.format(error=error or "-")
    return template


def get_language_label_key(lang: str) -> str:
    return {
        "en": "language_en",
        "ru": "language_ru",
        "nl": "language_nl",
        "zh": "language_zh",
        "he": "language_he",
    }.get(normalize_lang(lang), "language_en")


def get_language_labels(t_local) -> dict[str, str]:
    labels = {"interface": t_local("answer_language_interface")}
    for lang in LANGS:
        labels[lang] = t_local(get_language_label_key(lang))
    return labels


def format_role_image_label(value: str) -> str:
    return value.replace("_", " ").replace("-", " ").title()


def get_role_image_catalog(t_local) -> dict[str, dict[str, Any]]:
    shared_options: list[dict[str, str]] = []
    for item in ROLE_IMAGE_LIBRARY:
        value = str(item.get("value") or "").strip()
        if not value:
            continue
        shared_options.append(
            {
                "value": value,
                "label": format_role_image_label(value),
                "src": static_url(str(item.get("path") or "")),
            }
        )

    options_by_value = {option["value"]: option for option in shared_options}
    catalog: dict[str, dict[str, Any]] = {}
    for role in ROLE_PRESETS:
        default_value = ROLE_IMAGE_DEFAULTS.get(role, "")
        default_src = options_by_value.get(default_value, {}).get("src", "")
        if not default_src and shared_options:
            default_value = shared_options[0]["value"]
            default_src = shared_options[0]["src"]
        catalog[role] = {
            "default": default_value,
            "default_src": default_src,
            "options": list(shared_options),
        }
    catalog["_shared"] = {
        "default": shared_options[0]["value"] if shared_options else "",
        "default_src": shared_options[0]["src"] if shared_options else "",
        "options": list(shared_options),
    }
    return catalog


def get_default_role_definitions(t_local) -> list[dict[str, str]]:
    catalog = get_role_image_catalog(t_local)
    definitions: list[dict[str, str]] = []
    for role_id, preset in ROLE_PRESETS.items():
        role_catalog = catalog.get(role_id, {})
        definitions.append(
            {
                "id": role_id,
                "label": t_local(preset["label_key"]),
                "description": t_local(f"{preset['label_key']}_desc"),
                "image": str(role_catalog.get("default") or ""),
                "image_src": str(role_catalog.get("default_src") or ""),
                "builtin": "1",
            }
        )
    return definitions


def get_recommended_models(t_local) -> list[dict[str, Any]]:
    if model_apis["answer"]:
        return []
    models: list[dict[str, Any]] = []
    for item in RECOMMENDED_MODEL_CATALOG:
        status = str(item.get("status") or "stable")
        language_note_key = str(item.get("language_note_key") or "")
        models.append(
            {
                "name": item["name"],
                "summary": t_local(item["summary_key"]),
                "profile": t_local(str(item.get("profile_key") or "")),
                "download_size": item.get("download_size", ""),
                "context_window": item.get("context_window", ""),
                "status": status,
                "status_label": t_local(f"models_status_{status}"),
                "language_note": t_local(language_note_key) if language_note_key else "",
            }
        )
    return models


def get_model_manager_i18n(t_local) -> dict[str, str]:
    keys = [
        "settings_model_manager",
        "settings_model_manager_hint",
        "models_installed",
        "models_recommended",
        "models_manual_add",
        "models_manual_placeholder",
        "models_pull_button",
        "models_delete_button",
        "models_use_default",
        "models_default_badge",
        "models_default_active",
        "models_installed_badge",
        "models_recommended_for_language",
        "models_refresh",
        "models_invalid_name",
        "models_unavailable",
        "models_no_installed",
        "models_no_recommended",
        "models_size",
        "models_family",
        "models_params",
        "models_quantization",
        "models_added",
        "models_status",
        "models_pull_active",
        "models_pull_completed",
        "models_delete_confirm",
        "models_manual_hint",
        "models_not_found_in_ollama",
    ]
    return {key: t_local(key) for key in keys}


def get_settings_i18n(t_local) -> dict[str, str]:
    keys = [
        "docs_browser_search_placeholder",
        "settings_embedding_model",
        "settings_embedding_model_hint",
        "settings_embedding_model_custom",
        "settings_embedding_model_custom_placeholder",
        "settings_embedding_model_updated",
        "settings_embedding_model_invalid",
        "settings_embedding_model_selected",
        "settings_embedding_runtime",
        "settings_embedding_model_manager_hint",
        "embedding_models_available",
        "embedding_models_recommended",
        "embedding_models_no_available",
        "embedding_models_no_recommended",
        "embedding_models_cached_badge",
        "embedding_models_current_badge",
        "embedding_models_local_path_badge",
        "embedding_models_license_ack_badge",
        "embedding_models_use_button",
        "embedding_models_prepare_button",
        "embedding_models_prepare_started",
        "embedding_models_prepare_busy",
        "embedding_models_prepare_status_idle",
        "embedding_models_prepare_status_starting",
        "embedding_models_prepare_status_loading",
        "embedding_models_prepare_status_success",
        "embedding_models_prepare_status_error",
        "embedding_models_invalid_name",
        "embedding_model_catalog_e5_large",
        "embedding_model_catalog_bge_m3",
        "embedding_model_catalog_gte_multilingual_base",
        "settings_tabs_label",
        "settings_tab_general",
        "settings_tab_models",
        "settings_tab_roles",
        "settings_custom_roles",
        "settings_custom_roles_hint",
        "settings_custom_roles_empty",
        "settings_custom_roles_name",
        "settings_custom_roles_description",
        "settings_custom_roles_prompt",
        "settings_custom_roles_image",
        "settings_custom_roles_answer_language",
        "settings_custom_roles_default_model",
        "settings_custom_roles_default_model_inherit",
        "settings_custom_roles_default_style",
        "settings_custom_roles_default_style_inherit",
        "settings_custom_roles_save",
        "settings_custom_roles_update",
        "settings_custom_roles_clear",
        "settings_custom_roles_export",
        "settings_custom_roles_import",
        "settings_custom_roles_reset",
        "settings_custom_roles_edit",
        "settings_custom_roles_delete",
        "settings_custom_roles_name_placeholder",
        "settings_custom_roles_description_placeholder",
        "settings_custom_roles_prompt_placeholder",
        "settings_custom_roles_saved",
        "settings_custom_roles_deleted",
        "settings_custom_roles_delete_confirm",
        "settings_custom_roles_name_required",
        "settings_custom_roles_prompt_required",
        "settings_custom_roles_import_invalid",
        "settings_custom_roles_import_success",
        "settings_custom_roles_reset_confirm",
        "settings_custom_roles_reset_done",
        "style_concise",
        "style_balanced",
        "style_detailed",
    ]
    return {key: t_local(key) for key in keys}


def get_model_pull_state() -> dict[str, Any]:
    with _model_pull_lock:
        return dict(_model_pull_state)


def update_model_pull_state(**changes: Any) -> dict[str, Any]:
    with _model_pull_lock:
        _model_pull_state.update(changes)
        return dict(_model_pull_state)


def reset_model_pull_state() -> dict[str, Any]:
    return update_model_pull_state(
        active=False,
        model="",
        status="idle",
        completed=None,
        total=None,
        error="",
        started_at=None,
        finished_at=None,
    )


def get_embedding_model_pull_state() -> dict[str, Any]:
    with _embedding_model_pull_lock:
        return dict(_embedding_model_pull_state)


def update_embedding_model_pull_state(**changes: Any) -> dict[str, Any]:
    with _embedding_model_pull_lock:
        _embedding_model_pull_state.update(changes)
        return dict(_embedding_model_pull_state)


def reset_embedding_model_pull_state() -> dict[str, Any]:
    return update_embedding_model_pull_state(
        active=False,
        model="",
        status="idle",
        error="",
        started_at=None,
        finished_at=None,
    )


def fetch_ollama_model_inventory() -> list[dict[str, Any]]:
    inventory = []
    for raw_item in fetch_model_inventory():
        if model_apis["answer"]:
            inventory.append({"name": raw_item["name"], "source": "api"})
            continue
        details = raw_item.get("details")
        if not isinstance(details, dict):
            details = {}
        inventory.append(
            {
                "name": raw_item["name"],
                "size": raw_item.get("size"),
                "modified_at": raw_item.get("modified_at"),
                "digest": raw_item.get("digest"),
                "details": {
                    "family": details.get("family"),
                    "families": details.get("families"),
                    "parameter_size": details.get("parameter_size"),
                    "quantization_level": details.get("quantization_level"),
                    "format": details.get("format"),
                },
            }
        )
    return inventory


def get_recommended_embedding_models(t_local) -> list[dict[str, Any]]:
    if model_apis["embedding"]:
        return []
    models: list[dict[str, Any]] = []
    for item in RECOMMENDED_EMBEDDING_MODEL_CATALOG:
        name = str(item.get("name") or "").strip()
        if not name:
            continue
        models.append(
            {
                "name": name,
                "summary": t_local(str(item.get("summary_key") or "")),
                "available": is_embedding_model_available_locally(name),
                "parameters": item.get("parameters", ""),
                "context_window": item.get("context_window", ""),
                "status": item.get("status", "stable"),
                "status_label": t_local(
                    f"models_status_{item.get('status', 'stable')}"
                ),
                "license_ack_required": bool(item.get("license_ack_required", False)),
            }
        )
    return models


def build_model_manager_payload(t_local) -> dict[str, Any]:
    try:
        installed = fetch_ollama_model_inventory()
        installed_names = [item["name"] for item in installed]
        pull_state = get_model_pull_state()
        pull_state["label"] = get_pull_status_label(
            str(pull_state.get("status") or ""),
            t_local,
            str(pull_state.get("error") or ""),
            model=str(pull_state.get("model") or ""),
        )
        payload = {
            "ok": True,
            "installed": installed,
            "default_model": get_default_model(installed_names),
            "recommended": get_recommended_models(t_local),
            "pull": pull_state,
        }
    except Exception as exc:  # noqa: BLE001
        logging.error("Failed to build model manager payload (%s)", type(exc).__name__)
        pull_state = get_model_pull_state()
        pull_state["label"] = get_pull_status_label(
            str(pull_state.get("status") or ""),
            t_local,
            str(pull_state.get("error") or ""),
            model=str(pull_state.get("model") or ""),
        )
        payload = {
            "ok": False,
            "installed": [],
            "default_model": "",
            "recommended": get_recommended_models(t_local),
            "pull": pull_state,
            "message": f"{t_local('error_prefix')}{t_local('models_unavailable')}",
        }
    return payload


def translate_embedding_model_manager_message(
    message_key: str, t_local, **params: Any
) -> str:
    mapping = {
        "invalid_embedding_model_name": "embedding_models_invalid_name",
        "prepare_busy": "embedding_models_prepare_busy",
        "prepare_started": "embedding_models_prepare_started",
    }
    translation_key = mapping.get(message_key)
    if translation_key:
        try:
            return t_local(translation_key).format(**params)
        except Exception:
            return t_local(translation_key)
    raw_text = str(message_key or "").strip()
    if not raw_text:
        return t_local("embedding_models_invalid_name")
    if raw_text.startswith(t_local("error_prefix")):
        return raw_text
    return f"{t_local('error_prefix')}{raw_text}"


def get_embedding_pull_status_label(status: str, t_local, error: str = "") -> str:
    normalized = str(status or "idle").strip().lower()
    mapping = {
        "idle": "embedding_models_prepare_status_idle",
        "starting": "embedding_models_prepare_status_starting",
        "loading": "embedding_models_prepare_status_loading",
        "success": "embedding_models_prepare_status_success",
        "completed": "embedding_models_prepare_status_success",
        "error": "embedding_models_prepare_status_error",
    }
    key = mapping.get(normalized, "embedding_models_prepare_status_loading")
    template = t_local(key)
    if "{error}" in template:
        return template.format(error=error or "-")
    return template


def build_embedding_model_manager_payload(t_local) -> dict[str, Any]:
    pull_state = get_embedding_model_pull_state()
    pull_state["label"] = get_embedding_pull_status_label(
        str(pull_state.get("status") or ""),
        t_local,
        str(pull_state.get("error") or ""),
    )
    current_model = get_embedding_model_name()
    available_models = list_available_embedding_models()
    return {
        "ok": True,
        "current_model": current_model,
        "default_model": get_default_embedding_model_name(),
        "available": available_models,
        "recommended": get_recommended_embedding_models(t_local),
        "pull": pull_state,
        "runtime": get_embedding_runtime_info(),
    }


def _reserve_model_pull(model_name: str) -> str | None:
    with _model_pull_lock:
        if _model_pull_state.get("active"):
            return str(_model_pull_state.get("model") or "")
        _model_pull_state.update(
            active=True, model=model_name, status="starting", completed=None, total=None,
            error="", started_at=utc_now_iso(), finished_at=None,
        )
    return None


def _transfer_model(model_name: str, correlation_id: str) -> None:
    started = time.perf_counter()
    error_type = ""
    try:
        headers = {CORRELATION_ID_HEADER: correlation_id} if correlation_id else None
        for event in model_backend.pull(model_name, headers=headers):
            update_model_pull_state(
                status=event["status"], completed=event.get("completed"), total=event.get("total"),
            )
    except BaseException as exc:
        error_type = type(exc).__name__
        raise
    finally:
        record_ollama_request(
            "/api/pull", "failure" if error_type else "success", time.perf_counter() - started,
            model_name=model_name, correlation_id=correlation_id, error_type=error_type,
        )


def _pull_model_worker(
    model_name: str, correlation_id: str | None = None, *, confirm=None, reserved=False,
) -> bool:
    # Web reserves before starting its thread. API v1 runs in its managed
    # worker and retains the reservation through the catalogue check.
    if not reserved and _reserve_model_pull(model_name) is not None:
        return False
    correlation_id = correlation_id or get_current_correlation_id()
    token = CURRENT_CORRELATION_ID.set(correlation_id)
    started = time.perf_counter()
    error_type = ""
    diagnostic = ""
    try:
        _transfer_model(model_name, correlation_id)
        if confirm is not None:
            confirm()
        return True
    except BaseException as exc:
        error_type = type(exc).__name__
        if not isinstance(exc, Exception):
            raise
        logging.error("Model pull failed (%s)", error_type)
        diagnostic = str(exc) if str(exc) == "pull model manifest: file does not exist" else "Model pull failed."
        if isinstance(exc, ServiceError):
            # Preserve the non-retryable outcome of an unconfirmed write.
            raise
        return False
    finally:
        CURRENT_CORRELATION_ID.reset(token)
        update_model_pull_state(
            active=False, status="error" if error_type else "success",
            error=diagnostic, finished_at=utc_now_iso(),
        )
        if error_type:
            METRICS.inc_counter(
                "localrag_model_pull_failures_total", base_metric_labels({"model_name": model_name}),
            )
        log_structured_event(
            "model_pull_completed", "model", "failure" if error_type else "success",
            severity="error" if error_type else "info",
            message="Ollama model pull failed" if error_type else "Ollama model pull completed",
            correlation_id=correlation_id, job_id=current_job_id.get(), model_name=model_name,
            duration_ms=int((time.perf_counter() - started) * 1000), error_type=error_type,
        )


def start_model_pull(
    model_name: str,
    correlation_id: str | None = None,
) -> dict[str, Any]:
    normalized = normalize_model_name(model_name)
    if not normalized:
        return {"ok": False, "message": "invalid_model_name"}
    busy = _reserve_model_pull(normalized)
    if busy is not None:
        return {"ok": False, "message": "pull_busy", "model": busy}
    try:
        threading.Thread(
            target=_pull_model_worker,
            args=(normalized, correlation_id or get_current_correlation_id()),
            kwargs={"reserved": True},
            daemon=True,
        ).start()
    except BaseException:
        update_model_pull_state(active=False, status="error", error="Model pull failed.", finished_at=utc_now_iso())
        raise
    return {"ok": True, "message": "pull_started", "model": normalized}


def _prepare_embedding_model_worker(
    model_name: str,
    correlation_id: str | None = None,
) -> None:
    resolved_correlation_id = correlation_id or get_current_correlation_id()
    token = CURRENT_CORRELATION_ID.set(resolved_correlation_id)
    started = time.perf_counter()
    try:
        update_embedding_model_pull_state(
            active=True,
            model=model_name,
            status="loading",
            error="",
        )
        prepare_embedding_model_artifact(model_name)
        update_embedding_model_pull_state(
            active=False,
            model=model_name,
            status="success",
            error="",
            finished_at=datetime.now(timezone.utc).isoformat(),
        )
        log_structured_event(
            "embedding_model_prepare_completed",
            "model",
            "success",
            severity="info",
            message="Embedding model preparation completed",
            correlation_id=resolved_correlation_id,
            embedding_model=model_name,
            duration_ms=int((time.perf_counter() - started) * 1000),
        )
    except Exception as exc:  # noqa: BLE001
        logging.error("Embedding model prepare failed for %s: %s", model_name, exc)
        update_embedding_model_pull_state(
            active=False,
            model=model_name,
            status="error",
            error=str(exc),
            finished_at=datetime.now(timezone.utc).isoformat(),
        )
        METRICS.inc_counter(
            "localrag_embedding_prepare_failures_total",
            base_metric_labels({"embedding_model": model_name}),
        )
        log_structured_event(
            "embedding_model_prepare_completed",
            "model",
            "failure",
            severity="error",
            message="Embedding model preparation failed",
            correlation_id=resolved_correlation_id,
            embedding_model=model_name,
            duration_ms=int((time.perf_counter() - started) * 1000),
            error_type=type(exc).__name__,
        )
    finally:
        CURRENT_CORRELATION_ID.reset(token)


def start_embedding_model_pull(
    model_name: str,
    correlation_id: str | None = None,
) -> dict[str, Any]:
    normalized = normalize_embedding_model_name(model_name)
    if not normalized:
        return {"ok": False, "message": "invalid_embedding_model_name"}
    with _embedding_model_pull_lock:
        if _embedding_model_pull_state.get("active"):
            current_model = str(_embedding_model_pull_state.get("model") or "")
            return {
                "ok": False,
                "message": "prepare_busy",
                "model": current_model,
            }
        _embedding_model_pull_state.update(
            {
                "active": True,
                "model": normalized,
                "status": "starting",
                "error": "",
                "started_at": datetime.now(timezone.utc).isoformat(),
                "finished_at": None,
            }
        )
    threading.Thread(
        target=_prepare_embedding_model_worker,
        args=(normalized, correlation_id or get_current_correlation_id()),
        daemon=True,
    ).start()
    return {"ok": True, "message": "prepare_started", "model": normalized}


def call_pull_starter_with_correlation(
    starter,
    model_name: str,
    correlation_id: str,
) -> dict[str, Any]:
    try:
        parameters = inspect.signature(starter).parameters.values()
    except (TypeError, ValueError):
        return starter(model_name, correlation_id=correlation_id)

    supports_correlation = any(
        parameter.kind is inspect.Parameter.VAR_KEYWORD
        or parameter.name == "correlation_id"
        for parameter in parameters
    )
    if supports_correlation:
        return starter(model_name, correlation_id=correlation_id)
    return starter(model_name)


def delete_ollama_model(model_name: str) -> dict[str, Any]:
    normalized = normalize_model_name(model_name)
    if not normalized:
        return {"ok": False, "message": "invalid_model_name"}
    pull_state = get_model_pull_state()
    if pull_state.get("active"):
        return {"ok": False, "message": "pull_busy", "model": pull_state.get("model")}
    started = time.perf_counter()
    outcome = "failure"
    error_type = ""
    try:
        correlation_id = get_current_correlation_id()
        headers = {CORRELATION_ID_HEADER: correlation_id} if correlation_id else None
        model_backend.delete(normalized, headers=headers)
    except Exception as exc:  # noqa: BLE001
        error_type = type(exc).__name__
        logging.error("Failed to delete model (%s)", error_type)
        record_ollama_request(
            "/api/delete",
            outcome,
            time.perf_counter() - started,
            model_name=normalized,
            error_type=error_type,
        )
        return {"ok": False, "message": "Model deletion failed."}
    outcome = "success"
    record_ollama_request(
        "/api/delete",
        outcome,
        time.perf_counter() - started,
        model_name=normalized,
    )
    return {"ok": True, "message": "model_deleted", "model": normalized}


def get_prompt_library_lang(lang: str) -> str:
    normalized = normalize_lang(lang)
    if normalized == "ru":
        return "ru"
    return "en"


def get_role_prompt_defaults(lang: str) -> dict[str, str]:
    prompt_lang = get_prompt_library_lang(lang)
    return {role: "\n".join(parts) for role, parts in ROLE_PROMPT_PARTS[prompt_lang].items()}


def get_all_role_prompt_defaults() -> dict[str, dict[str, str]]:
    return {lang: get_role_prompt_defaults(lang) for lang in LANGS}


def build_role_prompt(
    lang: str,
    role: str,
    role_style: str,
    custom_role_prompt: str | None = None,
) -> str:
    normalized_lang = normalize_lang(lang)
    role_value = normalize_role(role)
    style_value = normalize_role_style(role_style)
    prompt_lang = get_prompt_library_lang(normalized_lang)
    description, layout = ROLE_PROMPT_PARTS[prompt_lang][role_value]
    default_prompt = f"{description}\n{layout}"
    role_prompt_text = (custom_role_prompt or "").strip() or default_prompt
    # The Web form also sends the unedited default as a custom prompt.
    if (style_value == "concise" and normalize_role_id(role) in ROLE_PRESETS
            and role_prompt_text.replace("\r\n", "\n") == default_prompt):
        role_prompt_text = description
    base_rule = PROMPT_LANGUAGE_RULES.get(
        normalized_lang, PROMPT_LANGUAGE_RULES[DEFAULT_LANG]
    )
    context_rule = {
        "ru": (
            "\u0418\u0441\u043f\u043e\u043b\u044c\u0437\u0443\u0439 \u0442\u043e\u043b\u044c\u043a\u043e \u043f\u0440\u0435\u0434\u043e\u0441\u0442\u0430\u0432\u043b\u0435\u043d\u043d\u044b\u0439 \u043a\u043e\u043d\u0442\u0435\u043a\u0441\u0442. \u0415\u0441\u043b\u0438 \u043e\u0442\u0432\u0435\u0442\u0430 \u0432 \u043a\u043e\u043d\u0442\u0435\u043a\u0441\u0442\u0435 \u043d\u0435\u0442, "
            "\u0441\u043a\u0430\u0436\u0438 \u043e\u0431 \u044d\u0442\u043e\u043c \u043f\u0440\u044f\u043c\u043e \u0438 \u043d\u0435 \u0434\u043e\u0434\u0443\u043c\u044b\u0432\u0430\u0439."
        ),
        "en": (
            "Use only the provided context. If the answer is not present in the "
            "context, say so clearly."
        ),
    }[prompt_lang]
    return "\n\n".join(
        [
            base_rule,
            context_rule,
            role_prompt_text,
            STYLE_PROMPT_LIBRARY[prompt_lang][style_value],
        ]
    )


def parse_debug_mode(raw_value: str | None) -> bool:
    value = (raw_value or "").strip().lower()
    return value in {"1", "true", "yes", "on"}


def normalize_history_limit(raw_value: str | int | None) -> int:
    try:
        value = int(raw_value) if raw_value is not None else DEFAULT_HISTORY_LIMIT
    except Exception:
        value = DEFAULT_HISTORY_LIMIT
    return max(1, min(HISTORY_MAX_ITEMS, value))


def ensure_session_id(raw_session_id: str | None) -> str:
    session_id = (raw_session_id or "").strip()
    return session_id or uuid.uuid4().hex


def trim_history_text(value: str) -> str:
    text = str(value or "").strip()
    if len(text) <= HISTORY_TEXT_LIMIT:
        return text
    return text[: HISTORY_TEXT_LIMIT - 3] + "..."


def append_history_entry(
    session_id: str | None,
    *,
    question: str,
    answer: str,
    status: str,
    model: str,
    top_k: int | None,
    role: str,
    role_label: str = "",
    role_style: str,
) -> None:
    if session_id is None:
        return
    role_value = normalize_role_id(role)
    role_style_value = normalize_role_style(role_style)
    entry = {
        "timestamp": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC"),
        "question": trim_history_text(question),
        "answer": trim_history_text(answer),
        "status": status,
        "model": trim_history_text(model),
        "top_k": top_k,
        "role": role_value,
        "role_label": trim_role_label(role_label),
        "role_style": role_style_value,
    }
    with _history_lock:
        history = _history_store.get(session_id)
        if history is None:
            history = deque(maxlen=HISTORY_MAX_ITEMS)
            _history_store[session_id] = history
        history.append(entry)


def list_history_entries(session_id: str) -> list[dict[str, Any]]:
    with _history_lock:
        history = _history_store.get(session_id)
        if history is None:
            return []
        return list(history)


def clear_history_entries(session_id: str) -> None:
    with _history_lock:
        _history_store.pop(session_id, None)


def render_history_fragment(entries: list[dict[str, Any]], t_local) -> str:
    clear_disabled = " disabled aria-disabled=\"true\"" if not entries else ""
    title = html.escape(t_local("history_title"))
    clear_label = html.escape(t_local("history_clear"))
    question_label = html.escape(t_local("history_question"))
    answer_label = html.escape(t_local("history_answer"))
    model_label = html.escape(t_local("history_model"))
    top_k_label = html.escape(t_local("history_topk"))
    empty_label = html.escape(t_local("history_empty"))
    if entries:
        items: list[str] = []
        for entry in reversed(entries):
            status = str(entry.get("status") or "error")
            is_ok = status == "ok"
            status_key = "history_status_ok" if is_ok else "history_status_error"
            status_class = "is-ok" if is_ok else "is-error"
            status_label = html.escape(t_local(status_key))
            timestamp = html.escape(str(entry.get("timestamp") or ""))
            question = html.escape(str(entry.get("question") or ""))
            answer = html.escape(str(entry.get("answer") or ""))
            model = html.escape(str(entry.get("model") or "-"))
            role_value = normalize_role_id(str(entry.get("role") or DEFAULT_ROLE))
            role_name = html.escape(
                get_role_display_name(
                    role_value,
                    t_local,
                    str(entry.get("role_label") or ""),
                )
            )
            style_value = normalize_role_style(
                str(entry.get("role_style") or DEFAULT_ROLE_STYLE)
            )
            style_name = html.escape(
                t_local(ROLE_STYLE_PRESETS[style_value]["label_key"])
            )
            top_k_raw = entry.get("top_k")
            top_k = html.escape(str(top_k_raw)) if top_k_raw is not None else "-"
            role_label = html.escape(t_local("history_role"))
            style_label = html.escape(t_local("history_style"))
            items.append(
                '<article class="history-item">'
                '<div class="history-item-meta">'
                f'<time class="history-time">{timestamp}</time>'
                f'<span class="history-status {status_class}">{status_label}</span>'
                "</div>"
                '<div class="history-row">'
                f'<span class="history-label">{question_label}</span>'
                f'<p class="history-value">{question}</p>'
                "</div>"
                '<div class="history-row">'
                f'<span class="history-label">{answer_label}</span>'
                f'<pre class="history-value history-answer">{answer}</pre>'
                "</div>"
                '<div class="history-tech">'
                f"{role_label}: <code>{role_name}</code> | "
                f"{style_label}: <code>{style_name}</code> | "
                f"{model_label}: <code>{model}</code> | "
                f"{top_k_label}: <code>{top_k}</code>"
                "</div>"
                "</article>"
            )
        body = "".join(items)
    else:
        body = f'<p class="muted history-empty">{empty_label}</p>'
    return (
        '<div class="history-head">'
        f"<h2>{title}</h2>"
        f'<button class="outline history-clear-btn" hx-post="/api/history/clear" '
        f'hx-target="#history-card" hx-swap="innerHTML"{clear_disabled}>{clear_label}</button>'
        "</div>"
        f'<div class="history-list">{body}</div>'
    )


def server_default_top_k() -> int:
    return max(1, min(DEFAULT_TOP_K, server_settings.max_top_k))


def server_query_page(request: Request, lang: str, *, fragment: bool = False) -> HTMLResponse:
    """Render only query controls. Never send the local Web profile or poll the provider."""
    lang = normalize_lang(lang)
    translations = load_translations(lang)

    def t_local(key: str) -> str:
        return translations.get(key, key)

    roles = [(key, t_local(item["label_key"])) for key, item in ROLE_PRESETS.items()]
    roles.extend((item["id"], item["name"]) for item in get_server_custom_roles())
    response = templates.TemplateResponse(
        request,
        "server.html",
        {
            "lang": lang,
            "fragment": fragment,
            "t": t_local,
            "roles": roles,
            "models": server_runtime.configuration()["allowed_models"],
            "model_apis": model_apis,
            "styles": [(key, t_local(item["label_key"])) for key, item in ROLE_STYLE_PRESETS.items()],
            "languages": [(code, t_local(get_language_label_key(code))) for code in LANGS],
            "top_k": server_default_top_k(),
            "can_debug": getattr(request.state, "auth_role", "") == "admin",
            "max_top_k": server_settings.max_top_k,
            "max_question_chars": server_settings.max_question_chars,
        },
    )
    response.set_cookie("lang", lang)
    response.headers["Cache-Control"] = "no-store"
    response.headers["X-Robots-Tag"] = "noindex, nofollow"
    return response


@app.get("/", response_class=HTMLResponse)
def index(
    request: Request,
    lang: str = Cookie(DEFAULT_LANG),
    session_id: str | None = Cookie(default=None, alias=HISTORY_COOKIE_NAME),
):
    if server_settings.mode != "web":
        return server_query_page(request, lang)
    lang = normalize_lang(lang)
    translations = load_translations(lang)
    resolved_session_id = ensure_session_id(session_id)
    seo = build_seo_context(request, lang, "/")

    def t_local(key: str):
        return translations.get(key, key)

    response = templates.TemplateResponse(
        request,
        "index.html",
        {
            "request": request,
            "lang": lang,
            "html_lang": seo["html_lang"],
            "seo": seo,
            "t": t_local,
            "top_k": server_default_top_k(),
            "max_top_k": server_settings.max_top_k,
            "index_status_code": get_index_status_meta()[0],
            "app_meta": get_app_meta(),
            "role_prompt_defaults_by_lang": get_all_role_prompt_defaults(),
            "language_labels": get_language_labels(t_local),
            "role_image_catalog": get_role_image_catalog(t_local),
            "default_role_definitions": get_default_role_definitions(t_local),
            "embedding_model_catalog": [
                str(item.get("name") or "").strip()
                for item in RECOMMENDED_EMBEDDING_MODEL_CATALOG
                if str(item.get("name") or "").strip()
            ],
            "server_profile": get_server_profile(),
            "settings_i18n": get_settings_i18n(t_local),
            "model_manager_i18n": get_model_manager_i18n(t_local),
        },
    )
    response.set_cookie("lang", lang)
    response.set_cookie(
        HISTORY_COOKIE_NAME,
        resolved_session_id,
        httponly=True,
        samesite="lax",
    )
    response.headers["X-Robots-Tag"] = seo["robots"]
    return response


@app.get("/robots.txt")
def robots_txt():
    return Response(build_robots_txt(), media_type="text/plain; charset=utf-8")


@app.get("/sitemap.xml")
def sitemap_xml(request: Request):
    return Response(build_sitemap_xml(request), media_type="application/xml")


@app.post("/api/ask", response_class=HTMLResponse)
async def api_ask(
    request: Request,
    lang: str = Cookie(DEFAULT_LANG),
    session_id: str | None = Cookie(default=None, alias=HISTORY_COOKIE_NAME),
):
    form = await request.form()
    server_mode = server_settings.mode != "web"
    # Only the separate loopback collector installs this on its own ASGI app.
    acceptance = None if server_mode else getattr(request.app.state, "web_acceptance", None)
    evidence_headers = {}
    lang = normalize_lang(lang)
    translations = load_translations(lang)
    resolved_session_id = None if server_mode or acceptance else ensure_session_id(session_id)

    def t_local(key: str):
        return translations.get(key, key)

    question = form.get("question", "").strip()
    requested_model = form.get("model", "").strip()
    require_selected_model = not server_mode and form.get("require_selected_model") == "1"
    model = requested_model
    if server_mode:
        # Display defaults only. Server policy is resolved by query() after admission.
        role = normalize_role_id(form.get("role"))
        role_label = ""
        role_style = normalize_role_style(form.get("role_style"))
        answer_lang = resolve_answer_language(form.get("answer_language"), lang)
    else:
        policy = server_runtime.service.policy(
            role=form.get("role", DEFAULT_ROLE), role_style=form.get("role_style"),
            answer_language=form.get("answer_language"), ui_language=lang,
            role_label=form.get("role_label", ""), custom_prompt=form.get("custom_role_prompt", "").strip(),
        )
        role, role_label = policy.role, policy.role_label
        role_style, answer_lang = policy.role_style, policy.answer_language
    debug_mode = not acceptance and parse_debug_mode(form.get("debug_mode", "0"))
    if server_mode and getattr(request.state, "auth_role", "") != "admin":
        debug_mode = False
    raw_topk = form.get("topk", str(server_default_top_k()))
    top_k: int | None = None
    server_time_ms: int | None = None
    started_perf = time.perf_counter()
    log_structured_event(
        "rag_query_started",
        "rag",
        "success",
        severity="info",
        message="RAG query started",
        model_name="pending" if server_mode else requested_model or "none",
        embedding_model=get_embedding_model_name(),
        role_id="pending" if server_mode else role,
        role_style=role_style,
        lang=lang,
        answer_language=answer_lang,
        top_k_raw=None if server_mode else raw_topk,
        question_chars=len(question),
        debug_mode=debug_mode,
    )

    def answer_fragment(message: str, duration_ms: int, *, is_error: bool = False) -> str:
        safe_text = html.escape(message)
        class_attr = ' class="error"' if is_error else ""
        summary = ""
        if not is_error:
            seconds, millis = divmod(duration_ms, 1000)
            duration = t_local("server_duration").format(seconds=seconds, millis=f"{millis:03d}")
            summary = (
                '<div class="answer-summary">'
                f'<span>{html.escape(t_local("model"))} <bdi dir="ltr">{html.escape(model)}</bdi></span>'
                f'<span>{html.escape(duration)}</span></div>'
            )
        return (
            f'<div class="field">'
            f'<label for="answer">{t_local("answer_label")}</label>'
            f'<textarea id="answer" rows="6" readonly{class_attr}>{safe_text}</textarea>'
            f"{summary}"
            f"</div>"
        )

    def html_response(content: str) -> HTMLResponse:
        response = HTMLResponse(content)
        response.headers["Cache-Control"] = "no-store"
        response.set_cookie("lang", lang)
        if resolved_session_id is not None:
            response.set_cookie(
                HISTORY_COOKIE_NAME,
                resolved_session_id,
                httponly=True,
                samesite="lax",
            )
        return response

    def debug_fragment(status_code: str, duration_ms: int, retrieval_rows: list[dict[str, Any]] | None = None) -> str:
        if not debug_mode:
            return ""
        role_text = html.escape(get_role_display_name(role, t_local, role_label))
        style_text = html.escape(t_local(ROLE_STYLE_PRESETS[role_style]["label_key"]))
        answer_lang_text = html.escape(
            get_language_labels(t_local).get(answer_lang, answer_lang)
        )
        model_text = html.escape(model or "-")
        top_k_text = html.escape(str(top_k if top_k is not None else "-"))
        status_text = html.escape(status_code)
        latency_text = str(duration_ms)
        retrieval_html = ""
        if retrieval_rows:
            retrieval_items = []
            for row in retrieval_rows:
                title_match_badge = (
                    f'<span class="debug-pill">{html.escape(t_local("debug_retrieval_title_match"))}</span>'
                    if row.get("exact_source_title_match")
                    else ""
                )
                all_terms_badge = (
                    f'<span class="debug-pill">{html.escape(t_local("debug_retrieval_all_terms"))}</span>'
                    if row.get("all_terms_present")
                    else ""
                )
                metrics = [
                    f'{html.escape(t_local("debug_retrieval_score"))}: {html.escape(str(row.get("score", "-")))}',
                    f'{html.escape(t_local("debug_retrieval_vector"))}: {html.escape(str(row.get("vector_bonus", "-")))}',
                    f'{html.escape(t_local("debug_retrieval_source_overlap"))}: {html.escape(str(row.get("source_overlap", "-")))}',
                    f'{html.escape(t_local("debug_retrieval_focus_overlap"))}: {html.escape(str(row.get("source_focus_overlap", "-")))}',
                    f'{html.escape(t_local("debug_retrieval_content_overlap"))}: {html.escape(str(row.get("content_overlap", "-")))}',
                    f'{html.escape(t_local("debug_retrieval_quality"))}: {html.escape(str(row.get("quality", "-")))}',
                ]
                retrieval_items.append(
                    '<div class="debug-retrieval-item">'
                    f'<div class="debug-retrieval-head"><strong>#{html.escape(str(row.get("rank", "-")))}</strong>'
                    f'<code>{html.escape(localize_context_header(str(row.get("source_label", "-")), t_local))}</code>{title_match_badge}{all_terms_badge}</div>'
                    f'<div class="debug-retrieval-metrics">{" · ".join(metrics)}</div>'
                    "</div>"
                )
            retrieval_html = (
                '<div class="debug-section">'
                f'<div class="debug-section-title">{html.escape(t_local("debug_retrieval_title"))}</div>'
                + "".join(retrieval_items)
                + "</div>"
            )
        return (
            '<details class="debug-card">'
            f'<summary>{html.escape(t_local("debug_title"))}</summary>'
            '<div class="debug-body">'
            '<div class="debug-row">'
            f'<span>{html.escape(t_local("debug_status"))}</span>'
            f'<code>{status_text}</code>'
            "</div>"
            '<div class="debug-row">'
            f'<span>{html.escape(t_local("history_role"))}</span>'
            f'<code>{role_text}</code>'
            "</div>"
            '<div class="debug-row">'
            f'<span>{html.escape(t_local("settings_role_style"))}</span>'
            f'<code>{style_text}</code>'
            "</div>"
            '<div class="debug-row">'
            f'<span>{html.escape(t_local("settings_answer_language"))}</span>'
            f'<code>{answer_lang_text}</code>'
            "</div>"
            '<div class="debug-row">'
            f'<span>{html.escape(t_local("debug_model"))}</span>'
            f'<code>{model_text}</code>'
            "</div>"
            '<div class="debug-row">'
            f'<span>{html.escape(t_local("debug_topk"))}</span>'
            f'<code>{top_k_text}</code>'
            "</div>"
            '<div class="debug-row">'
            f'<span>{html.escape(t_local("debug_latency_ms"))}</span>'
            f'<code>{latency_text}</code>'
            "</div>"
            f"{retrieval_html}"
            "</div>"
            "</details>"
        )

    def context_fragment(preview: ContextPreview) -> str:
        parts = []
        for label, excerpt in preview.blocks:
            header = "[source: " + label[1:] if acceptance else localize_context_header(label, t_local)
            chunk = f"{header}\n{excerpt}" if excerpt else header
            passage = f"<pre>{html.escape(chunk)}</pre>"
            if label.endswith(" | filename metadata]"):
                hint = html.escape(t_local("context_filename_hint"))
                parts.append(f'<div class="source-hint"><strong>{hint}</strong>{passage}</div>')
            elif excerpt:
                parts.append(
                    f'<div class="source-passage">{passage}'
                    '<div class="source-actions">'
                    f'<button type="button" class="copy-source">{html.escape(t_local("context_copy"))}</button>'
                    '<span role="status"></span></div></div>'
                )
            else:
                parts.append(passage)
        if preview.truncated:
            parts.append(f'<p class="muted">{html.escape(t_local("context_truncated"))}</p>')
        body = "".join(parts)
        open_attr = " open" if body else ""
        if not body:
            body = f'<p class="muted">{t_local("context_placeholder")}</p>'
        return (
            f'<details id="context-panel" class="context-card"{open_attr}>'
            f'<summary>{t_local("context_accordion")}</summary>'
            f'<div id="context-content" class="context-body" '
            f'data-copied="{html.escape(t_local("context_copied"))}" '
            f'data-manual="{html.escape(t_local("context_copy_manual"))}">{body}</div>'
            "</details>"
        )

    def respond(
        answer_text: str,
        *,
        is_error: bool,
        status_code: str,
        preview: ContextPreview = ContextPreview(()),
        retrieval_rows: list[dict[str, Any]] | None = None,
    ) -> HTMLResponse:
        outcome_map = {
            "ok": "success",
            "validation_error": "validation_error",
            "models_unavailable": "failure",
            "invalid_model": "validation_error",
            "no_documents": "failure",
            "llm_error": "failure",
            "exception": "failure",
        }
        outcome = outcome_map.get(status_code, "failure" if is_error else "success")
        duration_seconds = time.perf_counter() - started_perf
        elapsed_ms = int(duration_seconds * 1000)
        # Web reports this handler's measurement. Server already measured the query in the runtime.
        display_ms = elapsed_ms if server_time_ms is None else server_time_ms
        context_chunks = len(preview.blocks)
        # A failed server submission can contain arbitrary input, including unknown role IDs.
        unverified = server_mode and is_error
        metric_model = "none" if unverified else model or requested_model or "none"
        metric_role = "none" if unverified else role
        METRICS.inc_counter(
            "localrag_rag_queries_total",
            base_metric_labels(
                {
                    "outcome": outcome,
                    "model_name": metric_model,
                    "answer_language": answer_lang,
                    "role_id": metric_role,
                }
            ),
        )
        METRICS.observe_histogram(
            "localrag_rag_query_duration_seconds",
            duration_seconds,
            base_metric_labels({"model_name": metric_model}),
        )
        if outcome == "success":
            METRICS.observe_histogram(
                "localrag_retrieval_context_chunks",
                float(context_chunks),
                base_metric_labels(),
                buckets=CONTEXT_CHUNK_BUCKETS,
            )
        log_structured_event(
            "rag_query_completed",
            "rag",
            outcome,
            severity="error" if outcome == "failure" else "info",
            message="RAG query completed",
            model_name=metric_model,
            embedding_model=get_embedding_model_name(),
            top_k=top_k if top_k is not None and not unverified else "",
            role_id=metric_role,
            role_style=role_style,
            lang=lang,
            answer_language=answer_lang,
            question_chars=len(question),
            answer_chars=len(answer_text) if outcome == "success" else 0,
            context_chunks=context_chunks,
            index_status=get_index_status_meta()[0],
            indexed_file_count=get_indexed_file_count(),
            duration_ms=elapsed_ms,
            status_code=status_code,
            debug_mode=debug_mode,
        )
        # On a stale selection send the current choices with the error. No
        # extra catalogue request and no automatic retry of the question.
        update = ""
        if require_selected_model and status_code == "invalid_model":
            update = web_model_select(available_models, t_local, reselect=True)
        elif not server_mode and status_code == "changes_detected":
            # The ready card does not poll. Show its refresh button with the
            # error, without sending a second question or starting a rebuild.
            update = render_index_status(lang, swap=True)
        response = html_response(
            update + answer_fragment(answer_text, display_ms, is_error=is_error)
            + context_fragment(preview)
            + ("" if unverified else debug_fragment(status_code, display_ms, retrieval_rows))
        )
        if not is_error and evidence_headers:
            response.headers.update(evidence_headers)
        return response

    try:
        top_k = int(raw_topk)
        if top_k < 1 or top_k > server_settings.max_top_k:
            raise ValueError
    except Exception:
        message = t_local("server_topk_error" if server_mode else "invalid_topk").format(
            max=server_settings.max_top_k
        )
        if question:
            append_history_entry(
                resolved_session_id,
                question=question,
                answer=message,
                status="error",
                model=model,
                top_k=None,
                role=role,
                role_label=role_label,
                role_style=role_style,
            )
        return respond(message, is_error=True, status_code="validation_error")

    if not question or len(question) > server_settings.max_question_chars:
        message = (t_local("question_too_long").format(max=server_settings.max_question_chars)
                   if question else t_local("empty_question"))
        return respond(message, is_error=True, status_code="validation_error")

    available_models: list[str] = []
    try:
        retrieval_rows: list[dict[str, Any]] = []
        if server_mode:
            language = form.get("answer_language", "").strip().lower()
            try:
                payload = QueryRequest(
                    question=question, model=requested_model or None, top_k=top_k,
                    role=form.get("role", DEFAULT_ROLE), role_style=form.get("role_style") or None,
                    answer_language=None if language in {"", "interface", "ui", "default", "inherit"} else language,
                )
            except ValidationError:
                raise ServiceError("validation_error", "Invalid query parameters.", 422) from None
            result = await server_runtime.query(payload, request.state.request_id, ui_language=lang)
            model, role = result.model, result.role
            server_time_ms = result.duration_ms
            role_style, answer_lang = result.role_style, result.answer_language
        elif acceptance:
            result, evidence_headers = await server_runtime.executor.run(
                lambda: acceptance.query(question, model, top_k, policy, get_current_correlation_id()),
                server_settings.query_timeout_seconds,
            )
        else:
            try:
                available_models = await asyncio.to_thread(get_ollama_models)
            except ServiceError:
                if model_apis["answer"]:
                    raise
                # The legacy Web form localizes an unavailable model catalogue.
                available_models = []
            # The built-in form shows the model before submission. Older Web
            # clients can still ask the service to choose a default for them.
            if require_selected_model and not normalize_model_name(requested_model):
                raise ServiceError("model_unavailable", "Select an installed model.", 503)
            model = server_runtime.service.model(
                requested_model, available_models, policy, strict=require_selected_model or bool(model_apis["answer"])
            )
            result = await server_runtime.executor.run(
                lambda: server_runtime.service.run(question, model, top_k, policy, get_current_correlation_id()),
                server_settings.query_timeout_seconds,
            )
        answer = result.answer
        if debug_mode:
            retrieval_rows = result.retrieval_debug
            if not server_mode and result.index_revision is None:
                # Historical tuple-based Web extensions have no snapshot data.
                retrieval_rows = await asyncio.to_thread(get_retrieval_debug_snapshot, question, top_k)
        raw_answer = answer if isinstance(answer, str) else str(answer)
        trimmed = raw_answer.strip()
        if trimmed == t_local("status_no_documents"):
            message = t_local("status_no_documents")
            append_history_entry(
                resolved_session_id,
                question=question,
                answer=message,
                status="error",
                model=model,
                top_k=top_k,
                role=role,
                role_label=role_label,
                role_style=role_style,
            )
            return respond(
                t_local("status_no_documents"),
                is_error=True,
                status_code="no_documents",
                retrieval_rows=retrieval_rows,
            )
        if trimmed.startswith("[Ollama request error") or trimmed.startswith(
            "[No response from LLM"
        ):
            logging.error("LLM error in /api/ask")
            message = f'{t_local("error_prefix")}{raw_answer}'
            append_history_entry(
                resolved_session_id,
                question=question,
                answer=message,
                status="error",
                model=model,
                top_k=top_k,
                role=role,
                role_label=role_label,
                role_style=role_style,
            )
            return respond(
                message,
                is_error=True,
                status_code="llm_error",
                retrieval_rows=retrieval_rows,
            )
        append_history_entry(
            resolved_session_id,
            question=question,
            answer=raw_answer,
            status="ok",
            model=model,
            top_k=top_k,
            role=role,
            role_label=role_label,
            role_style=role_style,
        )
        preview = result._display_context
        if preview is None:
            # A structured provider may only implement the public fields.
            preview = build_server_preview(result.sources) if server_mode else legacy_web_preview(result.context_preview)
        return respond(
            raw_answer,
            preview=preview,
            is_error=False,
            status_code="ok",
            retrieval_rows=retrieval_rows,
        )
    except Exception as exc:  # noqa: BLE001
        logging.error("Exception in /api/ask (%s)", type(exc).__name__)
        status = "exception"
        code = exc.code if isinstance(exc, ServiceError) else "internal_error"
        # A remote search service can feed a local answer model.
        api_failure = model_apis["answer"] if isinstance(exc, AnswerProviderError) else any(model_apis.values())
        query_errors = {
            "queue_full": "server_queue_full",
            "operation_conflict": "server_updating",
            "query_timeout": "server_query_timeout",
            "dependency_unavailable": "server_model_api_error" if api_failure else "server_model_error",
        }
        if code in query_errors:
            message = t_local(query_errors[code])
        elif server_mode and isinstance(exc, IndexNotReady) and exc.index_status:
            status = exc.index_status
            key = STATUS_KEY_MAP[status] if status in ("loading", "indexing") else f"server_index_{status}"
            message = t_local(key)
        elif server_mode:
            key, status = {
                "index_not_ready": ("server_not_ready", "index_not_ready"),
                "model_unavailable": ("server_no_model", "models_unavailable"),
                "model_forbidden": ("server_no_model", "invalid_model"),
                "validation_error": ("server_invalid_query", "validation_error"),
            }.get(code, ("server_request_failed", "exception"))
            message = t_local(key)
        elif isinstance(exc, IndexNotReady) and exc.index_status == "changes_detected":
            message, status = t_local("status_changes_detected"), "changes_detected"
        elif isinstance(exc, ServiceError) and exc.code == "index_not_ready":
            message = t_local("status_no_documents")
        elif require_selected_model and code == "model_unavailable":
            message, status = t_local("server_no_model"), "invalid_model"
        elif isinstance(exc, ServiceError) and exc.code in {"model_unavailable", "model_forbidden"}:
            message = f'{t_local("error_prefix")}{t_local("models_unavailable")}'
            status = "models_unavailable" if exc.code == "model_unavailable" else "invalid_model"
        elif isinstance(exc, ServiceError) and exc.code == "validation_error":
            message = f'{t_local("error_prefix")}{exc.message}'
            status = "validation_error"
        else:
            message = f'{t_local("error_prefix")}{str(exc) if isinstance(exc, ServiceError) else "The query failed."}'
        append_history_entry(
            resolved_session_id,
            question=question,
            answer=message,
            status="error",
            model=model,
            top_k=top_k,
            role=role,
            role_label=role_label,
            role_style=role_style,
        )
        return respond(message, is_error=True, status_code=status)


@app.get("/api/status", response_class=HTMLResponse)
def api_status(lang: str = Cookie(DEFAULT_LANG)):
    return render_index_status(lang)


def render_index_status(lang: str, *, swap: bool = False) -> str:
    lang = normalize_lang(lang)
    translations = load_translations(lang)

    def t_local(key: str):
        return translations.get(key, key)

    code, params = get_index_status_meta()
    status_key = STATUS_KEY_MAP.get(code)
    if status_key:
        if code == "build_failed":
            status_text = t_local(status_key).format(error=params.get("error", ""))
        elif code == "changes_detected":
            status_text = t_local("index_changes")
            preview = params.get("preview")
            if preview:
                status_text += "\n\n" + t_local("status_pending_prefix").format(
                    preview=preview
                )
        elif code in {"ready_loaded", "ready_ask"}:
            status_text = t_local("index_ready")
        else:
            status_text = t_local(status_key)
    else:
        status_text = get_index_status()
    progress = None
    if code == "indexing":
        try:
            progress = max(0, min(100, int(params.get("progress"))))
        except (TypeError, ValueError):
            pass
    return templates.get_template("status.html").render(
        code=code, status_text=status_text, progress=progress, t=t_local, swap=swap,
        file_count=get_indexed_file_count(), docs_path=str(get_docs_path_display()),
        can_reindex=code in {"changes_detected", "build_failed", "saved_failed", "no_documents"},
    )


@app.get("/api/health", response_class=JSONResponse)
def api_health():
    code, params = get_index_status_meta()
    payload: dict[str, Any] = {
        "ok": True,
        "app": get_app_meta(),
        "index": {
            "status": code,
            "ready": code in {"ready_loaded", "ready_ask", "changes_detected"},
            "documents": get_indexed_file_count(),
            "details": params,
        },
    }
    return JSONResponse(payload, headers={"Cache-Control": "no-store"})


@app.get("/api/meta", response_class=JSONResponse)
def api_meta():
    return JSONResponse(get_app_meta(), headers={"Cache-Control": "no-store"})


@app.get("/metrics", response_class=PlainTextResponse)
def metrics():
    return PlainTextResponse(
        METRICS.render_prometheus(runtime_gauges()),
        media_type="text/plain; version=0.0.4; charset=utf-8",
    )


@app.get("/api/models", response_class=HTMLResponse)
def api_models(lang: str = Cookie(DEFAULT_LANG)):
    translations = load_translations(lang)

    def t_local(key: str):
        return translations.get(key, key)

    payload = build_model_manager_payload(t_local)
    names = [item["name"] for item in payload.get("installed", [])]
    return web_model_select(names, t_local, empty=payload["ok"] and not names)


def web_model_select(models: list[str], t_local, *, reselect: bool = False, empty: bool = False) -> str:
    models = [name for name in models if name and normalize_model_name(name) == name]
    attrs = ' hx-swap-oob="outerHTML"' if reselect else ""
    if not models:
        attrs += " disabled"
        if empty:
            attrs += " data-empty"
    options = []
    default_model = "" if reselect or not models else get_default_model(models)
    if reselect or default_model not in models:
        missing = "models_no_installed" if empty else "models_unavailable"
        label = t_local("server_no_model" if models else missing)
        options.append(f'<option value="" disabled selected>{html.escape(label)}</option>')
    for name in models:
        selected = " selected" if name == default_model else ""
        options.append(f'<option value="{name}"{selected}>{name}</option>')
    return (
        f'<select id="model" name="model"{attrs} '
        'hx-get="/api/models" hx-trigger="refreshModels" '
        'hx-target="#model" hx-swap="outerHTML">'
        + "".join(options)
        + "</select>"
    )


@app.get("/api/models/data", response_class=JSONResponse)
def api_models_data(lang: str = Cookie(DEFAULT_LANG)):
    translations = load_translations(lang)

    def t_local(key: str):
        return translations.get(key, key)

    return JSONResponse(build_model_manager_payload(t_local), headers={"Cache-Control": "no-store"})


@app.get("/api/models/pull_status", response_class=JSONResponse)
def api_models_pull_status(lang: str = Cookie(DEFAULT_LANG)):
    translations = load_translations(lang)

    def t_local(key: str):
        return translations.get(key, key)

    pull_state = get_model_pull_state()
    pull_state["label"] = get_pull_status_label(
        str(pull_state.get("status") or ""),
        t_local,
        str(pull_state.get("error") or ""),
        model=str(pull_state.get("model") or ""),
    )
    return JSONResponse({"ok": True, "pull": pull_state})


async def read_model_name_from_request(request: Request) -> str:
    try:
        payload = await request.json()
        if isinstance(payload, dict) and "model" in payload:
            return normalize_model_name(payload.get("model"))
    except Exception:
        pass
    form = await request.form()
    return normalize_model_name(form.get("model"))


async def read_embedding_model_name_from_request(request: Request) -> str:
    try:
        payload = await request.json()
        if isinstance(payload, dict) and "embedding_model" in payload:
            return normalize_embedding_model_name(payload.get("embedding_model"))
        if isinstance(payload, dict) and "model" in payload:
            return normalize_embedding_model_name(payload.get("model"))
    except Exception:
        pass
    form = await request.form()
    return normalize_embedding_model_name(
        form.get("embedding_model") or form.get("model")
    )


@app.post("/api/models/pull", response_class=JSONResponse)
async def api_models_pull(request: Request, lang: str = Cookie(DEFAULT_LANG)):
    if model_apis["answer"]:
        return JSONResponse({"ok": False, "message": translate("server_model_api_error", lang)}, status_code=403)
    translations = load_translations(lang)

    def t_local(key: str):
        return translations.get(key, key)

    model_name = await read_model_name_from_request(request)
    result = call_pull_starter_with_correlation(
        start_model_pull,
        model_name,
        get_current_correlation_id(),
    )
    message = translate_model_manager_message(
        str(result.get("message") or ""),
        t_local,
        model=result.get("model") or model_name or "-",
    )
    status_code = 200 if result.get("ok") else 400
    return JSONResponse(
        {
            "ok": bool(result.get("ok")),
            "message": message,
            "pull": build_model_manager_payload(t_local).get("pull", {}),
        },
        status_code=status_code,
    )


@app.post("/api/models/delete", response_class=JSONResponse)
async def api_models_delete(request: Request, lang: str = Cookie(DEFAULT_LANG)):
    if model_apis["answer"]:
        return JSONResponse({"ok": False, "message": translate("server_model_api_error", lang)}, status_code=403)
    translations = load_translations(lang)

    def t_local(key: str):
        return translations.get(key, key)

    model_name = await read_model_name_from_request(request)
    result = delete_ollama_model(model_name)
    message = translate_model_manager_message(
        str(result.get("message") or ""),
        t_local,
        model=result.get("model") or model_name or "-",
    )
    status_code = 200 if result.get("ok") else 400
    return JSONResponse(
        {
            "ok": bool(result.get("ok")),
            "message": message,
            "pull": build_model_manager_payload(t_local).get("pull", {}),
        },
        status_code=status_code,
    )


@app.get("/api/embedding-models/data", response_class=JSONResponse)
def api_embedding_models_data(lang: str = Cookie(DEFAULT_LANG)):
    translations = load_translations(lang)

    def t_local(key: str):
        return translations.get(key, key)

    return JSONResponse(build_embedding_model_manager_payload(t_local))


@app.get("/api/embedding-models/pull_status", response_class=JSONResponse)
def api_embedding_models_pull_status(lang: str = Cookie(DEFAULT_LANG)):
    translations = load_translations(lang)

    def t_local(key: str):
        return translations.get(key, key)

    pull_state = get_embedding_model_pull_state()
    pull_state["label"] = get_embedding_pull_status_label(
        str(pull_state.get("status") or ""),
        t_local,
        str(pull_state.get("error") or ""),
    )
    return JSONResponse({"ok": True, "pull": pull_state})


@app.post("/api/embedding-models/pull", response_class=JSONResponse)
async def api_embedding_models_pull(request: Request, lang: str = Cookie(DEFAULT_LANG)):
    if model_apis["embedding"]:
        return JSONResponse({"ok": False, "message": translate("server_model_api_error", lang)}, status_code=403)
    translations = load_translations(lang)

    def t_local(key: str):
        return translations.get(key, key)

    model_name = await read_embedding_model_name_from_request(request)
    result = call_pull_starter_with_correlation(
        start_embedding_model_pull,
        model_name,
        get_current_correlation_id(),
    )
    message = translate_embedding_model_manager_message(
        str(result.get("message") or ""),
        t_local,
        model=result.get("model") or model_name or "-",
    )
    status_code = 200 if result.get("ok") else 400
    return JSONResponse(
        {
            "ok": bool(result.get("ok")),
            "message": message,
            "pull": build_embedding_model_manager_payload(t_local).get("pull", {}),
        },
        status_code=status_code,
    )


@app.get("/api/history", response_class=HTMLResponse)
def api_history(
    request: Request,
    lang: str = Cookie(DEFAULT_LANG),
    session_id: str | None = Cookie(default=None, alias=HISTORY_COOKIE_NAME),
):
    lang = normalize_lang(lang)
    translations = load_translations(lang)
    resolved_session_id = ensure_session_id(session_id)

    def t_local(key: str):
        return translations.get(key, key)

    history_limit = normalize_history_limit(request.query_params.get("limit"))
    entries = list_history_entries(resolved_session_id)
    if history_limit < len(entries):
        entries = entries[-history_limit:]
    body = render_history_fragment(entries, t_local)
    response = HTMLResponse(body)
    response.set_cookie("lang", lang)
    response.set_cookie(
        HISTORY_COOKIE_NAME,
        resolved_session_id,
        httponly=True,
        samesite="lax",
    )
    return response


@app.post("/api/history/clear", response_class=HTMLResponse)
def api_history_clear(
    lang: str = Cookie(DEFAULT_LANG),
    session_id: str | None = Cookie(default=None, alias=HISTORY_COOKIE_NAME),
):
    lang = normalize_lang(lang)
    translations = load_translations(lang)
    resolved_session_id = ensure_session_id(session_id)
    clear_history_entries(resolved_session_id)

    def t_local(key: str):
        return translations.get(key, key)

    body = render_history_fragment([], t_local)
    response = HTMLResponse(body)
    response.set_cookie("lang", lang)
    response.set_cookie(
        HISTORY_COOKIE_NAME,
        resolved_session_id,
        httponly=True,
        samesite="lax",
    )
    return response


@app.post("/api/reindex")
def api_reindex(background_tasks: BackgroundTasks):
    background_tasks.add_task(
        run_reindex_job,
        trigger="manual",
        correlation_id=get_current_correlation_id(),
    )
    return {"status": "reindex started"}


class _InvalidDocsPath(ValueError):
    pass


def _folder_error(lang: str) -> JSONResponse:
    return JSONResponse({"ok": False, "code": "invalid_docs_path",
                         "message": translate("folder_unavailable", lang)}, status_code=400)


def apply_runtime_settings_update(
    payload: dict[str, Any] | None,
) -> tuple[dict[str, Any], bool]:
    body = payload if isinstance(payload, dict) else {}
    response: dict[str, Any] = {}
    changed = False

    embedding_model_value = str(body.get("embedding_model") or "").strip()
    if model_apis["embedding"] and embedding_model_value and embedding_model_value != get_embedding_model_name():
        raise ValueError("The embedding model is configured by the operator.")

    docs_path_value = str(body.get("docs_path") or "").strip()
    if docs_path_value:
        current_docs_path = str(get_docs_path_display() or "").strip()
        if docs_path_value != current_docs_path:
            try:
                response["docs_path"] = set_docs_path(docs_path_value)
            except (ValueError, OSError):
                raise _InvalidDocsPath from None
            changed = True
        else:
            response["docs_path"] = current_docs_path

    if embedding_model_value:
        current_embedding_model = str(get_embedding_model_name() or "").strip()
        if embedding_model_value != current_embedding_model:
            response["embedding_model"] = set_embedding_model(embedding_model_value)
            changed = True
        else:
            response["embedding_model"] = current_embedding_model

    response["changed"] = changed
    return response, changed


@app.post("/api/docs-path", response_class=JSONResponse)
def api_docs_path(background_tasks: BackgroundTasks, payload: dict[str, Any] = Body(...),
                  lang: str = Cookie(DEFAULT_LANG)):
    raw_path = str((payload or {}).get("docs_path") or "").strip()
    if not raw_path:
        return JSONResponse(
            {"ok": False, "message": "Invalid documents path."},
            status_code=400,
        )
    try:
        result, changed = apply_runtime_settings_update({"docs_path": raw_path})
    except _InvalidDocsPath:
        return _folder_error(lang)
    if changed:
        background_tasks.add_task(
            run_reindex_job,
            trigger="docs_path_change",
            correlation_id=get_current_correlation_id(),
        )
    return JSONResponse(
        {
            "ok": True,
            "docs_path": result.get("docs_path", raw_path),
            "app": get_app_meta(),
            "index": {"status": get_index_status_meta()[0]},
        }
    )


@app.post("/api/embedding-model", response_class=JSONResponse)
def api_embedding_model(
    background_tasks: BackgroundTasks,
    payload: dict[str, Any] = Body(...),
    lang: str = Cookie(DEFAULT_LANG),
):
    translations = load_translations(lang)

    def t_local(key: str) -> str:
        return translations.get(key, key)

    raw_model = str((payload or {}).get("embedding_model") or "").strip()
    if not raw_model:
        return JSONResponse(
            {"ok": False, "message": t_local("settings_embedding_model_invalid")},
            status_code=400,
        )
    try:
        result, changed = apply_runtime_settings_update({"embedding_model": raw_model})
    except ValueError:
        return JSONResponse(
            {"ok": False, "message": t_local("settings_embedding_model_invalid")},
            status_code=400,
        )
    if changed:
        background_tasks.add_task(
            run_reindex_job,
            trigger="embedding_model_change",
            correlation_id=get_current_correlation_id(),
        )
    return JSONResponse(
        {
            "ok": True,
            "embedding_model": result.get("embedding_model", raw_model),
            "changed": changed,
            "message": t_local("settings_embedding_model_updated").format(
                model=result.get("embedding_model", raw_model)
            ),
            "app": get_app_meta(),
            "index": {"status": get_index_status_meta()[0]},
        }
    )


@app.post("/api/runtime-config", response_class=JSONResponse)
def api_runtime_config(
    background_tasks: BackgroundTasks,
    payload: dict[str, Any] = Body(...),
    lang: str = Cookie(DEFAULT_LANG),
):
    translations = load_translations(lang)

    def t_local(key: str) -> str:
        return translations.get(key, key)

    body = payload if isinstance(payload, dict) else {}
    if not str(body.get("docs_path") or "").strip() and not str(
        body.get("embedding_model") or ""
    ).strip():
        return JSONResponse(
            {"ok": False, "message": t_local("settings_embedding_model_invalid")},
            status_code=400,
        )
    try:
        result, changed = apply_runtime_settings_update(body)
    except _InvalidDocsPath:
        return _folder_error(lang)
    except ValueError:
        return JSONResponse(
            {"ok": False, "message": t_local("settings_embedding_model_invalid")},
            status_code=400,
        )
    if changed:
        background_tasks.add_task(
            run_reindex_job,
            trigger="runtime_config_change",
            correlation_id=get_current_correlation_id(),
        )
    message_parts: list[str] = []
    if result.get("docs_path"):
        message_parts.append(
            t_local("docs_path_updated").format(path=str(result.get("docs_path") or ""))
        )
    if result.get("embedding_model"):
        message_parts.append(
            t_local("settings_embedding_model_updated").format(
                model=str(result.get("embedding_model") or "")
            )
        )
    return JSONResponse(
        {
            "ok": True,
            "changed": changed,
            "docs_path": result.get("docs_path", get_docs_path_display()),
            "embedding_model": result.get("embedding_model", get_embedding_model_name()),
            "message": " ".join(part for part in message_parts if part),
            "app": get_app_meta(),
            "index": {"status": get_index_status_meta()[0]},
        }
    )


@app.get("/api/fs/dirs", response_class=JSONResponse)
def api_fs_dirs(path: str | None = None, lang: str = Cookie(DEFAULT_LANG)):
    translations = load_translations(lang)

    def t_local(key: str) -> str:
        return translations.get(key, key)

    try:
        payload = list_browsable_directories(path)
    except Exception as exc:  # noqa: BLE001
        logging.exception("Failed to list directories for picker: %s", exc)
        return JSONResponse(
            {"ok": False, "message": t_local("docs_browser_error")},
            status_code=500,
        )
    payload["ok"] = True
    return JSONResponse(payload)


@app.get("/api/profile/custom-roles", response_class=JSONResponse)
def api_profile_custom_roles():
    return JSONResponse({"ok": True, "custom_roles": get_server_custom_roles()})


@app.get("/api/profile/custom-roles/export", response_class=JSONResponse)
def api_profile_custom_roles_export():
    profile = get_server_profile()
    payload = {
        "ok": True,
        "custom_roles": profile["custom_roles"],
        "profile": profile,
    }
    response = JSONResponse(payload)
    response.headers["Content-Disposition"] = (
        'attachment; filename="localrag-custom-roles.json"'
    )
    return response


def _profile_json_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("Duplicate profile field")
    return fields


@app.post("/api/profile/custom-roles", response_class=JSONResponse)
async def api_profile_custom_roles_save(
    request: Request,
    lang: str = Cookie(DEFAULT_LANG),
):
    translations = load_translations(lang)

    def t_local(key: str) -> str:
        return translations.get(key, key)

    try:
        payload = json.loads(await request.body(), object_pairs_hook=_profile_json_object)
        if not isinstance(payload, dict):
            raise ValueError("Expected profile object")
        custom_roles = await asyncio.to_thread(set_server_custom_roles, payload.get("custom_roles"))
    except (ValueError, RecursionError):
        return JSONResponse({"ok": False, "message": t_local("settings_custom_roles_import_invalid")}, status_code=422)
    except (OSError, RuntimeError):
        logging.error("Failed to save server profile")
        return JSONResponse({"ok": False, "message": t_local("server_request_failed")}, status_code=500)
    return JSONResponse(
        {
            "ok": True,
            "custom_roles": custom_roles,
            "message": t_local("settings_custom_roles_saved"),
        }
    )


@app.post("/api/lang")
def api_lang(lang: str, response: Response):
    target_lang = lang if lang in LANGS else DEFAULT_LANG
    translations = load_translations(target_lang)

    def t_local(key: str):
        return translations.get(key, key)

    if lang not in LANGS:
        return {
            "ok": False,
            "error": t_local("error_prefix") + f"Invalid language: {lang}",
        }
    response.set_cookie("lang", target_lang)
    return {"lang": target_lang, "ok": True}


@app.post("/api/lang_switch", response_class=HTMLResponse)
async def api_lang_switch(request: Request):
    payload_lang = None
    # Try JSON payload first (hx-vals can be converted to JSON via JS helpers)
    try:
        body = await request.json()
        if isinstance(body, dict):
            payload_lang = body.get("lang")
    except Exception:
        pass

    if payload_lang is None:
        form = await request.form()
        payload_lang = form.get("lang") or request.query_params.get("lang")

    target_lang = payload_lang if payload_lang in LANGS else DEFAULT_LANG
    if server_settings.mode != "web":
        return await asyncio.to_thread(server_query_page, request, target_lang, fragment=True)
    translations = load_translations(target_lang)
    session_id = ensure_session_id(request.cookies.get(HISTORY_COOKIE_NAME))

    def t_local(key: str):
        return translations.get(key, key)

    try:
        response = templates.TemplateResponse(
            request,
            "main_content.html",
            {
            "request": request,
            "lang": target_lang,
            "html_lang": SEO_LOCALE_META[target_lang]["html_lang"],
            "t": t_local,
            "top_k": server_default_top_k(),
            "max_top_k": server_settings.max_top_k,
            "index_status_code": get_index_status_meta()[0],
            "app_meta": get_app_meta(),
                "role_prompt_defaults_by_lang": get_all_role_prompt_defaults(),
                "language_labels": get_language_labels(t_local),
                "role_image_catalog": get_role_image_catalog(t_local),
            "default_role_definitions": get_default_role_definitions(t_local),
            "embedding_model_catalog": [
                str(item.get("name") or "").strip()
                for item in RECOMMENDED_EMBEDDING_MODEL_CATALOG
                if str(item.get("name") or "").strip()
            ],
                "server_profile": get_server_profile(),
                "settings_i18n": get_settings_i18n(t_local),
                "model_manager_i18n": get_model_manager_i18n(t_local),
            },
        )
        response.set_cookie("lang", target_lang)
        response.set_cookie(
            HISTORY_COOKIE_NAME,
            session_id,
            httponly=True,
            samesite="lax",
        )
        return response
    except Exception as exc:  # noqa: BLE001
        fallback = load_translations(DEFAULT_LANG)

        def t_fallback(key: str):
            return fallback.get(key, key)

        message = f'{t_fallback("error_prefix")}{exc}'
        return HTMLResponse(
            f'<script>showAlert({json.dumps(message)}, "error", 5000);</script>'
            f'<div style="color:red;">{html.escape(message)}</div>',
            status_code=500,
        )


server_runtime = ServerRuntime(server_settings, sys.modules[__name__])
install_api(app, server_runtime)
app.add_middleware(ServerBoundary, settings=server_settings, keys=server_keys,
                   normalize_request_id=normalize_correlation_id, on_rejection=record_http_outcome)


if __name__ == "__main__":
    uvicorn.run(
        app,
        host=os.environ.get("LOCALRAG_HOST", "127.0.0.1"),
        port=int(os.environ.get("PORT", "7860")),
        reload=False,
        workers=1,
    )
