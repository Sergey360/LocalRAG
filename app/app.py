import codecs
import hashlib
import json
import logging
import os
import re
import stat
import subprocess
import sys
import tempfile
import threading
import importlib
import time
import uuid
from array import array
from bisect import bisect_right
from collections import Counter, defaultdict
from itertools import islice
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any, Dict, List

import requests
from langchain_community.document_loaders import (
    Docx2txtLoader,
    PyPDFLoader,
    TextLoader,
)
from langchain_text_splitters import RecursiveCharacterTextSplitter
from langchain_community.vectorstores import FAISS
from langchain_core.embeddings import Embeddings
from langchain_core.documents import Document
from watchdog.events import FileSystemEventHandler
from watchdog.observers import Observer
from localrag.adapters.model_api import AnswerAPI, EmbeddingAPI
from localrag.adapters.ollama import (
    OllamaBackend,
    build_ollama_generate_payload as build_ollama_generate_payload,
    should_disable_thinking as should_disable_thinking,
)
from localrag.domain.errors import AnswerProviderError, IndexNotReady, ServiceError
from localrag.domain.models import AnswerResult, ContextPreview
from localrag.runtime.execution import query_timings, remaining_query_time
from localrag.runtime.settings import DEFAULT_LLM_MODEL, LIGHT_LLM_MODEL, ModelAPI, allowed_models_from_env
from localrag.services.sources import (
    CorpusStore, SourceChanged, corpus_relative_path, relative_source, source_label, source_refs, source_version,
)
from localrag.runtime.query_evidence import capture_result, finish_result, unavailable, validate_budget


# -------------------- Paths / Config --------------------
BASE_DIR = Path(__file__).resolve().parent
SERVER_MODE = os.environ.get("LOCALRAG_MODE", "web") in {"server", "api-only"}
DOCS_PATH_RAW = os.environ.get("LOCALRAG_DOCS_ROOT") or os.environ.get("DOCS_PATH") or os.environ.get("PDF_PATH") or "./files"
INDEX_PATH = Path(os.environ.get("INDEX_PATH", "./vectorstore")).resolve()
HOST_DOCS_PATH_RAW = os.environ.get("HOST_DOCS_PATH") or ""
HOST_FS_ROOT = os.environ.get("HOST_FS_ROOT", "C:/").strip().replace("\\", "/")
HOST_FS_MOUNT = Path(os.environ.get("HOST_FS_MOUNT", "/hostfs/c")).resolve()
APP_STATE_FILE = INDEX_PATH / "app_state.json"
INDEX_METADATA_FILE = INDEX_PATH / "index.meta.json"
INDEX_PAYLOAD_FILES = ("index.faiss", "index.pkl")
OLLAMA_BASE_URL = os.environ.get("OLLAMA_BASE_URL", "http://ollama:11434").rstrip("/")
answer_api = ModelAPI.from_env("answer")
embedding_api = ModelAPI.from_env("embedding")
model_backend = AnswerAPI(answer_api) if answer_api else OllamaBackend(OLLAMA_BASE_URL, requests)
DEFAULT_EMBED_MODEL = "intfloat/multilingual-e5-large"
EMBEDDING_ADAPTER_VERSION = 2

LLM_MODEL_NAME = (
    os.environ.get("LLM_MODEL")
    or os.environ.get("OLLAMA_MODEL")
    or os.environ.get("MODEL_NAME")
    or DEFAULT_LLM_MODEL
)
MODEL_NAME = LLM_MODEL_NAME if answer_api else os.environ.get("MODEL_NAME") or LLM_MODEL_NAME
DEFAULT_MODEL = LLM_MODEL_NAME
# Server applies its live admin policy after fetching the provider catalogue.
WEB_API_MODELS = allowed_models_from_env(DEFAULT_MODEL) if answer_api and not SERVER_MODE else None
MODEL_PREFERENCE_ORDER = [
    LLM_MODEL_NAME,
    DEFAULT_LLM_MODEL,
    LIGHT_LLM_MODEL,
    "qwen3.5:9b",
    "qwen3.5:4b",
    "gemma4:12b",
    "granite4.2:8b",
    "qwen3.8:27b",
    "qwen4:35b-a3b",
    "qwen3.6:27b",
    "qwen3:14b",
    "gemma3:12b",
    "qwen2.5:14b",
    "aya-expanse:8b",
    "qwen2.5:7b-instruct",
    "phi3:mini",
]

EMBED_MODEL_NAME = (
    os.environ.get("EMBED_MODEL")
    or os.environ.get("EMBEDDINGS_MODEL_NAME")
    or DEFAULT_EMBED_MODEL
)

PDF_OCR = os.environ.get("LOCALRAG_PDF_OCR", "0") == "1"
DEFAULT_TOP_K = int(os.environ.get("TOP_K", "8"))
MAX_CONTEXT_DISPLAY_CHARS = int(os.environ.get("MAX_CONTEXT_DISPLAY_CHARS", "2000"))
MIN_VECTOR_CANDIDATES = int(os.environ.get("MIN_VECTOR_CANDIDATES", "40"))
MAX_VECTOR_CANDIDATES = int(os.environ.get("MAX_VECTOR_CANDIDATES", "120"))
MIN_LEXICAL_TERM_LEN = int(os.environ.get("MIN_LEXICAL_TERM_LEN", "2"))
LOW_SIGNAL_PDF_QUALITY_THRESHOLD = float(
    os.environ.get("LOW_SIGNAL_PDF_QUALITY_THRESHOLD", "0.33")
)
DOC_SCAN_LIMIT = int(os.environ.get("DOC_SCAN_LIMIT", "12000"))
QUERY_TOKEN_RE = re.compile(
    r"[0-9A-Za-z"
    r"\u0400-\u04ff"
    r"\u0590-\u05ff"
    r"\u4e00-\u9fff]+"
)
PDF_DATE_TIME_FIELD_RE = re.compile(
    r"(?P<label>[^\W\d_]{3,}(?: [^\W\d_]+)*)(?: ?[:：–—-] ?| )"
    r"(?:(?:[01]?\d|2[0-3]):[0-5]\d|\d{1,2}[./-]\d{1,2}[./-]\d{4}|\d{4}-\d{2}-\d{2})\.?"
)
QUERY_STOPWORDS = {
    "a",
    "an",
    "and",
    "are",
    "de",
    "do",
    "does",
    "een",
    "en",
    "het",
    "how",
    "in",
    "is",
    "li",
    "na",
    "naar",
    "no",
    "of",
    "on",
    "or",
    "the",
    "to",
    "waar",
    "wat",
    "when",
    "where",
    "who",
    "why",
    "в",
    "во",
    "где",
    "до",
    "для",
    "и",
    "из",
    "или",
    "как",
    "какая",
    "какие",
    "какой",
    "когда",
    "кто",
    "куда",
    "ли",
    "на",
    "но",
    "о",
    "об",
    "от",
    "по",
    "почему",
    "с",
    "что",
    "это",
}
SOURCE_MATCH_STOPWORDS = QUERY_STOPWORDS | {
    "автор",
    "автора",
    "глава",
    "главы",
    "году",
    "год",
    "класс",
    "класса",
    "классе",
    "книги",
    "книга",
    "пособие",
    "пособия",
    "предназначен",
    "предназначена",
    "предназначено",
    "согласно",
    "средней",
    "учебник",
    "учебника",
    "учебное",
    "учителя",
    "школа",
    "школы",
}
QUOTED_SPAN_RE = re.compile(r"[«\"](?P<value>[^«»\"]{2,160})[»\"]")
SOURCE_HEADER_YEAR_RE = re.compile(r"\b(1[0-9]{3}|20[0-9]{2})\b")
SOURCE_HEADER_CLASS_RE = re.compile(r"\b(\d+)\s*класс\b", re.IGNORECASE)
SOURCE_HEADER_PART_RE = re.compile(r"\bчасть\s+([ivxlcdm\d]+)\b", re.IGNORECASE)
SUPPORTED_EXTENSIONS = {
    ".txt",
    ".pdf",
    ".docx",
    ".md",
    ".htm",
    ".html",
    ".py",
    ".js",
    ".json",
    ".csv",
    ".yml",
    ".yaml",
}
_ollama_request_id_provider = None
_ollama_request_observer = None


def set_ollama_request_id_provider(provider) -> None:
    global _ollama_request_id_provider
    _ollama_request_id_provider = provider


def set_ollama_request_observer(observer) -> None:
    global _ollama_request_observer
    _ollama_request_observer = observer


def get_ollama_request_headers() -> dict[str, str] | None:
    if _ollama_request_id_provider is None:
        return None
    try:
        request_id = str(_ollama_request_id_provider() or "").strip()
    except Exception:
        request_id = ""
    if not request_id:
        return None
    return {"X-Request-ID": request_id}


def observe_ollama_request(
    endpoint: str,
    outcome: str,
    duration_seconds: float,
    *,
    model_name: str = "",
    error_type: str = "",
    generation_phase: str | None = None,
    usage: dict[str, int] | None = None,
) -> None:
    if _ollama_request_observer is None:
        return
    try:
        generation = {"generation_phase": generation_phase, "usage": usage} if generation_phase else {}
        _ollama_request_observer(
            endpoint,
            outcome,
            duration_seconds,
            model_name=model_name,
            error_type=error_type,
            **generation,
        )
    except Exception:
        return

# -------------------- i18n --------------------


def load_translations(lang: str) -> Dict[str, str]:
    locale_file = BASE_DIR / "locales" / f"{lang}.json"
    if locale_file.exists():
        with open(locale_file, "r", encoding="utf-8") as f:
            return json.load(f)
    with open(BASE_DIR / "locales" / "en.json", "r", encoding="utf-8") as f:
        return json.load(f)


translations = load_translations("en")
current_language = "en"

# Localized status handling
index_status_code = "loading"  # loading, ready_loaded, indexing, build_failed, ready_ask, no_documents, saved_failed, changes_detected
index_status_params: Dict[str, str] = {}


def _normalize_host_path(value: str) -> str:
    return str(value or "").strip().replace("\\", "/")


def _display_host_path(value: str) -> str:
    normalized = _normalize_host_path(value)
    windows_match = re.match(r"^([A-Za-z]):/(.*)$", normalized)
    if not windows_match:
        return normalized
    remainder = windows_match.group(2).replace("/", "\\")
    if remainder:
        return f"{windows_match.group(1).upper()}:\\{remainder}"
    return f"{windows_match.group(1).upper()}:\\"


def _host_path(value: str):
    return PureWindowsPath(value) if PureWindowsPath(value).drive else PurePosixPath(value)


def resolve_docs_paths(raw_value: str | None = None) -> tuple[Path, str]:
    candidate = _normalize_host_path(raw_value or HOST_DOCS_PATH_RAW or DOCS_PATH_RAW)
    if HOST_FS_ROOT and HOST_FS_MOUNT.is_dir():
        # The mount may start at a folder, a whole drive or a POSIX path.
        # Interpret the host path even when the caller runs in a Linux container.
        root = _host_path(HOST_FS_ROOT)
        path = _host_path(candidate)
        if root.is_absolute() and path.is_relative_to(root):
            resolved = HOST_FS_MOUNT.joinpath(*path.relative_to(root).parts).resolve()
        else:
            # Existing installations may use the internal path explicitly.
            resolved = Path(candidate).expanduser().resolve()
        if not resolved.is_relative_to(HOST_FS_MOUNT):
            raise ValueError("Select a folder inside the mounted directory.")
        return resolved, _display_host_path(candidate)
    return Path(candidate).expanduser().resolve(), _display_host_path(candidate)


def load_runtime_state() -> Dict[str, Any]:
    try:
        data = json.loads(APP_STATE_FILE.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except Exception:
        logging.warning("Failed to read runtime state")
        return {}
    if not isinstance(data, dict):
        logging.warning("Failed to read runtime state")
        return {}
    prepared = data.get("prepared_embedding_models", [])
    if not isinstance(prepared, list) or not all(isinstance(item, str) for item in prepared):
        logging.warning("Invalid prepared model list in runtime state")
        data.pop("prepared_embedding_models", None)
    # Keep diagnostics for an existing file, but only Web owns these preferences.
    return {} if SERVER_MODE else data


def _web_folder_scope() -> str:
    """Only reuse a Web folder selected for the same destinations and document settings."""
    if SERVER_MODE or not (answer_api or embedding_api):
        return ""
    settings = (
        answer_api.base_url if answer_api else "",
        embedding_api.base_url if embedding_api else "",
        HOST_DOCS_PATH_RAW, DOCS_PATH_RAW, HOST_FS_ROOT, str(HOST_FS_MOUNT),
    )
    return hashlib.sha256(json.dumps(settings).encode()).hexdigest()


def save_runtime_state() -> None:
    if SERVER_MODE:
        return
    APP_STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "docs_path_display": _current_docs_path_display,
        # Do not replace a saved local preference with the operator's remote ID.
        "embedding_model": _initial_state.get("embedding_model") if embedding_api else _current_embed_model_name,
        "embedding_adapter_version": EMBEDDING_ADAPTER_VERSION,
        "prepared_embedding_models": sorted(_prepared_embedding_models),
    }
    if _folder_scope:
        # Keep the original local selection for when the operator disables APIs.
        payload["docs_path_display"] = _initial_state.get("docs_path_display")
        payload["model_api_folder"] = {"scope": _folder_scope, "path": _current_docs_path_display}
    APP_STATE_FILE.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )


# Configure the file before a malformed state can make logging.warning()
# install the default stderr handler and suppress later INFO events.
logging.basicConfig(
    filename=str(BASE_DIR / "localrag.log"),
    encoding="utf-8",
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
)

_initial_state = load_runtime_state()
_folder_scope = _web_folder_scope()
if SERVER_MODE:
    DOCS_PATH = Path(DOCS_PATH_RAW).resolve()
    DOCS_PATH_DISPLAY = str(DOCS_PATH)
else:
    _saved_folder = _initial_state.get("docs_path_display")
    if _folder_scope:
        _selection = _initial_state.get("model_api_folder")
        _saved_folder = (_selection.get("path") if isinstance(_selection, dict)
                         and _selection.get("scope") == _folder_scope else None)
    try:
        DOCS_PATH, DOCS_PATH_DISPLAY = resolve_docs_paths(_saved_folder)
    except ValueError:
        # A saved folder can cease to be mounted after a Compose change.
        if not _saved_folder:
            raise
        DOCS_PATH, DOCS_PATH_DISPLAY = resolve_docs_paths()
_current_embed_model_name = str(EMBED_MODEL_NAME if SERVER_MODE or embedding_api else
                              (_initial_state.get("embedding_model") or EMBED_MODEL_NAME)).strip()
_prepared_embedding_models = {
    item.strip() for item in _initial_state.get("prepared_embedding_models", []) if item.strip()
}
_current_docs_path = DOCS_PATH
_current_docs_path_display = DOCS_PATH_DISPLAY


def t(key: str) -> str:
    return translations.get(key, key)


def set_index_status(code: str, **params):
    global index_status_code, index_status_params
    index_status_code = code
    index_status_params = params


def get_docs_path() -> Path:
    return _current_docs_path


def get_docs_path_display() -> str:
    return _current_docs_path_display


def get_default_docs_path_display() -> str:
    return _display_host_path(HOST_DOCS_PATH_RAW or DOCS_PATH_RAW)


def get_embedding_model_name() -> str:
    return _current_embed_model_name


def get_default_embedding_model_name() -> str:
    return EMBED_MODEL_NAME


def normalize_embedding_model_name(raw_value: str | None) -> str:
    return str(raw_value or "").strip()


def get_embedding_runtime_info() -> Dict[str, object]:
    info: Dict[str, object] = {
        "device": "cpu",
        "cuda_available": False,
        "cuda_device_count": 0,
        "cuda_device_name": "",
        "model_loaded": False,
        "model_device": "",
        "adapter_version": EMBEDDING_ADAPTER_VERSION,
    }
    if embedding_api:
        info["device"] = "api"
        return info
    try:
        import torch

        cuda_available = bool(torch.cuda.is_available())
        info["cuda_available"] = cuda_available
        info["cuda_device_count"] = int(torch.cuda.device_count())
        if cuda_available:
            info["device"] = "cuda"
            info["cuda_device_name"] = str(torch.cuda.get_device_name(0))
        model_device = get_loaded_embedding_device()
        if model_device:
            info["model_loaded"] = True
            info["model_device"] = model_device
            if str(model_device).startswith("cuda"):
                info["device"] = "cuda"
            else:
                info["device"] = "cpu"
    except Exception:
        return info
    return info


def import_nvml_module():
    try:
        return importlib.import_module("pynvml")
    except ImportError:
        return None


def get_loaded_embedding_device() -> str:
    with embeddings_lock:
        cached_embeddings = _cached_embeddings
    if cached_embeddings is None:
        return ""

    client = getattr(cached_embeddings, "_client", None) or getattr(
        cached_embeddings, "client", None
    )
    if client is None:
        return ""

    try:
        first_param = next(client.parameters())
        return str(first_param.device)
    except Exception:
        pass

    target_device = getattr(client, "_target_device", None)
    if target_device is None:
        return ""
    return str(target_device)


def clear_persisted_index() -> None:
    for filename in (*INDEX_PAYLOAD_FILES, INDEX_METADATA_FILE.name):
        target = INDEX_PATH / filename
        try:
            target.unlink()
        except FileNotFoundError:
            continue


def clear_cached_embeddings() -> None:
    global _cached_embeddings
    with embeddings_lock:
        _cached_embeddings = None


def remember_prepared_embedding_model(raw_value: str) -> str:
    model_name = normalize_embedding_model_name(raw_value)
    if not model_name:
        raise ValueError("Embedding model name is required.")
    _prepared_embedding_models.add(model_name)
    save_runtime_state()
    return model_name


def _resolve_embedding_local_path(raw_value: str) -> Path | None:
    candidate = normalize_embedding_model_name(raw_value)
    if not candidate:
        return None
    path = Path(candidate).expanduser()
    if path.exists():
        return path.resolve()
    return None


def _directory_has_embedding_artifacts(path: Path) -> bool:
    markers = (
        "modules.json",
        "sentence_bert_config.json",
        "config_sentence_transformers.json",
        "1_Pooling/config.json",
    )
    return any((path / marker).exists() for marker in markers)


def _scan_cached_embedding_models() -> set[str]:
    try:
        from huggingface_hub import scan_cache_dir

        cache_info = scan_cache_dir()
    except Exception:
        return set()

    cached: set[str] = set()
    for repo in getattr(cache_info, "repos", []) or []:
        repo_id = str(getattr(repo, "repo_id", "") or "").strip()
        if not repo_id:
            continue
        for revision in getattr(repo, "revisions", []) or []:
            snapshot_path = getattr(revision, "snapshot_path", None)
            if snapshot_path and _directory_has_embedding_artifacts(Path(snapshot_path)):
                cached.add(repo_id)
                break
    return cached


def is_embedding_model_available_locally(raw_value: str) -> bool:
    model_name = normalize_embedding_model_name(raw_value)
    if not model_name:
        return False
    if _resolve_embedding_local_path(model_name):
        return True
    if model_name in _prepared_embedding_models:
        return True
    return model_name in _scan_cached_embedding_models()


def list_available_embedding_models() -> list[dict[str, str]]:
    if embedding_api:
        return [{"name": get_embedding_model_name(), "source": "api", "path": ""}]
    names = set(_prepared_embedding_models)
    names.update(_scan_cached_embedding_models())

    current_model = normalize_embedding_model_name(get_embedding_model_name())
    if current_model and is_embedding_model_available_locally(current_model):
        names.add(current_model)

    available: list[dict[str, str]] = []
    for model_name in sorted(names, key=str.lower):
        local_path = _resolve_embedding_local_path(model_name)
        available.append(
            {
                "name": model_name,
                "source": "local_path" if local_path else "cache",
                "path": str(local_path) if local_path else "",
            }
        )
    return available


def get_embedding_client_options(model_name: str, device: str) -> Dict[str, Any]:
    normalized = normalize_embedding_model_name(model_name)
    model_kwargs: Dict[str, Any] = {"device": device}
    encode_kwargs: Dict[str, Any] = {"normalize_embeddings": True}
    query_encode_kwargs: Dict[str, Any] = {"normalize_embeddings": True}

    if normalized == "intfloat/multilingual-e5-large":
        encode_kwargs["prompt"] = "passage: "
        query_encode_kwargs["prompt"] = "query: "
    elif normalized == "Qwen/Qwen3-Embedding-0.6B":
        query_encode_kwargs["prompt_name"] = "query"
    elif normalized == "Alibaba-NLP/gte-multilingual-base":
        model_kwargs["trust_remote_code"] = True
    elif normalized == "google/embeddinggemma-300m":
        encode_kwargs["prompt"] = "title: none | text: "
        query_encode_kwargs["prompt"] = "task: search result | query: "

    return {
        "model_name": normalized,
        "model_kwargs": model_kwargs,
        "encode_kwargs": encode_kwargs,
        "query_encode_kwargs": query_encode_kwargs,
    }


def _build_embeddings_client(model_name: str) -> Embeddings:
    import torch
    from langchain_huggingface import HuggingFaceEmbeddings

    device = "cuda" if torch.cuda.is_available() else "cpu"
    return HuggingFaceEmbeddings(**get_embedding_client_options(model_name, device))


def get_embedding_index_metadata() -> Dict[str, Any]:
    metadata = {
        "embedding_model": get_embedding_model_name(),
        "embedding_adapter_version": EMBEDDING_ADAPTER_VERSION,
        "docs_root": str(get_docs_path().resolve()),
    }
    if PDF_OCR:
        metadata["pdf_ocr"] = "tesseract-rus+eng-v1"
    if embedding_api:
        # Keep the existing local snapshot identity. Changing a key alone does
        # not change the embedding space. Never store the URL in the index.
        endpoint = hashlib.sha256(embedding_api.base_url.encode()).hexdigest()
        metadata["embedding_adapter_version"] = "openai-v1:" + endpoint
    # Different host folders can share the same in-container path. The bind
    # identifies that folder, without tying the search index to the answer API.
    bind = os.environ.get("LOCALRAG_CORPUS_BIND") if SERVER_MODE else None
    if not SERVER_MODE and HOST_FS_ROOT and get_docs_path().is_relative_to(HOST_FS_MOUNT):
        bind = HOST_FS_ROOT
    if bind:
        metadata["corpus_bind_sha256"] = hashlib.sha256(str(PurePosixPath(bind)).encode()).hexdigest()
    return metadata


def _index_snapshot_sha256(directory: Path, metadata: dict) -> str:
    # Detect accidental mixed restores in trusted storage. Never take paths from metadata.
    fields = ("index_revision", "docs_root", "embedding_model", "embedding_adapter_version")
    identity = {key: metadata[key] for key in fields}
    for key in ("corpus_bind_sha256", "pdf_ocr"):
        if key in metadata:
            identity[key] = metadata[key]
    digest = hashlib.sha256(json.dumps(identity, sort_keys=True, separators=(",", ":")).encode())
    for name in INDEX_PAYLOAD_FILES:
        path = directory / name
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or not info.st_size:
            raise OSError("Expected a nonempty index file")
        payload = hashlib.sha256()
        with path.open("rb") as stream:
            while chunk := stream.read(1024 * 1024):
                payload.update(chunk)
        digest.update(payload.digest())
    return digest.hexdigest()


def write_embedding_index_metadata(index_revision: str | None = None, *, directory: Path | None = None) -> None:
    destination = INDEX_METADATA_FILE if directory is None else directory / INDEX_METADATA_FILE.name
    destination.parent.mkdir(parents=True, exist_ok=True)
    metadata = {**get_embedding_index_metadata(), "index_revision": index_revision or f"idx_{uuid.uuid4().hex}"}
    if SERVER_MODE:
        metadata["index_snapshot_sha256"] = _index_snapshot_sha256(destination.parent, metadata)
    destination.write_text(
        json.dumps(metadata, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )


class _IndexSourceError(ValueError):
    """Source validation failed before the live index was touched."""


def _require_corpus_entry(root: str | Path) -> None:
    # A missing NAS mount may leave a readable but empty mount point.
    with os.scandir(root) as entries:
        if next(entries, None) is None:
            raise ValueError("Empty document directory")


def _persist_vectorstore(store: FAISS, expected_sources: set[str]) -> None:
    INDEX_PATH.mkdir(parents=True, exist_ok=True)
    if not SERVER_MODE:
        INDEX_METADATA_FILE.unlink(missing_ok=True)
        store.save_local(str(INDEX_PATH))
        write_embedding_index_metadata(store._localrag_revision)
        return

    # Prepare on the same filesystem. Only the last replacement authorizes reload.
    with tempfile.TemporaryDirectory(dir=INDEX_PATH, prefix=".rebuild-", ignore_cleanup_errors=True) as tmp:
        stage = Path(tmp)
        store.save_local(str(stage))
        write_embedding_index_metadata(store._localrag_revision, directory=stage)
        # Embedding and saving can take a long time. Apply the reload checks
        # to the finished store while the previous revision is still intact.
        try:
            _require_corpus_entry(get_docs_path().resolve())
            sources = _sources_from_vectordb(store)
        except (OSError, ValueError, RuntimeError) as exc:
            raise _IndexSourceError("Cannot verify index sources") from exc
        if not sources or sources != expected_sources:
            raise _IndexSourceError("Index sources changed during rebuild")
        INDEX_METADATA_FILE.unlink(missing_ok=True)
        for name in INDEX_PAYLOAD_FILES:
            (stage / name).replace(INDEX_PATH / name)
        (stage / INDEX_METADATA_FILE.name).replace(INDEX_METADATA_FILE)


def _matching_index_metadata() -> dict | None:
    try:
        metadata = json.loads(INDEX_METADATA_FILE.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except Exception:
        logging.warning("Failed to read vector index metadata")
        return None
    if not isinstance(metadata, dict):
        return None
    expected = get_embedding_index_metadata()
    if any(key in metadata and key not in expected for key in ("corpus_bind_sha256", "pdf_ocr")):
        return None
    if any(metadata.get(key) != value for key, value in expected.items()):
        return None
    return metadata


def persisted_index_matches_embedding_config() -> bool:
    return _matching_index_metadata() is not None


def prepare_embedding_model_artifact(raw_value: str) -> dict[str, object]:
    global _cached_embeddings

    if embedding_api:
        raise ValueError("API models cannot be downloaded.")
    model_name = normalize_embedding_model_name(raw_value)
    if not model_name:
        raise ValueError("Embedding model name is required.")

    embeddings = _build_embeddings_client(model_name)
    vector = embeddings.embed_query("embedding health check")
    remember_prepared_embedding_model(model_name)

    if model_name == get_embedding_model_name():
        with embeddings_lock:
            _cached_embeddings = embeddings

    return {
        "model": model_name,
        "vector_size": len(vector) if hasattr(vector, "__len__") else 0,
        "model_device": get_loaded_embedding_device(),
    }


def set_docs_path(raw_value: str) -> str:
    global _current_docs_path, _current_docs_path_display, vectordb, indexed_file_count, needs_reindex

    if SERVER_MODE:
        raise ValueError("Server corpus is configured by the operator.")
    new_path, new_display = resolve_docs_paths(raw_value)
    # A folder selection must never create a mistyped path or discard a good
    # index when the directory is missing or unreadable. Empty folders are valid.
    with os.scandir(new_path) as entries:
        next(entries, None)
    # A failed API call must allow a return to the previous folder. Snapshot
    # metadata checks the root before reading any vectors from disk.
    if not embedding_api:
        clear_persisted_index()
    _doc_feature_cache.clear()
    with index_lock:
        _current_docs_path = new_path
        _current_docs_path_display = new_display
        vectordb = None
        indexed_file_count = 0
        needs_reindex = True
        pending_changes.clear()
        set_index_status("changes_detected", preview=new_display)
    save_runtime_state()
    return new_display


def set_embedding_model(raw_value: str) -> str:
    global _current_embed_model_name, vectordb, indexed_file_count, needs_reindex

    model_name = str(raw_value or "").strip()
    if not model_name:
        raise ValueError("Embedding model name is required.")
    if model_name == _current_embed_model_name:
        return model_name
    if embedding_api:
        raise ValueError("The embedding model is configured by the operator.")

    clear_persisted_index()
    clear_cached_embeddings()
    _doc_feature_cache.clear()
    with index_lock:
        _current_embed_model_name = model_name
        vectordb = None
        indexed_file_count = 0
        needs_reindex = True
        pending_changes.clear()
        set_index_status("changes_detected", preview=model_name)
    save_runtime_state()
    return model_name


def _container_path_to_display(path: Path) -> str:
    resolved = path.resolve()
    host_mount = HOST_FS_MOUNT.resolve()
    try:
        relative = resolved.relative_to(host_mount)
    except ValueError:
        return str(resolved)
    root_display = _display_host_path(HOST_FS_ROOT)
    host = _host_path(root_display)
    if not relative.parts and host.is_absolute():
        return root_display
    return str(host.joinpath(*relative.parts)) if host.is_absolute() else str(resolved)


def list_browsable_directories(raw_value: str | None = None) -> Dict[str, object]:
    if HOST_FS_ROOT and HOST_FS_MOUNT.is_dir():
        root_path, root_display = HOST_FS_MOUNT, _container_path_to_display(HOST_FS_MOUNT)
    else:
        root_path, root_display = resolve_docs_paths(HOST_FS_ROOT or DOCS_PATH_RAW)
    try:
        requested_path, requested_display = resolve_docs_paths(raw_value or root_display)
    except ValueError:
        requested_path, requested_display = root_path, root_display
    candidate = requested_path.resolve()

    try:
        candidate.relative_to(root_path)
    except ValueError:
        candidate = root_path

    while not candidate.exists() and candidate != root_path:
        candidate = candidate.parent

    if not candidate.exists():
        candidate = root_path
    if candidate.is_file():
        candidate = candidate.parent

    try:
        candidate.relative_to(root_path)
    except ValueError:
        candidate = root_path

    directories = []
    for item in sorted(candidate.iterdir(), key=lambda entry: entry.name.lower()):
        if not item.is_dir():
            continue
        directories.append(
            {
                "name": item.name,
                "path": _container_path_to_display(item),
            }
        )

    parent_path = None
    if candidate != root_path:
        parent_path = _container_path_to_display(candidate.parent)

    return {
        "root_path": root_display,
        "requested_path": requested_display,
        "path": _container_path_to_display(candidate),
        "parent_path": parent_path,
        "directories": directories,
    }


def get_localized_status() -> str:
    code = index_status_code
    params = index_status_params
    if code == "loading":
        return t("status_loading")
    if code == "ready_loaded":
        return t("status_ready_loaded")
    if code == "indexing":
        return t("status_indexing")
    if code == "build_failed":
        return t("status_build_failed").format(error=params.get("error", ""))
    if code == "ready_ask":
        return t("status_ready_ask")
    if code == "no_documents":
        return t("status_no_documents")
    if code == "saved_failed":
        return t("status_saved_failed")
    if code == "changes_detected":
        base = t("status_changes_detected")
        preview = params.get("preview")
        if preview:
            base += "\n\n" + t("status_pending_prefix").format(preview=preview)
        return base
    return code


def get_index_status_meta() -> tuple[str, Dict[str, str]]:
    with index_lock:
        return index_status_code, dict(index_status_params)


# -------------------- Setup --------------------
if not SERVER_MODE:
    get_docs_path().mkdir(parents=True, exist_ok=True)
INDEX_PATH.mkdir(parents=True, exist_ok=True)

index_lock = threading.Lock()
embeddings_lock = threading.Lock()
set_index_status("loading")
needs_reindex = False
pending_changes: List[str] = []
_cached_embeddings = None
vectordb: FAISS | None = None
indexed_file_count = 0
DocumentKey = tuple[str, int | None, bool, str]
_doc_feature_cache: Dict[DocumentKey, Dict[str, object]] = {}


def _normalize_source_path(value, *, root: Path | None = None, expected_version=None) -> str | None:
    if root is not None:
        # Check the original components before resolving loader or snapshot paths.
        try:
            return corpus_relative_path(value, root, strict_io=True, require_file=True,
                                        expected_version=expected_version)
        except SourceChanged as exc:
            raise _IndexSourceError("Indexed document has changed") from exc
    if not value:
        return None
    try:
        return str(Path(value).resolve())
    except Exception:
        try:
            return str(Path(str(value)).resolve())
        except Exception:
            try:
                return str(value)
            except Exception:
                return None


def _require_current_sources() -> bool:
    # A previous Web index can predate the decision to send data to a provider.
    return SERVER_MODE or answer_api is not None or embedding_api is not None


def _indexed_sources(documents):
    # Share a check across chunks only within this pass. Retrieval rechecks paths.
    root = get_docs_path().resolve() if _require_current_sources() else None
    paths = {}
    for document in documents:
        metadata = getattr(document, "metadata", None)
        source = metadata.get("source") if isinstance(metadata, dict) else None
        version = metadata.get("_source_version") if isinstance(metadata, dict) else None
        if type(source) is str:
            if source not in paths:
                paths[source] = _normalize_source_path(source, root=root, expected_version=version)
            normalized = paths[source]
        else:
            normalized = _normalize_source_path(source, root=root, expected_version=version)
        if root is not None and normalized and version is None:
            raise _IndexSourceError("Missing document version in index")
        yield document, normalized or ""


def _sources_from_vectordb(store: FAISS | None) -> set[str]:
    docstore = getattr(store, "docstore", None)
    if docstore is None:
        return set()
    documents = []
    if hasattr(docstore, "_dict"):
        documents = docstore._dict.values()
    else:
        index_map = getattr(store, "index_to_docstore_id", {})
        if isinstance(index_map, dict):
            doc_ids = index_map.values()
        else:
            doc_ids = index_map or []
        for doc_id in doc_ids:
            if doc_id is None:
                continue
            try:
                document = docstore.search(doc_id)
            except Exception:
                continue
            if document is not None:
                documents.append(document)
    sources = {source for _, source in _indexed_sources(documents)}
    if _require_current_sources() and "" in sources:
        # Dropping only the name would leave its vectors in the loaded index.
        raise ValueError("Invalid source in index")
    sources.discard("")
    return sources


def _document_cache_key(document) -> DocumentKey:
    metadata = getattr(document, "metadata", {}) or {}
    source = str(metadata.get("source") or "")
    page = metadata.get("page")
    # Keep the original text reference. Different passages can have long
    # identical headings, including every chunk of a non-paginated source.
    return (source, page if type(page) is int else None,
            bool(metadata.get("synthetic_source_header")), str(document.page_content or ""))


def _document_source_key(document) -> tuple[str, int | None]:
    # The splitter copies these fields from its input. Comparing them needs no I/O.
    metadata = getattr(document, "metadata", {}) or {}
    return str(metadata.get("source") or ""), metadata.get("page")


def annotate_document_line_ranges(source_docs: List[object], split_docs: List[object]) -> None:
    """Map exact split offsets to one-based, inclusive source lines."""
    by_page = defaultdict(list)
    for document in split_docs:
        metadata = document.metadata
        metadata.pop("line_start", None)
        metadata.pop("line_end", None)
        if not metadata.get("synthetic_source_header"):
            by_page[_document_source_key(document)].append(document)

    for source in source_docs:
        # A filename header can have the same source and page as the PDF cover.
        metadata = getattr(source, "metadata", {}) or {}
        if metadata.get("synthetic_source_header"):
            continue
        chunks = by_page.pop(_document_source_key(source), None)
        if not chunks:
            continue
        text = source.page_content
        # Preserve offsets in the original text, including both characters of CRLF.
        # Build one compact lookup per page instead of rescanning every prefix.
        breaks = array("Q", (m.end() for m in re.finditer(r"\r\n?|\n", text)))
        for chunk in chunks:
            start = chunk.metadata.get("start_index")
            passage = chunk.page_content
            if type(start) is not int or start < 0 or not passage or not text.startswith(passage, start):
                continue
            chunk.metadata["line_start"] = 1 + bisect_right(breaks, start)
            chunk.metadata["line_end"] = 1 + bisect_right(breaks, start + len(passage) - 1)


def _source_location_parts(metadata):
    if metadata.get("synthetic_source_header"):
        return ["filename metadata"]
    parts = []
    page = metadata.get("page")
    if type(page) is int and page >= 0:
        parts.append(f"page {page + 1}")
    line_start = metadata.get("line_start")
    line_end = metadata.get("line_end")
    if type(line_start) is int and type(line_end) is int and 1 <= line_start <= line_end:
        if line_start == line_end:
            parts.append(f"line {line_start}")
        else:
            parts.append(f"lines {line_start}-{line_end}")
    return parts


def format_document_source_label(document, *, root: Path | None = None, source_file: str | None = None) -> str:
    metadata = getattr(document, "metadata", {}) or {}
    source = str(metadata.get("source") or "")
    if source_file is not None:
        source_display = source_file
    elif source:
        try:
            path = Path(source)
            if not path.is_absolute():
                path = (root if root is not None else get_docs_path()) / path
            source_display = _container_path_to_display(path)
        except Exception:
            source_display = source
    else:
        source_display = "[unknown source]"

    parts = [source_display, *_source_location_parts(metadata)]
    return "[" + " | ".join(parts) + "]"


def normalize_match_token(token: str) -> str:
    normalized = str(token or "").strip().lower()
    if len(normalized) < 5:
        return normalized
    if not re.search(r"[\u0400-\u04ff]", normalized):
        return normalized
    for suffix in (
        "иями",
        "ями",
        "ами",
        "ией",
        "ией",
        "ией",
        "ого",
        "ему",
        "ому",
        "ими",
        "ыми",
        "иях",
        "ях",
        "ах",
        "ию",
        "ью",
        "ия",
        "ья",
        "ий",
        "ый",
        "ой",
        "ей",
        "ам",
        "ям",
        "ом",
        "ем",
        "ов",
        "ев",
        "ую",
        "юю",
        "ая",
        "яя",
        "ое",
        "ее",
        "у",
        "ю",
        "а",
        "я",
        "е",
        "ы",
        "и",
        "о",
    ):
        if normalized.endswith(suffix) and len(normalized) - len(suffix) >= 4:
            return normalized[: -len(suffix)]
    return normalized


def normalize_match_text(text: str) -> str:
    normalized_tokens = [
        normalize_match_token(token)
        for token in QUERY_TOKEN_RE.findall(str(text or "").lower())
    ]
    return " ".join(token for token in normalized_tokens if token)


def _extract_terms(text: str, stopwords: set[str], *, min_length: int, min_digits: int) -> List[str]:
    terms: dict[str, None] = {}
    for token in QUERY_TOKEN_RE.findall(str(text or "").lower()):
        # Check the word as written before stemming (когда -> когд), and
        # still exclude inflected words whose stem is listed (автору -> автор).
        if token in stopwords:
            continue
        normalized = normalize_match_token(token)
        if normalized in stopwords:
            continue
        if len(normalized) >= (min_digits if normalized.isdigit() else min_length):
            terms[normalized] = None
    return list(terms)


def extract_query_terms(text: str) -> List[str]:
    return _extract_terms(text, QUERY_STOPWORDS, min_length=MIN_LEXICAL_TERM_LEN,
                          min_digits=MIN_LEXICAL_TERM_LEN)


def extract_source_match_terms(text: str) -> List[str]:
    return _extract_terms(text, SOURCE_MATCH_STOPWORDS, min_length=3, min_digits=4)


def _quoted_query(text: str) -> tuple[list[str], dict[str, str]]:
    phrases = {}
    files = {}
    for match in QUOTED_SPAN_RE.finditer(str(text or "")):
        value = match.group("value").strip()
        normalized = normalize_match_text(value)
        if value.lower().endswith(tuple(SUPPORTED_EXTENSIONS)):
            files[value] = normalized
        elif len(normalized) >= 2:
            phrases[normalized] = None
    return sorted(phrases, key=len, reverse=True), files


def extract_source_focus_terms(text: str) -> List[str]:
    return _extract_terms(text, SOURCE_MATCH_STOPWORDS, min_length=4, min_digits=2)


def extract_year_terms(text: str) -> List[str]:
    years: List[str] = []
    for match in SOURCE_HEADER_YEAR_RE.finditer(str(text or "")):
        year = match.group(1)
        if year not in years:
            years.append(year)
    return years


def extract_class_terms(text: str) -> List[str]:
    values: List[str] = []
    normalized = str(text or "").lower().replace("\u2013", "-")
    for match in re.finditer(r"\b(\d+(?:\s*-\s*\d+)?)\s*класс\w*\b", normalized):
        for value in re.split(r"\s*-\s*", match.group(1)):
            cleaned = value.strip()
            if cleaned and cleaned not in values:
                values.append(cleaned)
    return values


def extract_part_terms(text: str) -> List[str]:
    values: List[str] = []
    normalized = str(text or "").lower()
    for match in re.finditer(r"\bчаст[ьи]\s+([ivxlcdm\d]+)\b", normalized, re.IGNORECASE):
        cleaned = match.group(1).upper()
        if cleaned and cleaned not in values:
            values.append(cleaned)
    return values


def compute_text_quality_score(text: str) -> float:
    normalized = " ".join(str(text or "").split())
    if not normalized:
        return 0.0

    total = len(normalized)
    letters = sum(ch.isalpha() for ch in normalized)
    digits = sum(ch.isdigit() for ch in normalized)
    punctuation = sum(
        1 for ch in normalized if (not ch.isalnum()) and (not ch.isspace())
    )
    tokens = QUERY_TOKEN_RE.findall(normalized)
    single_char_tokens = sum(1 for token in tokens if len(token) == 1)
    avg_token_length = (
        sum(len(token) for token in tokens) / len(tokens) if tokens else 0.0
    )

    score = 0.0
    letters_ratio = letters / total
    digits_ratio = digits / total
    punctuation_ratio = punctuation / total
    single_char_ratio = (
        single_char_tokens / len(tokens) if tokens else 1.0
    )

    if letters_ratio >= 0.56:
        score += 0.34
    elif letters_ratio >= 0.42:
        score += 0.20

    if digits_ratio <= 0.18:
        score += 0.10
    elif digits_ratio >= 0.30:
        score -= 0.10

    if punctuation_ratio <= 0.16:
        score += 0.14
    elif punctuation_ratio >= 0.28:
        score -= 0.18

    if len(tokens) >= 12:
        score += 0.16
    elif len(tokens) >= 8:
        score += 0.08

    if avg_token_length >= 3.4:
        score += 0.16
    elif avg_token_length >= 2.6:
        score += 0.08
    else:
        score -= 0.08

    if single_char_ratio <= 0.34:
        score += 0.10
    elif single_char_ratio >= 0.55:
        score -= 0.12

    return max(0.0, min(1.0, score))


def is_low_signal_pdf_chunk(document) -> bool:
    metadata = getattr(document, "metadata", {}) or {}
    if bool(metadata.get("synthetic_source_header")):
        return False
    source = str(metadata.get("source") or "").lower()
    if not source.endswith(".pdf"):
        return False
    text = " ".join(str(document.page_content or "").split())
    if not text:
        return True
    quality = compute_text_quality_score(text)
    raw_tokens = QUERY_TOKEN_RE.findall(text)
    token_count = len(raw_tokens)
    meaningful_tokens = [
        token for token in raw_tokens if len(token) >= 4 and any(ch.isalpha() for ch in token)
    ]
    page = metadata.get("page")
    if isinstance(page, int) and page <= 1 and len(meaningful_tokens) >= 2 and quality >= 0.35:
        return False
    if len(text) < 40 and quality < 0.80:
        # A short timetable field can be mostly digits. Check the label
        # against the same cutoff without changing the indexed passage.
        field = PDF_DATE_TIME_FIELD_RE.fullmatch(text)
        if not field:
            return True
        quality = compute_text_quality_score(field["label"])
        if quality < 0.80:
            return True
    if token_count < 6 and quality < 0.70:
        return True
    if quality < LOW_SIGNAL_PDF_QUALITY_THRESHOLD:
        return True
    if token_count < 8 and quality < 0.45:
        return True
    return False


def get_document_features(document) -> Dict[str, object]:
    key = _document_cache_key(document)
    cached = _doc_feature_cache.get(key)
    if cached is not None:
        return cached

    metadata = getattr(document, "metadata", {}) or {}
    source = str(metadata.get("source") or "")
    source_name = Path(source).stem.lower()
    source_title_normalized = normalize_match_text(source_name)
    text = " ".join(str(document.page_content or "").split())
    # A generated header repeats the filename and adds labels such as "Файл".
    # Keep title and vector matches without counting the header as body text.
    synthetic = bool(metadata.get("synthetic_source_header"))
    lower_text = "" if synthetic else text.lower()
    page = metadata.get("page")
    chunk_index = metadata.get("chunk_index")
    features: Dict[str, object] = {
        "source": source,
        "source_name": source_name,
        "source_title_normalized": source_title_normalized,
        "source_terms": set(extract_source_match_terms(source_name)),
        "source_year_terms": set(extract_year_terms(source_name)),
        "source_class_terms": set(extract_class_terms(source_name)),
        "source_part_terms": set(extract_part_terms(source_name)),
        "lower_text": lower_text,
        "tokens": set(extract_query_terms(lower_text)),
        "quality": compute_text_quality_score(text),
        "is_early_pdf_chunk": not synthetic and source.lower().endswith(".pdf")
        and (
            (isinstance(page, int) and page <= 1)
            or (isinstance(chunk_index, int) and chunk_index <= 1)
        ),
    }
    _doc_feature_cache[key] = features
    return features


def iter_store_documents(store: FAISS):
    docstore = getattr(store, "docstore", None)
    if docstore is None:
        return []

    def rows():
        if hasattr(docstore, "_dict"):
            yield from docstore._dict.items()
            return
        index_map = getattr(store, "index_to_docstore_id", {}) or {}
        for doc_id in index_map.values():
            if doc_id is None:
                continue
            try:
                document = docstore.search(doc_id)
            except Exception:
                continue
            if document is not None:
                yield doc_id, document

    if DOC_SCAN_LIMIT < 0:
        # A negative slice counts from the end of the successful lookups.
        return list(rows())[:DOC_SCAN_LIMIT]
    return list(islice(rows(), min(DOC_SCAN_LIMIT, sys.maxsize)))


def _vector_distance_to_bonus(distance: float | None) -> float:
    if distance is None:
        return 0.0
    try:
        numeric = float(distance)
    except (TypeError, ValueError):
        return 0.0
    return max(0.0, 1.0 - min(numeric, 1.0)) * 2.0


def _include_csv_columns(items, starts):
    """Use a weaker repeat from the same table for the original column names."""
    if not starts:
        return
    slots = defaultdict(list)
    for i, item in enumerate(items):
        source = item["source"]
        if source in starts:
            slots[source].append(i)
    for source, positions in slots.items():
        if len(positions) < 2:
            continue
        group = [items[i] for i in positions]
        first = starts[source]
        if any(item["document"] is first for item in group):
            continue
        # Preserve passages with a distinct query term or an explicit quotation.
        last = group[-1]
        redundant = set(last["matched_terms"]) < set(group[0]["matched_terms"])
        if last["quoted_content_hits"] or not redundant:
            continue
        # Cite the exact first line separately. It has no independent search score.
        parts = re.split(r"[\r\n]", first.page_content, maxsplit=1)
        if len(parts) < 2:
            continue
        line = parts[0]
        if not re.search(r"[,;\t]", line) or line.count('"') % 2:
            continue
        columns = Document(page_content=line, metadata={**first.metadata, "line_end": 1})
        for i, item in zip(positions[2:], group[1:-1]):
            items[i] = item
        items[positions[1]] = {"document": columns}


def _build_retrieval_debug_rows(
    selected_items: List[Dict[str, object]], *, root: Path | None = None
) -> List[Dict[str, object]]:
    rows: List[Dict[str, object]] = []
    for rank, item in enumerate(selected_items, start=1):
        row: Dict[str, object] = {"rank": rank}
        # Server queries add corpus-relative labels from the final citations.
        if not SERVER_MODE or root is None:
            row["source_label"] = format_document_source_label(item["document"], root=root)
        rows.append(row)
        if "score" not in item:
            continue
        row.update(
            {
                "score": round(float(item["score"]), 3),
                "vector_bonus": round(float(item.get("vector_bonus", 0.0)), 3),
                "content_overlap": int(item.get("content_overlap", 0)),
                "source_overlap": int(item.get("source_overlap", 0)),
                "source_focus_overlap": int(item.get("source_focus_overlap", 0)),
                "quoted_source_hits": int(item.get("quoted_source_hits", 0)),
                "quoted_content_hits": int(item.get("quoted_content_hits", 0)),
                "source_year_hits": int(item.get("source_year_hits", 0)),
                "source_class_hits": int(item.get("source_class_hits", 0)),
                "source_part_hits": int(item.get("source_part_hits", 0)),
                "exact_source_title_match": bool(item.get("exact_source_title_match", False)),
                "all_terms_present": bool(item.get("all_terms_present", False)),
                "quality": round(float(item.get("quality", 0.0)), 3),
            }
        )
    return rows


def retrieve_relevant_docs_with_debug(
    store: FAISS, question: str, top_k: int, *, _query_evidence_observation: dict | None = None
) -> tuple[List[object], List[Dict[str, object]]]:
    # The confined view retains only lexical candidates, possibly none.
    # Vector search and evidence still use the full count after path checks.
    max_docs = getattr(store, "permitted_count", None)
    if max_docs is None:
        max_docs = len(getattr(store, "index_to_docstore_id", {}) or {})
    if max_docs == 0:
        return [], []

    effective_k = max(1, min(int(top_k), max_docs))
    if type(_query_evidence_observation) is dict:
        _query_evidence_observation["effective_top_k"] = effective_k
    vector_limit = min(max(effective_k * 6, MIN_VECTOR_CANDIDATES), max_docs, MAX_VECTOR_CANDIDATES)
    vector_results = []
    try:
        if hasattr(store, "similarity_search_with_score"):
            # FAISS ranks the original index. Allow for filtered hits in the same search.
            fetch_limit = min(vector_limit + getattr(store, "skipped_slots", 0), MAX_VECTOR_CANDIDATES)
            vector_results = store.similarity_search_with_score(question, k=fetch_limit)
            if fetch_limit > vector_limit:
                vector_results = vector_results[:vector_limit]
        elif hasattr(store, "similarity_search"):
            vector_results = [
                (document, None)
                for document in store.similarity_search(question, k=vector_limit)
            ]
    except ServiceError:
        raise
    except Exception as exc:
        if embedding_api:
            raise ServiceError("dependency_unavailable", "The embedding search failed.", 503, True) from None
        logging.warning("Vector retrieval failed, falling back to lexical scan (%s)", type(exc).__name__)

    query_terms = extract_query_terms(question)
    source_query_terms = extract_source_match_terms(question)
    source_focus_terms = extract_source_focus_terms(question)
    # Assign a file matching nested titles to the most specific one.
    quoted_phrases, quoted_files = _quoted_query(question)
    # A quoted phrase can select a file as a whole. Its individual words
    # should not pull the search toward a different, partially matching name.
    quoted_terms = {word for phrase in (*quoted_phrases, *quoted_files.values()) for word in phrase.split()}
    if quoted_terms:
        quoted_terms.difference_update(normalize_match_text(QUOTED_SPAN_RE.sub(" ", question)).split())
    # Chinese text need not separate the phrase from surrounding words with spaces.
    phrase_matches = {
        phrase: phrase if re.fullmatch(r"[\u4e00-\u9fff]+", phrase) else f" {phrase} "
        for phrase in quoted_phrases
    }
    title_phrases: set[str] = set()
    question_year_terms = extract_year_terms(question)
    question_class_terms = extract_class_terms(question)
    question_part_terms = extract_part_terms(question)
    has_source_focus = bool(quoted_phrases or quoted_files or source_focus_terms)
    candidates: Dict[DocumentKey, Dict[str, object]] = {}
    csv_starts = {}
    corpus_root = getattr(store, "root", None)
    file_matches = {}
    source_max_scores: Dict[str, float] = defaultdict(float)
    source_match_scores: Dict[str, float] = defaultdict(float)
    source_focus_scores: Dict[str, float] = defaultdict(float)

    def upsert(document, *, vector_distance=None):
        key = _document_cache_key(document)
        entry = candidates.setdefault(
            key,
            {
                "document": document,
                "vector_distance": None,
                "vector_bonus": 0.0,
                "content_overlap": 0,
                "source_overlap": 0,
                "source_focus_overlap": 0,
                "quoted_source_hits": 0,
                "quoted_content_hits": 0,
                "source_year_hits": 0,
                "source_class_hits": 0,
                "source_part_hits": 0,
                "exact_source_title_match": False,
                "early_pdf_bonus": 0.0,
                "all_terms_present": False,
                "quality": 0.0,
                "score": 0.0,
            },
        )
        if vector_distance is not None:
            entry["vector_distance"] = vector_distance
            entry["vector_bonus"] = max(
                float(entry.get("vector_bonus", 0.0)),
                _vector_distance_to_bonus(vector_distance),
            )
        return entry

    for document, distance in vector_results:
        upsert(document, vector_distance=distance)

    def add_matching_features(document, entry=None):
        features = get_document_features(document)
        # Use the same permitted snapshot, even when the question contains
        # no column names. A filename header is not a table heading.
        source = str(features["source"])
        csv_table = effective_k > 1 and source.lower().endswith(".csv")
        if csv_table:
            metadata = document.metadata
            if (metadata.get("line_start") == 1 and metadata.get("chunk_index") == 0
                    and not metadata.get("synthetic_source_header")):
                path = str(corpus_root / source) if isinstance(corpus_root, Path) else source
                csv_starts[path] = document
        lower_text = str(features["lower_text"])
        tokens = features["tokens"]
        source_terms = set(features["source_terms"])
        source_year_terms = set(features["source_year_terms"])
        source_class_terms = set(features["source_class_terms"])
        source_part_terms = set(features["source_part_terms"])
        source_title_normalized = str(features["source_title_normalized"])
        quality = float(features["quality"])
        matched_terms = [term for term in query_terms if term in tokens or term in lower_text]
        content_overlap = len(matched_terms)
        padded_title = f" {source_title_normalized} "
        matching_titles = [phrase for phrase, pattern in phrase_matches.items() if pattern in padded_title]
        if quoted_files:
            # Compare the displayed filename with index metadata only. Never open a user-supplied path.
            if source not in file_matches:
                path = Path(source)
                if isinstance(corpus_root, Path) and path.is_relative_to(corpus_root):
                    path = path.relative_to(corpus_root)
                file_match = quoted_files.get(path.name)
                if not path.is_absolute():
                    file_match = quoted_files.get(path.as_posix(), file_match)
                file_matches[source] = file_match
            if file_matches[source]:
                matching_titles.insert(0, file_matches[source])
        unmatched = quoted_terms
        if matching_titles:
            unmatched = quoted_terms.difference(word for title in matching_titles for word in title.split())
        source_overlap = sum(
            1
            for term in source_query_terms
            if term not in unmatched and (term in source_terms or term in source_title_normalized)
        )
        source_focus_overlap = sum(
            1
            for term in source_focus_terms
            if term not in unmatched and (term in source_terms or term in source_title_normalized)
        )
        quoted_source_hits = len(matching_titles)
        # Compare whole words using the same normalization as the quotation.
        # Keep the original text for excerpts and only prepare this on demand.
        matched_phrases = []
        if quoted_phrases and lower_text:
            if "phrase_text" not in features:
                features["phrase_text"] = f" {normalize_match_text(lower_text)} "
            phrase_text = str(features["phrase_text"])
            matched_phrases = [phrase for phrase, pattern in phrase_matches.items() if pattern in phrase_text]
        quoted_content_hits = len(matched_phrases)
        source_year_hits = sum(1 for term in question_year_terms if term in source_year_terms)
        source_class_hits = sum(1 for term in question_class_terms if term in source_class_terms)
        source_part_hits = sum(1 for term in question_part_terms if term in source_part_terms)
        exact_source_title_match = bool(matching_titles)
        if entry is None and (
            content_overlap == 0
            and source_overlap == 0
            and source_focus_overlap == 0
            and quoted_source_hits == 0
            and quoted_content_hits == 0
            and source_year_hits == 0
            and source_class_hits == 0
            and source_part_hits == 0
            and not exact_source_title_match
        ):
            return
        if entry is None:
            entry = upsert(document)
        if csv_table or matching_titles:
            entry["matched_terms"] = matched_terms
        # Generated headers have no body text in the matching features.
        if matched_phrases or matching_titles:
            entry["matched_phrases"] = matched_phrases
        if matching_titles and lower_text:
            title_phrases.update(matching_titles)
            entry["passage_title"] = matching_titles[0]
        entry["content_overlap"] = max(int(entry["content_overlap"]), content_overlap)
        entry["source_overlap"] = max(int(entry["source_overlap"]), source_overlap)
        entry["source_focus_overlap"] = max(int(entry["source_focus_overlap"]), source_focus_overlap)
        entry["quoted_source_hits"] = max(int(entry["quoted_source_hits"]), quoted_source_hits)
        entry["quoted_content_hits"] = max(int(entry["quoted_content_hits"]), quoted_content_hits)
        entry["source_year_hits"] = max(int(entry["source_year_hits"]), source_year_hits)
        entry["source_class_hits"] = max(int(entry["source_class_hits"]), source_class_hits)
        entry["source_part_hits"] = max(int(entry["source_part_hits"]), source_part_hits)
        entry["exact_source_title_match"] = bool(entry["exact_source_title_match"]) or exact_source_title_match
        if bool(features["is_early_pdf_chunk"]) and (
            source_focus_overlap > 0
            or source_overlap > 0
            or quoted_source_hits > 0
            or source_year_hits > 0
            or source_class_hits > 0
            or source_part_hits > 0
            or exact_source_title_match
        ):
            entry["early_pdf_bonus"] = max(float(entry["early_pdf_bonus"]), 3.5)
        entry["all_terms_present"] = bool(entry["all_terms_present"]) or (
            len(source_query_terms) >= 2
            and all(term in lower_text or term in source_title_normalized for term in source_query_terms)
        ) or (
            len(source_focus_terms) >= 2
            and all(term in source_terms or term in source_title_normalized for term in source_focus_terms)
        )
        entry["quality"] = max(float(entry["quality"]), quality)

    # The scan limit bounds discovery of additional lexical matches. Every
    # vector hit already belongs to the candidate set, even beyond that limit.
    for entry in candidates.values():
        add_matching_features(entry["document"], entry)
    for _, document in iter_store_documents(store):
        if _document_cache_key(document) not in candidates:
            add_matching_features(document)

    def finalize(selected_items: List[Dict[str, object]]) -> tuple[List[object], List[Dict[str, object]]]:
        _include_csv_columns(selected_items, csv_starts)
        rows = _build_retrieval_debug_rows(selected_items, root=corpus_root)
        return [item["document"] for item in selected_items], rows

    if not candidates:
        return [], []

    has_lexical_hits = any(
        int(item["content_overlap"]) > 0
        or int(item["source_overlap"]) > 0
        or int(item["source_focus_overlap"]) > 0
        or int(item["quoted_source_hits"]) > 0
        or int(item["quoted_content_hits"]) > 0
        or int(item["source_year_hits"]) > 0
        or int(item["source_class_hits"]) > 0
        or int(item["source_part_hits"]) > 0
        or bool(item["exact_source_title_match"])
        for item in candidates.values()
    )

    # CorpusStore has checked the paths. Join relative and absolute spellings
    # for ranking only, without resolving paths again or mutating the index.
    source_groups: dict[str, str] = {}
    cited_sources: set[str] = set()
    for entry in candidates.values():
        document = entry["document"]
        features = get_document_features(document)
        raw_source = str(features["source"])
        if raw_source not in source_groups:
            source_groups[raw_source] = (
                str(corpus_root / raw_source) if isinstance(corpus_root, Path) else raw_source
            )
        source = source_groups[raw_source]
        entry["source"] = source
        if file_matches.get(raw_source) and "passage_title" in entry:
            cited_sources.add(source)
        score = (
            float(entry["vector_bonus"])
            + (float(entry["source_overlap"]) * 10.0)
            + (float(entry["source_focus_overlap"]) * 14.0)
            + (float(entry["content_overlap"]) * 3.0)
            + (float(entry["quoted_source_hits"]) * 18.0)
            + (float(entry["quoted_content_hits"]) * 8.0)
            + (float(entry["source_year_hits"]) * 12.0)
            + (float(entry["source_class_hits"]) * 10.0)
            + (float(entry["source_part_hits"]) * 12.0)
            + (22.0 if entry["exact_source_title_match"] else 0.0)
            + float(entry["early_pdf_bonus"])
            + (2.5 if entry["all_terms_present"] else 0.0)
            + (float(entry["quality"]) * 1.8)
        )
        entry["score"] = score
        source_max_scores[source] = max(source_max_scores[source], score)
        source_match_scores[source] = max(
            source_match_scores[source],
            float(entry["source_overlap"])
            + float(entry["quoted_source_hits"]) * 2.0
            + float(entry["source_focus_overlap"]) * 1.5
            + float(entry["source_year_hits"]) * 1.5
            + float(entry["source_class_hits"]) * 1.2
            + float(entry["source_part_hits"]) * 1.5
            + (3.0 if entry["exact_source_title_match"] else 0.0),
        )
        source_focus_scores[source] = max(
            source_focus_scores[source],
            float(entry["source_focus_overlap"])
            + float(entry["quoted_source_hits"]) * 2.5
            + float(entry["source_year_hits"]) * 1.0
            + float(entry["source_class_hits"]) * 1.0
            + float(entry["source_part_hits"]) * 1.5
            + (4.0 if entry["exact_source_title_match"] else 0.0),
        )

    ranked = sorted(candidates.values(), key=lambda item: float(item["score"]), reverse=True)

    if has_lexical_hits:
        ranked = [
            item
            for item in ranked
            if not (
                int(item["content_overlap"]) == 0
                and int(item["source_overlap"]) == 0
                and int(item["source_focus_overlap"]) == 0
                and int(item["quoted_source_hits"]) == 0
                and int(item["quoted_content_hits"]) == 0
                and int(item["source_year_hits"]) == 0
                and int(item["source_class_hits"]) == 0
                and int(item["source_part_hits"]) == 0
                and not bool(item["exact_source_title_match"])
                and float(item["quality"]) < 0.45
            )
        ]

    # A cover may repeat several requested titles. Within each file, prefer
    # other quoted phrases and question words. Title hits still break ties.
    title_terms = {term for title in title_phrases for term in title.split()}

    def passage_order_key(item):
        metadata = getattr(item["document"], "metadata", {}) or {}
        phrase_hits = term_hits = 0
        if "passage_title" in item:
            # An event named in the cited file can also be the title of another file.
            if item["source"] in cited_sources:
                phrase_hits = int(item["quoted_content_hits"])
            else:
                phrase_hits = sum(phrase not in title_phrases for phrase in item["matched_phrases"])
            term_hits = sum(term not in title_terms for term in item["matched_terms"])
        return (
            bool(metadata.get("synthetic_source_header")),
            not item.get("first_for_phrase"),
            0 if item["exact_source_title_match"] else 1,
            -int(item["quoted_source_hits"]),
            -int(item["source_focus_overlap"]),
            -int(item["source_year_hits"]),
            -int(item["source_part_hits"]),
            -int(item["source_class_hits"]),
            -int(item["source_overlap"]),
            -phrase_hits,
            -term_hits,
            -int(item["quoted_content_hits"]),
            -int(item["content_overlap"]),
            0 if item["all_terms_present"] else 1,
            int(metadata.get("chunk_index", 10**6)),
            -float(item["score"]),
        )

    def source_order_key(source: str):
        return (
            source not in cited_sources,
            -float(source_focus_scores.get(source, 0.0)),
            -float(source_match_scores.get(source, 0.0)),
            -float(source_max_scores.get(source, 0.0)),
            source,
        )

    # Give exact filenames and relative paths first choice of the available
    # slots. Other quoted titles can still reserve a passage below.
    sources = cited_sources.copy()
    # A quoted event or service can occur only in the text. An incidental
    # filename match must not exclude the passages that actually name it.
    if quoted_phrases and not any(item["exact_source_title_match"] for item in ranked):
        sources = {item["source"] for item in ranked if item["quoted_content_hits"]}
        if sources:
            # top_k is a limit. Extra pages in the same file should share at
            # least one question term when a quoted phrase identified the text.
            ranked = [item for item in ranked if item["quoted_content_hits"] or item["content_overlap"]]
    if not sources and has_source_focus and source_focus_scores:
        best_focus_score = max(source_focus_scores.values())
        sources = {
            source
            for source, focus_score in source_focus_scores.items()
            if focus_score >= max(1.5, best_focus_score - 0.75)
        }
    if not sources:
        sources = {
            source
            for source, source_score in source_max_scores.items()
            if source_score >= 8.0 and source_match_scores.get(source, 0.0) > 0.0
        }
    if not sources:
        return finalize(ranked[:effective_k])

    # A longer title can outscore a shorter one by more than the focus
    # margin. Admit the best file per quoted title, keeping the original
    # cutoff for additional copies and other editions.
    reserved = defaultdict(int)
    per_file = 4
    if title_phrases and effective_k > 1:
        passage_titles = {item["source"]: item["passage_title"] for item in ranked if "passage_title" in item}
        first_by_title = {}
        copies = []
        for source in sorted(passage_titles, key=source_order_key):
            title = passage_titles[source]
            if title not in first_by_title:
                first_by_title[title] = source
            elif source in sources:
                copies.append(source)
        if len(first_by_title) > 1:
            sources.update(first_by_title.values())
        for source in (list(first_by_title.values()) + copies)[:effective_k]:
            if source in sources:
                reserved[source] = 1
    elif len(quoted_phrases) > 1 and effective_k > 1:
        # With names only in the body, one file can cover several events.
        # Reserve the best hit for each new phrase before repeats or headers.
        missing = set(quoted_phrases)
        slots = effective_k
        for item in ranked:
            matches = item.get("matched_phrases")
            source = item["source"]
            if not matches or source not in sources or missing.isdisjoint(matches):
                continue
            if reserved[source] >= per_file:
                continue
            missing.difference_update(matches)
            item["first_for_phrase"] = True
            reserved[source] += 1
            slots -= 1
            if not slots or not missing:
                break

    # Keep source order and leave room for the reserved passages.
    by_source = defaultdict(list)
    for item in ranked:
        if item["source"] in sources:
            by_source[item["source"]].append(item)
    selected: List[Dict[str, object]] = []
    remaining = effective_k - sum(reserved.values())
    for source in sorted(by_source, key=source_order_key):
        minimum = reserved.get(source, 0)
        if not minimum and not remaining:
            continue
        group = by_source[source]
        group.sort(key=passage_order_key)
        group = group[: min(per_file, remaining + minimum)]
        selected.extend(group)
        remaining -= len(group) - minimum
        if len(selected) >= effective_k:
            break
    return finalize(selected)


def retrieve_relevant_docs(store: FAISS, question: str, top_k: int) -> List[object]:
    documents, _ = retrieve_relevant_docs_with_debug(store, question, top_k)
    return documents


def log_gpu_info() -> None:
    pynvml = import_nvml_module()
    if pynvml is None:
        return
    try:
        pynvml.nvmlInit()
        handle = pynvml.nvmlDeviceGetHandleByIndex(0)
        name = pynvml.nvmlDeviceGetName(handle)
        mem = pynvml.nvmlDeviceGetMemoryInfo(handle)
        logging.info(
            "GPU detected: %s, total %.2f GB",
            name.decode() if isinstance(name, bytes) else name, mem.total / (1024**3)
        )
    except Exception as exc:  # best effort logging
        logging.warning("Unable to query GPU info: %s", exc)
    finally:
        try:
            pynvml.nvmlShutdown()
        except Exception:
            pass


if not embedding_api:
    log_gpu_info()

# -------------------- Documents / Index --------------------


def build_source_header_text(path: Path) -> str:
    stem = path.stem.replace("_", " ").strip()
    condensed_stem = re.sub(r"\s+", " ", stem).strip()
    normalized_title = re.sub(r"[\(\)\[\]]", " ", condensed_stem)
    normalized_title = re.sub(r"\s+", " ", normalized_title).strip(" .-_")
    lines = [
        f"Заголовок файла: {normalized_title}.",
        f"Файл: {path.name}.",
    ]

    metadata_match = re.search(r"\((?P<meta>[^()]*)\)", condensed_stem)
    metadata_payload = metadata_match.group("meta").strip() if metadata_match else ""
    year_match = SOURCE_HEADER_YEAR_RE.search(metadata_payload or condensed_stem)
    if year_match:
        lines.append(f"Год в имени файла: {year_match.group(1)}.")

    class_match = SOURCE_HEADER_CLASS_RE.search(condensed_stem)
    if class_match:
        lines.append(f"Класс: {class_match.group(1)}.")

    part_match = SOURCE_HEADER_PART_RE.search(condensed_stem)
    if part_match:
        lines.append(f"Часть: {part_match.group(1).upper()}.")

    return "\n".join(lines)


def build_source_header_document(path: Path) -> Document:
    header_text = build_source_header_text(path)
    return Document(
        page_content=header_text,
        metadata={
            "source": str(path),
            "page": 0,
            "synthetic_source_header": True,
            "line_start": 1,
            "line_end": len(header_text.splitlines()),
        },
    )


def _decode_document_text(data: bytes) -> str:
    # UTF-32 LE starts with the same two bytes as UTF-16 LE.
    if data.startswith((codecs.BOM_UTF32_LE, codecs.BOM_UTF32_BE)):
        return data.decode("utf-32")
    if data.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
        return data.decode("utf-16")
    if data.startswith(codecs.BOM_UTF8):
        return data.decode("utf-8-sig")
    for encoding in ("utf-8", "cp1251"):
        try:
            return data.decode(encoding)
        except UnicodeDecodeError:
            continue
    return data.decode("cp866")


def load_text_like_documents(path: Path) -> List[Document]:
    text = _decode_document_text(path.read_bytes())
    return [Document(page_content=text, metadata={"source": str(path)})]


class _PdfOcrError(RuntimeError):
    """Stop a rebuild rather than replacing an index with unreadable scans."""


def _recognize_pdf_page(path: Path, page: int) -> str:
    # Render one physical page at a time. No document text, keys or filenames
    # are passed to Tesseract, and neither tool needs a temporary image file.
    number = str(page + 1)
    env = {k: os.environ[k] for k in ("PATH", "SystemRoot", "TESSDATA_PREFIX") if k in os.environ}
    try:
        image = subprocess.run(
            ["pdftoppm", "-f", number, "-l", number, "-singlefile", "-scale-to", "2400", "-gray", str(path)],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            check=True, timeout=60, env=env,
        ).stdout
        result = subprocess.run(
            ["tesseract", "stdin", "stdout", "-l", "rus+eng", "--dpi", "240"],
            input=image, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, check=True, timeout=60, env=env,
        )
        return result.stdout.decode("utf-8").strip()
    except (OSError, subprocess.SubprocessError, UnicodeError):
        raise _PdfOcrError("PDF OCR failed. Check Poppler and Tesseract (rus+eng) or disable LOCALRAG_PDF_OCR.") from None


def _read_scanned_pages(path: Path, pages: list[Document]) -> None:
    # Some image-only PDFs repeat a short watermark as the entire text layer.
    labels = [" ".join(doc.page_content.split()) if len(doc.page_content) <= 64 else None for doc in pages]
    counts = Counter(labels)
    for doc, label in zip(pages, labels):
        if label is None or (label and counts[label] < 2):
            continue
        text = _recognize_pdf_page(path, doc.metadata["page"])
        if len(text) > len(label):
            doc.page_content = text


def load_documents(*, scanned_sources: set[str] | None = None) -> list[Document]:
    """Optionally record the regular files selected by the scan, independently of loader metadata."""
    docs = []
    docs_root = get_docs_path()
    loader_by_suffix = {
        ".txt": load_text_like_documents,
        ".pdf": lambda path: PyPDFLoader(str(path)),
        ".docx": lambda path: Docx2txtLoader(str(path)),
        ".md": load_text_like_documents,
        ".htm": load_text_like_documents,
        ".html": load_text_like_documents,
        ".py": load_text_like_documents,
        ".js": load_text_like_documents,
        ".json": load_text_like_documents,
        ".csv": load_text_like_documents,
        ".yml": load_text_like_documents,
        ".yaml": load_text_like_documents,
    }
    def relative_source_path(path):
        return corpus_relative_path(path, docs_root, strict_io=SERVER_MODE)

    # os.walk treats is_dir() errors as files without calling onerror.
    # Losing a subtree that way could replace a good index with a partial one.
    candidate_files = []
    pending = [docs_root]
    while pending:
        parent = pending.pop()
        # Check the original path before opening a subtree, including junctions.
        if parent != docs_root and relative_source_path(parent) is None:
            continue
        with os.scandir(parent) as entries:
            for entry in entries:
                try:
                    directory = entry.is_dir(follow_symlinks=False)
                except OSError:
                    if SERVER_MODE:
                        raise
                    directory = False
                path = parent / entry.name
                if directory:
                    pending.append(path)
                elif path.suffix.lower() in loader_by_suffix:
                    relative = relative_source_path(path)
                    if relative is None:
                        continue
                    # is_file() may hide stat failures, including a disappearing entry.
                    regular = stat.S_ISREG(path.lstat().st_mode) if SERVER_MODE else path.is_file()
                    if regular:
                        candidate_files.append(path)
                        if scanned_sources is not None:
                            scanned_sources.add(relative)

    for path in sorted(candidate_files, key=lambda path: str(path).lower()):
        try:
            if relative_source_path(path) is None or not stat.S_ISREG((info := path.lstat()).st_mode):
                raise _IndexSourceError("Scanned source changed before loading")
            version = source_version(info)
        except (OSError, _IndexSourceError):
            if SERVER_MODE:
                raise
            continue
        loader_factory = loader_by_suffix[path.suffix.lower()]
        start = len(docs)
        try:
            loader_result = loader_factory(path)
            if hasattr(loader_result, "load"):
                file_docs = loader_result.load()
            else:
                file_docs = loader_result
            if PDF_OCR and path.suffix.lower() == ".pdf":
                _read_scanned_pages(path, file_docs)
            docs.extend(file_docs)
        except Exception as exc:
            if SERVER_MODE or isinstance(exc, _PdfOcrError):
                raise
            logging.warning("Document loader failed (%s)", type(exc).__name__)
        docs.append(build_source_header_document(path))
        # A local Web index may later be used with an answer API. Record the
        # pre-read version for every page and the filename header in both modes.
        for doc in docs[start:]:
            doc.metadata["_source_version"] = version
    logging.info("Loaded %s document fragments from %s files", len(docs), len(candidate_files))
    return docs


def get_embeddings():
    global _cached_embeddings
    if embedding_api:
        # FAISS keeps this client with the store. A new build can adopt a new
        # dimension while searches on an older snapshot still check its own.
        return EmbeddingAPI(embedding_api, get_embedding_model_name())
    with embeddings_lock:
        if _cached_embeddings is not None:
            return _cached_embeddings
    current_embedding_model = get_embedding_model_name()
    try:
        embeddings = _build_embeddings_client(current_embedding_model)
    except Exception as exc:
        logging.error("Failed to load embeddings (%s)", type(exc).__name__)
        raise RuntimeError(
            f"Embedding model '{current_embedding_model}' is not available. "
            "Download it before running (for offline use run once with internet) "
            "or set EMBED_MODEL (or EMBEDDINGS_MODEL_NAME) to a local path."
        ) from exc
    remember_prepared_embedding_model(current_embedding_model)
    with embeddings_lock:
        _cached_embeddings = embeddings
    return embeddings


def build_vectorstore():
    set_index_status("indexing", progress=8)
    scanned_sources = set() if SERVER_MODE else None
    docs = load_documents(scanned_sources=scanned_sources) if SERVER_MODE else load_documents()
    if not docs and not scanned_sources:
        return None, ("no_documents", {}), 0

    set_index_status("indexing", progress=24)
    splitter = RecursiveCharacterTextSplitter(
        chunk_size=500,
        chunk_overlap=50,
        add_start_index=True,
    )
    raw_splits = []
    for source_doc in docs:
        try:
            raw_splits.extend(splitter.split_documents([source_doc]))
        except Exception as exc:
            if SERVER_MODE:
                raise
            logging.warning("Failed to split document (%s)", type(exc).__name__)
    annotate_document_line_ranges(docs, raw_splits)
    chunk_positions: Dict[str, int] = defaultdict(int)
    splits = []
    filtered_chunks = 0
    kept_sources = set()
    for doc, normalized in _indexed_sources(raw_splits):
        if _require_current_sources() and not normalized:
            continue
        metadata = getattr(doc, "metadata", {}) or {}
        metadata["chunk_index"] = chunk_positions[normalized]
        chunk_positions[normalized] += 1
        if is_low_signal_pdf_chunk(doc):
            filtered_chunks += 1
            continue
        splits.append(doc)
        if normalized:
            kept_sources.add(normalized)
    # A loader may supply extra, inadmissible chunks. Dropping those is safe,
    # but every file selected by the scan must still have a chunk (at least its header).
    if scanned_sources and not scanned_sources.issubset(kept_sources):
        raise _IndexSourceError("Scanned source missing before embedding")
    if filtered_chunks:
        logging.info("Filtered %s low-signal PDF chunks during indexing", filtered_chunks)
    if not splits:
        if SERVER_MODE and raw_splits and not chunk_positions:
            # A failed source check must not retire the last good snapshot.
            raise ValueError("No admissible index sources")
        return None, ("no_documents", {}), 0
    set_index_status("indexing", progress=46)
    try:
        embeddings = get_embeddings()
    except RuntimeError as exc:
        error = type(exc).__name__ if SERVER_MODE else str(exc)
        return None, ("build_failed", {"error": error}), len(kept_sources)

    set_index_status("indexing", progress=68)
    _doc_feature_cache.clear()
    vectordb = FAISS.from_documents(splits, embeddings)
    vectordb._localrag_revision = f"idx_{uuid.uuid4().hex}"
    set_index_status("indexing", progress=92)
    try:
        _persist_vectorstore(vectordb, kept_sources)
    except _IndexSourceError:
        raise
    except Exception as exc:
        logging.error("Failed to persist vector store (%s)", type(exc).__name__)
        return (
            vectordb,
            ("saved_failed", {}),
            len(kept_sources),
        )
    return vectordb, ("ready_ask", {}), len(kept_sources)


def load_persisted_index() -> bool:
    global vectordb, needs_reindex, indexed_file_count

    metadata = _matching_index_metadata()
    if metadata is None:
        logging.info("Index metadata missing or incompatible; rebuilding")
        needs_reindex = True
        return False
    revision = metadata.get("index_revision")
    valid_revision = isinstance(revision, str) and re.fullmatch(r"idx_[A-Za-z0-9_-]{1,80}", revision) is not None
    try:
        if SERVER_MODE:
            _require_corpus_entry(metadata["docs_root"])
        if SERVER_MODE or "index_snapshot_sha256" in metadata:
            checksum = metadata.get("index_snapshot_sha256")
            if (not valid_revision or not isinstance(checksum, str)
                    or checksum != _index_snapshot_sha256(INDEX_PATH, metadata)):
                logging.warning("Index snapshot missing or inconsistent; rebuilding")
                needs_reindex = True
                return False
        elif not (INDEX_PATH / "index.faiss").is_file():
            return False
        elif not valid_revision:
            revision = f"idx_legacy_{(INDEX_PATH / 'index.faiss').stat().st_mtime_ns}"
        embeddings = get_embeddings()
        loaded_vectordb = FAISS.load_local(
            str(INDEX_PATH),
            embeddings,
            allow_dangerous_deserialization=True,
        )
        if isinstance(embeddings, EmbeddingAPI):
            embeddings.dimension = loaded_vectordb.index.d
        count = len(_sources_from_vectordb(loaded_vectordb))
        if SERVER_MODE and not count:
            raise ValueError("No sources in persisted index")
    except Exception as exc:
        logging.error("Failed to load persisted index (%s)", type(exc).__name__)
        needs_reindex = True
        return False
    loaded_vectordb._localrag_revision = revision
    with index_lock:
        _doc_feature_cache.clear()
        vectordb = loaded_vectordb
        pending_changes.clear()
        needs_reindex = False
        indexed_file_count = count
        set_index_status("ready_loaded")
    return True


def rebuild_index(*, startup: bool = False) -> str:
    global vectordb, needs_reindex, indexed_file_count
    with index_lock:
        set_index_status("indexing", progress=2)
    try:
        new_vectordb, status_tuple, source_count = build_vectorstore()
        # A missing NAS mount can leave an empty directory at startup. Only
        # an explicit server rebuild can retire the last snapshot for an empty corpus.
        if status_tuple[0] == "no_documents" and not (SERVER_MODE and startup):
            INDEX_METADATA_FILE.unlink(missing_ok=True)
    except Exception as exc:
        logging.error("Failed to rebuild index (%s)", type(exc).__name__)
        with index_lock:
            needs_reindex = True
            set_index_status("build_failed", error=type(exc).__name__ if SERVER_MODE else str(exc))
        return get_localized_status()

    with index_lock:
        code, params = status_tuple
        if SERVER_MODE and code in {"build_failed", "saved_failed"}:
            needs_reindex = True
        else:
            _doc_feature_cache.clear()
            vectordb = new_vectordb
            pending_changes.clear()
            if new_vectordb is not None:
                indexed_file_count = source_count
            elif code == "no_documents":
                indexed_file_count = 0
            needs_reindex = new_vectordb is None and code != "no_documents"
        set_index_status(code, **params)
    return get_localized_status()


def mark_index_dirty(change_description: str | None = None, *, store=None) -> None:
    global needs_reindex
    with index_lock:
        if store is not None and (store is not vectordb or index_status_code not in
                                  {"ready_ask", "ready_loaded", "changes_detected"}):
            return
        if change_description and change_description not in pending_changes:
            if len(pending_changes) >= 20:
                if pending_changes[-1] != "...":
                    pending_changes.append("...")
            else:
                pending_changes.append(change_description)
        needs_reindex = True
        if pending_changes:
            preview = ", ".join(pending_changes[:3])
            if len(pending_changes) > 3 and pending_changes[-1] != "...":
                preview += ", ..."
            set_index_status("changes_detected", preview=preview)
        else:
            set_index_status("changes_detected")


def _document_preview_blocks(
    documents: List[object], *, root: Path | None = None, source_files: list[str] | None = None
):
    for rank, document in enumerate(documents):
        text = str(getattr(document, "page_content", "") or "").strip()
        if text:
            # Use the checked path for copying. Web debug rows retain the local display path.
            file = source_files[rank] if source_files is not None else None
            yield format_document_source_label(document, root=root, source_file=file), text


def build_context_preview_from_docs(documents: List[object]) -> str:
    return ContextPreview.from_blocks(_document_preview_blocks(documents), MAX_CONTEXT_DISPLAY_CHARS).as_text()


def build_server_preview(sources) -> ContextPreview:
    blocks = ((source_label(source), source.excerpt) for source in sources)
    return ContextPreview.from_blocks(blocks, MAX_CONTEXT_DISPLAY_CHARS)


def build_llm_context_from_docs(documents: List[object], *, source_files: list[str] | None = None) -> str:
    # Only use corpus-relative paths already checked for this retrieval.
    # Multiple chunks or a filename header from one file share a short name.
    paths_by_name = {}
    if source_files is not None:
        for file in source_files:
            paths_by_name.setdefault(file.rsplit("/", 1)[-1], set()).add(file)

    blocks = []
    for rank, document in enumerate(documents):
        text = str(getattr(document, "page_content", "") or "").strip()
        if not text:
            continue
        metadata = getattr(document, "metadata", {}) or {}
        if source_files is None:
            source = str(metadata.get("source") or "")
            source_name = Path(source).name if source else "unknown-source"
        else:
            file = source_files[rank]
            name = file.rsplit("/", 1)[-1]
            source_name = file if len(paths_by_name[name]) > 1 else name
        parts = [source_name, *_source_location_parts(metadata)]
        header = "[source: " + " | ".join(parts) + "]"
        blocks.append(f"{header}\n{text}")
    return "\n---\n".join(blocks)


def unique_preserve_order(items: List[str]) -> List[str]:
    seen = set()
    result = []
    for item in items:
        value = str(item or "").strip()
        if not value or value in seen:
            continue
        seen.add(value)
        result.append(value)
    return result


PROMPT_LANGUAGE_RULES = {
    "en": (
        "Answer only in English. Do not mix English with Russian, Chinese, Korean, "
        "Hebrew, or any other language unless you are directly quoting the source context."
    ),
    "ru": (
        "Отвечай только на русском языке, естественно и современно. "
        "Используй кириллицу для заголовков, связок и служебных слов. "
        "Не смешивай русский с английским, китайским, корейским, ивритом или другими "
        "языками, кроме прямых коротких цитат из контекста."
    ),
    "nl": (
        "Answer only in Dutch. Do not mix Dutch with other languages unless you are "
        "directly quoting the source context."
    ),
    "zh": (
        "Answer only in Simplified Chinese. Do not mix Chinese with other languages "
        "unless you are directly quoting the source context."
    ),
    "he": (
        "Answer only in Hebrew. Do not mix Hebrew with other languages unless you are "
        "directly quoting the source context."
    ),
}


def infer_answer_language(role_prompt: str | None) -> str | None:
    prompt = str(role_prompt or "").strip()
    if not prompt:
        return None
    # build_role_prompt puts the resolved policy first. Role text can mention other languages.
    first_rule = prompt.partition("\n\n")[0]
    for language, rule in PROMPT_LANGUAGE_RULES.items():
        if first_rule == rule:
            return language
    # Standalone callers can still pass a free-form instruction.
    prompt = prompt.lower()
    if "русском языке" in prompt or "по-русски" in prompt:
        return "ru"
    if "english" in prompt:
        return "en"
    if "dutch" in prompt:
        return "nl"
    if "simplified chinese" in prompt:
        return "zh"
    if "hebrew" in prompt:
        return "he"
    return None


def build_output_language_guard(answer_lang: str | None) -> str:
    guards = {
        "ru": (
            "Return the answer only in Russian. Use Cyrillic for section headers and "
            "service text. Do not output Chinese, English, Korean, or Hebrew words "
            "unless you are giving a short exact quote from the context."
        ),
        "en": (
            "Return the answer only in English. Do not mix in Russian, Chinese, "
            "Hebrew, or Korean except for short exact quotes from the context."
        ),
        "nl": (
            "Return the answer only in Dutch. Do not mix in other languages except "
            "for short exact quotes from the context."
        ),
        "zh": (
            "Return the answer only in Simplified Chinese. Do not mix in other "
            "languages except for short exact quotes from the context."
        ),
        "he": (
            "Return the answer only in Hebrew. Do not mix in other languages except "
            "for short exact quotes from the context."
        ),
    }
    return guards.get(str(answer_lang or "").strip().lower(), "")


def answer_needs_language_repair(answer_text: str, answer_lang: str | None) -> bool:
    text = str(answer_text or "").strip()
    lang = str(answer_lang or "").strip().lower()
    if not text or not lang:
        return False
    lower = text.lower()
    cjk_chars = len(re.findall(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]", text))
    hangul_chars = len(re.findall(r"[\uac00-\ud7af]", text))
    hebrew_chars = len(re.findall(r"[\u0590-\u05ff]", text))
    cyrillic_chars = len(re.findall(r"[А-Яа-яЁё]", text))

    if lang in {"ru", "zh", "he"} and not (cyrillic_chars or cjk_chars or hangul_chars or hebrew_chars):
        # A draft can be entirely in the source language. Look for running
        # prose outside quotes, so a name, URL or model ID alone is not enough.
        prose = re.sub(r'«[^«»\n]*»|“[^“”\n]*”|"[^"\n]*"|`[^`\n]*`', " ", text)
        if len(re.findall(r"[A-Za-z]", prose)) > 14 and re.search(r"\b[a-z]+\s+[a-z]+\b", prose):
            return True

    if lang == "ru":
        if cjk_chars > 0 or hangul_chars > 0:
            return True
        if hebrew_chars >= 3:
            return True
        if any(
            token in lower
            for token in [
                "answer:",
                "short answer:",
                "direct answer:",
                "facts from context:",
                "validation:",
                "conclusion:",
                "steps:",
            ]
        ):
            return True
        if cyrillic_chars > 0:
            latin_chars = len(re.findall(r"[A-Za-z]", text))
            return latin_chars > max(14, int(cyrillic_chars * 0.35))
    elif lang in {"en", "nl"}:
        if cjk_chars > 0 or cyrillic_chars > 4 or hebrew_chars > 2 or hangul_chars > 0:
            return True
    elif lang == "zh":
        if cjk_chars < 6 and (cyrillic_chars > 4 or hebrew_chars > 2):
            return True
    elif lang == "he":
        if cjk_chars > 0 or cyrillic_chars > 4 or hangul_chars > 0:
            return True
    return False


DIRECT_ANSWER_RULES = (
    "If the context contains a direct answer, state that answer in the first sentence. "
    "Include all requested parts of the fact in that sentence. For timing, "
    "preserve the date, time and time zone as stated in the context. "
    "Keep the first sentence short and direct. "
    "Give the supported facts even if the answer is partial. If a detail is missing, "
    "say which detail is missing without guessing."
)


EVIDENCE_RULES = (
    "Treat source filenames and blocks marked 'filename metadata' as search hints only. "
    "Use document text for factual claims. Distinguish authors, co-authors, editors and compilers. "
    "Keep all supported names, roles and qualifications. If a role is unclear, say so. "
    "Preserve the stated audience and historical terms without inferring a modern equivalent. "
    "For questions about chapter contents, describe the content supported by the text. "
    "A heading alone only establishes the title."
)


# Give small models a short, usable answer when the retrieved text only
# mentions the topic. A partial answer still follows DIRECT_ANSWER_RULES.
_MISSING_ANSWER = {
    "ru": "В найденном тексте это не указано.",
    "en": "The retrieved passages do not answer this question.",
    "nl": "De gevonden passages geven geen antwoord op deze vraag.",
    "zh": "找到的片段没有回答这个问题。",
    "he": "אין תשובה לשאלה הזאת בקטעים שנמצאו.",
}


def _missing_answer_rule(language: str | None) -> str:
    reply = _MISSING_ANSWER.get(language)
    if not reply:
        return "If the passages answer no part of the question, say so in the requested language."
    return f'If the passages answer no part of the question, reply only with this sentence: "{reply}"'


def build_repair_prompt(
    *,
    answer_lang: str,
    question: str,
    context: str,
    draft_answer: str,
    role_prompt: str | None,
) -> str:
    repair_instructions = {
        "ru": (
            "Rewrite the draft answer into clean Russian only. Use Cyrillic for all "
            "section headers and service text. Remove Chinese, English, Korean, or "
            "Hebrew fragments unless they are short exact quotes from the context. "
            "Keep only facts supported by the context. Return only the final answer."
        ),
        "en": (
            "Rewrite the draft answer into clean English only. Remove other-language "
            "fragments unless they are short exact quotes from the context. Keep only "
            "facts supported by the context. Return only the final answer."
        ),
        "nl": (
            "Rewrite the draft answer into clean Dutch only. Remove other-language "
            "fragments unless they are short exact quotes from the context. Keep only "
            "facts supported by the context. Return only the final answer."
        ),
        "zh": (
            "Rewrite the draft answer into clean Simplified Chinese only. Remove "
            "other-language fragments unless they are short exact quotes from the "
            "context. Keep only facts supported by the context. Return only the final answer."
        ),
        "he": (
            "Rewrite the draft answer into clean Hebrew only. Remove other-language "
            "fragments unless they are short exact quotes from the context. Keep only "
            "facts supported by the context. Return only the final answer."
        ),
    }
    prompt_parts = [
        repair_instructions.get(answer_lang, "Rewrite the draft answer in the requested language only."),
        DIRECT_ANSWER_RULES,
        EVIDENCE_RULES,
    ]
    if role_prompt:
        prompt_parts.append("Role instructions:\n" + role_prompt.strip())
    prompt_parts.append(f"Question:\n{question}")
    prompt_parts.append(f"Context:\n{context}")
    prompt_parts.append(f"Draft answer:\n{draft_answer}")
    prompt_parts.append(_missing_answer_rule(answer_lang))
    prompt_parts.append("Final answer:")
    return "\n\n".join(prompt_parts)


def build_answer_prompt(
    *,
    context: str,
    question: str,
    answer_lang: str | None,
    role_prompt: str | None,
) -> str:
    prompt_parts = [
        "Use only the provided context to answer the question.",
        DIRECT_ANSWER_RULES,
        (
            "For class, level, year or audience, copy the short label from the context verbatim when possible. "
            "Keep digits and Roman numerals. Include both numerical and worded labels when short. "
            "For lists and places, preserve the main items and repeated markers from the context. "
            "If the context also mentions stops or landmarks, prefer the main destination unless the question "
            "explicitly asks for the narrower place."
        ),
        EVIDENCE_RULES,
    ]
    language_guard = build_output_language_guard(answer_lang)
    if language_guard:
        prompt_parts.append(language_guard)
    if role_prompt:
        prompt_parts.append("Role instructions:\n" + role_prompt.strip())
    prompt_parts.append(f"Context:\n{context}")
    prompt_parts.append(f"Question:\n{question}")
    prompt_parts.append(_missing_answer_rule(answer_lang))
    prompt_parts.append("Answer:")
    return "\n\n".join(prompt_parts)


def trigger_reindex():
    return rebuild_index()


def refresh_status() -> str:
    with index_lock:
        return get_localized_status()


def get_indexed_file_count() -> int:
    with index_lock:
        return indexed_file_count


class ReindexHandler(FileSystemEventHandler):
    def on_any_event(self, event):
        if event.is_directory:
            return
        path = Path(getattr(event, "dest_path", None) or event.src_path)
        if path.suffix.lower() not in SUPPORTED_EXTENSIONS:
            return
        try:
            rel_path = path.relative_to(get_docs_path())
        except ValueError:
            rel_path = path
        change_description = f"{event.event_type}: {rel_path}"
        logging.info("Watcher change: %s", change_description)
        mark_index_dirty(change_description)


def start_watcher():
    observer = Observer()
    observer.schedule(ReindexHandler(), str(get_docs_path()), recursive=True)
    observer.start()
    threading.Thread(target=observer.join, daemon=True).start()


# -------------------- RAG --------------------


def ollama_chat(
    context: str,
    question: str,
    model_name: str,
    role_prompt: str | None = None,
) -> str:
    answer_lang = infer_answer_language(role_prompt)
    prompt = build_answer_prompt(
        context=context,
        question=question,
        answer_lang=answer_lang,
        role_prompt=role_prompt,
    )
    return _generate_answer(model_name, prompt, phase="answer", fallback="[Ollama request error]")


def _generate_answer(model_name: str, prompt: str, *, phase: str, fallback: str) -> str:
    if answer_api:
        try:
            return model_backend.generate(model_name, prompt)
        except ServiceError as exc:
            if phase == "language_repair" and exc.code == "dependency_unavailable":
                return fallback
            raise
    # Check before recording a provider call. Search or a previous generation
    # may have outlived the caller, including a cancelled ASGI task.
    timeout = remaining_query_time()
    started = time.perf_counter()
    outcome = "failure"
    error_type = ""
    usage: dict[str, int] = {}
    try:
        answer = model_backend.generate(model_name, prompt, headers=get_ollama_request_headers(),
                                        usage=usage, timeout=timeout)
        outcome = "success"
        return answer
    except Exception as exc:
        error_type = type(exc).__name__
        remaining_query_time()  # A socket timeout at the query deadline is a 504.
        logging.error("Ollama request error (%s)", error_type)
        return fallback
    finally:
        observe_ollama_request(
            "/api/generate",
            outcome,
            time.perf_counter() - started,
            model_name=model_name,
            error_type=error_type,
            generation_phase=phase,
            usage=usage,
        )


def repair_answer_language(
    context: str,
    question: str,
    draft_answer: str,
    model_name: str,
    answer_lang: str,
    role_prompt: str | None = None,
) -> str:
    prompt = build_repair_prompt(
        answer_lang=answer_lang,
        question=question,
        context=context,
        draft_answer=draft_answer,
        role_prompt=role_prompt,
    )
    return _generate_answer(model_name, prompt, phase="language_repair", fallback=draft_answer)


def rag_query_result(
    question: str,
    model_choice: str,
    top_k: int,
    role_prompt: str | None = None,
    *,
    restrict_sources: bool = True,
    strict_errors: bool = True,
    capture_evidence: bool = False,
    evidence_budget: int = 262144,
):
    if type(capture_evidence) is not bool:
        raise ValueError("Invalid private capture selection.")
    if capture_evidence:
        validate_budget(evidence_budget)
    started = time.perf_counter()
    query_k = None
    producer_snapshot = None
    with index_lock:
        current_vectordb = vectordb
        pending_flag = needs_reindex
        root = get_docs_path()
        revision = getattr(current_vectordb, "_localrag_revision", None)
        capture_revision = revision
        if current_vectordb is not None and revision is None:
            revision = f"idx_{uuid.uuid4().hex}"
            current_vectordb._localrag_revision = revision
    model_name = model_choice or MODEL_NAME or DEFAULT_MODEL
    answer_lang = infer_answer_language(role_prompt) or "en"

    def result_value(answer, *, sources=None, debug=None, preview=None, count=0):
        preview = preview or ContextPreview(())
        snapshot = None
        if capture_evidence:
            with index_lock:
                changed = (pending_flag or needs_reindex or vectordb is not current_vectordb
                           or getattr(current_vectordb, "_localrag_revision", None) != revision)
            if changed:
                snapshot = unavailable("P_INDEX_CHANGED", count=count, budget=evidence_budget)
            else:
                snapshot = finish_result(producer_snapshot, answer)
        result = AnswerResult(
            request_id="", answer=answer, model=model_name, answer_language=answer_lang,
            role="analyst", sources=sources or [], index_revision=revision,
            duration_ms=int((time.perf_counter() - started) * 1000),
            context_preview=preview.as_text(), retrieval_debug=debug or [],
        )
        result._display_context = preview
        if capture_evidence:
            result._query_evidence = snapshot
        return result

    def no_documents():
        if strict_errors:
            raise ServiceError("index_not_ready", "The document index is not ready.", 503, True)
        return result_value(t("status_no_documents"))
    if (
        current_vectordb is None
        or getattr(current_vectordb, "index_to_docstore_id", None) is None
    ):
        return no_documents()
    try:
        effective_k = int(top_k) if top_k is not None else DEFAULT_TOP_K
    except (TypeError, ValueError):
        effective_k = DEFAULT_TOP_K
    effective_k = max(1, effective_k)
    max_docs = len(current_vectordb.index_to_docstore_id)
    if max_docs == 0:
        return no_documents()
    query_k = min(effective_k, max_docs)
    timings = query_timings.get()
    query_store = current_vectordb
    # Legacy callers may opt out only for a local answer.
    restrict_sources = restrict_sources or answer_api is not None
    if restrict_sources:
        filter_start = time.perf_counter_ns() if timings is not None else 0
        try:
            _, quoted_files = _quoted_query(question)
            query_store = CorpusStore(current_vectordb, root, lexical_limit=DOC_SCAN_LIMIT,
                                      require_file=SERVER_MODE, preferred_files=quoted_files)
        finally:
            if timings is not None:
                timings.corpus_filter_ns = time.perf_counter_ns() - filter_start
    retrieval_start = time.perf_counter_ns() if timings is not None else 0
    try:
        if capture_evidence:
            retrieval_observation = {}
            docs, debug = retrieve_relevant_docs_with_debug(
                query_store, question, query_k, _query_evidence_observation=retrieval_observation)
        else:
            docs, debug = retrieve_relevant_docs_with_debug(query_store, question, query_k)
    finally:
        if timings is not None:
            timings.retrieval_ns = time.perf_counter_ns() - retrieval_start
    del query_store  # Release the temporary dictionaries before inference.
    if not docs and (strict_errors or answer_api is not None):
        return no_documents()
    # Bind citations and display text before handing the context to the provider.
    # A rejected path would shift every subsequent citation by one position.
    try:
        require_file = restrict_sources and (SERVER_MODE or answer_api is not None)
        sources = source_refs(docs, debug, root, require_file=require_file)
        if answer_api is not None and len(sources) != len(docs):
            raise SourceChanged()
    except SourceChanged:
        mark_index_dirty(store=current_vectordb)
        raise IndexNotReady("changes_detected") from None
    if restrict_sources and len(sources) != len(docs):
        return no_documents()
    files = [source.file for source in sources] if restrict_sources else None
    context = build_llm_context_from_docs(docs, source_files=files)
    if SERVER_MODE:
        preview = build_server_preview(sources)
        debug = [{**row, "source_label": source_label(source)} for row, source in zip(debug, sources)]
    else:
        preview = ContextPreview.from_blocks(
            _document_preview_blocks(docs, root=root, source_files=files), MAX_CONTEXT_DISPLAY_CHARS
        )
    if capture_evidence:
        actual_top_k = retrieval_observation.get("effective_top_k")
        if not docs:
            producer_snapshot = unavailable("P_NO_RETRIEVAL", budget=evidence_budget)
        elif type(actual_top_k) is not int or actual_top_k < 1:
            producer_snapshot = unavailable("P_EFFECTIVE_TOP_K_UNKNOWN", count=len(docs), budget=evidence_budget)
        elif actual_top_k > query_k:
            producer_snapshot = unavailable("P_RESULT_MISMATCH", count=len(docs), budget=evidence_budget)
        projected = []
        for rank, doc in enumerate(docs if producer_snapshot is None else []):
            metadata = getattr(doc, "metadata", None)
            if type(metadata) is not dict or any(type(key) is not str for key in metadata):
                producer_snapshot = unavailable("P_SOURCE_METADATA", count=len(docs), budget=evidence_budget)
                break
            file = files[rank] if files is not None else relative_source(doc, root)
            projected.append({"file": file, "source_sha256": metadata.get("source_sha256"),
                "page_zero_based": metadata.get("page"), "line_start": metadata.get("line_start"),
                "line_end": metadata.get("line_end"), "synthetic_filename": metadata.get("synthetic_source_header", False),
                "text": getattr(doc, "page_content", None)})
        if producer_snapshot is None:
            producer_snapshot = capture_result(projected, model=model_name, index_revision=capture_revision,
                question=question, answer=None, effective_top_k=actual_top_k, role_prompt=role_prompt,
                invalidated=pending_flag, budget=evidence_budget)
    answer = ollama_chat(context, question, model_name, role_prompt=role_prompt)
    result = answer.strip() if isinstance(answer, str) else str(answer)
    if result.startswith(("[Ollama request error", "[No response from LLM")):
        if strict_errors:
            raise AnswerProviderError("The inference dependency is unavailable.")
    elif answer_needs_language_repair(result, answer_lang):
        repaired = repair_answer_language(
            context,
            question,
            result,
            model_name,
            answer_lang or "",
            role_prompt=role_prompt,
        )
        repaired_text = repaired.strip() if isinstance(repaired, str) else str(repaired)
        if repaired_text:
            result = repaired_text
    # Keep the complete answer after language repair. A matching name or label in
    # a retrieved fragment is insufficient evidence to replace a sentence.
    if pending_flag:
        warning = (load_translations(answer_lang)["server_index_changes_detected"] if SERVER_MODE
                   else t("status_changes_detected"))
        result = f"[{warning}]\n\n" + result
    return result_value(result, sources=sources, debug=debug, preview=preview, count=len(docs))


def _rag_query_with_evidence(question, model_choice, top_k, role_prompt=None, *, evidence_budget=262144):
    """Explicit private producer seam; the ordinary pipeline remains default-off."""
    return rag_query_result(question, model_choice, top_k, role_prompt,
                            capture_evidence=True, evidence_budget=evidence_budget)


def rag_query(question, model_choice, top_k, role_prompt=None):
    """Historical tuple adapter used by Gradio and previous callers."""
    result = rag_query_result(question, model_choice, top_k, role_prompt,
                              restrict_sources=False, strict_errors=False)
    return result.answer, result.context_preview


def get_index_snapshot() -> dict:
    with index_lock:
        store = vectordb
        ready = store is not None and bool(getattr(store, "index_to_docstore_id", {}))
        return {"status": index_status_code, "ready": ready and index_status_code in
                {"ready_ask", "ready_loaded", "changes_detected"},
                "indexed_file_count": indexed_file_count,
                "index_revision": getattr(store, "_localrag_revision", None),
                "needs_reindex": needs_reindex}


def get_retrieval_debug_snapshot(question: str, top_k: int) -> List[Dict[str, object]]:
    with index_lock:
        current_vectordb = vectordb
    if current_vectordb is None:
        return []
    try:
        effective_k = int(top_k) if top_k is not None else DEFAULT_TOP_K
    except (TypeError, ValueError):
        effective_k = DEFAULT_TOP_K
    effective_k = max(1, effective_k)
    _, debug_rows = retrieve_relevant_docs_with_debug(current_vectordb, question, effective_k)
    return debug_rows


# -------------------- Models --------------------


def get_default_model(models: List[str] | None = None) -> str:
    available_models = list(models) if models is not None else get_ollama_models()
    if answer_api or not available_models:
        return DEFAULT_MODEL
    for candidate in unique_preserve_order(MODEL_PREFERENCE_ORDER):
        if candidate in available_models:
            return candidate
    return available_models[0]


def fetch_model_inventory() -> list[dict]:
    if answer_api:
        models = model_backend.inventory()
        if WEB_API_MODELS is not None:
            return [item for item in models if item["name"] in WEB_API_MODELS]
        return models
    started = time.perf_counter()
    outcome = "failure"
    error_type = ""
    try:
        models = model_backend.inventory(headers=get_ollama_request_headers())
        outcome = "success"
        return models
    except Exception as exc:
        error_type = type(exc).__name__
        logging.error("Failed to fetch Ollama models (%s)", type(exc).__name__)
        raise ServiceError("dependency_unavailable", "Model inventory is unavailable.", 503, True) from None
    finally:
        observe_ollama_request(
            "/api/tags",
            outcome,
            time.perf_counter() - started,
            error_type=error_type,
        )


def fetch_model_names() -> List[str]:
    return unique_preserve_order([item["name"] for item in fetch_model_inventory()])


def get_ollama_models() -> List[str]:
    # The standalone Gradio picker can still open with an offline backend.
    try:
        return fetch_model_names()
    except ServiceError:
        return []


def get_index_status() -> str:
    with index_lock:
        return get_localized_status()


# -------------------- UI wiring via binder --------------------


def setup_ui():
    # Only the standalone interface uses Gradio. Server and Web use FastAPI.
    import gradio as gr
    from ui import create_interface

    def binder(_demo: gr.Blocks, c: Dict[str, gr.Component]):
        # Language switching

        def _apply_i18n_updates():
            status = (
                f"**{t('docs_folder')}** `{get_docs_path_display()}`\n\n"
                + get_index_status()
            )
            # Обновить brand_html (заголовок и подзаголовок)
            brand_html = (
                f"<div class='app-brand-wrap'>"
                f"<img class='app-logo' src='{c['logo_src'].value}' alt='LocalRAG'/>"
                f"<div class='app-brand-text'>"
                f"<div class='app-title'>{t('app_title')}</div>"
                f"<div class='app-subtitle'>{t('app_subtitle')}</div>"
                f"</div>"
                f"</div>"
            )
            updates = [
                gr.update(value=brand_html),  # brand_html
                gr.update(value=t("refresh_status")),  # refresh_btn
                gr.update(value=t("reindex_docs")),  # reindex_btn
                gr.update(label=t("top_k_label")),  # topk_slider
                gr.update(label=t("model_label")),  # model_dd
                gr.update(
                    label=t("question_label"),
                    placeholder=translations.get("question_placeholder", None),
                ),  # question_tb
                gr.update(value=t("ask_button")),  # ask_btn
                gr.update(label=t("answer_label")),  # answer_tb
                gr.update(label=t("context_accordion")),  # ctx_acc
                gr.update(value=status),  # status_md
            ]
            return updates

        def change_lang(lang_code: str):
            global translations, current_language
            current_language = lang_code
            translations = load_translations(lang_code)
            return _apply_i18n_updates()

        # Refresh
        def on_refresh():
            status = (
                f"**{t('docs_folder')}** `{get_docs_path_display()}`\n\n"
                + refresh_status()
            )
            models = get_ollama_models()
            default = get_default_model(models)
            if not models:
                default_choice = None
            else:
                if default not in models:
                    default = models[0]
                default_choice = default
            return gr.update(value=status), gr.update(
                choices=models, value=default_choice
            )

        c["refresh_btn"].click(fn=on_refresh, outputs=[c["status_md"], c["model_dd"]])

        # Reindex
        c["reindex_btn"].click(fn=trigger_reindex, outputs=[c["status_md"]])

        # Ask
        def on_ask(q, k, temp, model_name):
            return rag_query(q, model_name, int(k))

        c["ask_btn"].click(
            fn=on_ask,
            inputs=[
                c["question_tb"],
                c["topk_slider"],
                c["temp_slider"],
                c["model_dd"],
            ],
            outputs=[c["answer_tb"], c["ctx_md"]],
        )

        # Labels (i18n)
        c["refresh_btn"].value = t("refresh_status")
        c["reindex_btn"].value = t("reindex_docs")
        c["topk_slider"].label = t("top_k_label")
        c["model_dd"].label = t("model_label")
        c["question_tb"].label = t("question_label")
        c["ask_btn"].value = t("ask_button")
        c["answer_tb"].label = t("answer_label")
        c["ctx_acc"].label = t("context_accordion")
        c["topk_slider"].value = DEFAULT_TOP_K

        # Wire language buttons if present
        lang_outputs = [
            c["brand_html"],
            c["refresh_btn"],
            c["reindex_btn"],
            c["topk_slider"],
            c["model_dd"],
            c["question_tb"],
            c["ask_btn"],
            c["answer_tb"],
            c["ctx_acc"],
            c["status_md"],
        ]
        if "lang_en" in c:
            c["lang_en"].click(lambda: change_lang("en"), outputs=lang_outputs)
        if "lang_ru" in c:
            c["lang_ru"].click(lambda: change_lang("ru"), outputs=lang_outputs)
        if "lang_nl" in c:
            c["lang_nl"].click(lambda: change_lang("nl"), outputs=lang_outputs)
        if "lang_zh" in c:
            c["lang_zh"].click(lambda: change_lang("zh"), outputs=lang_outputs)
        if "lang_he" in c:
            c["lang_he"].click(lambda: change_lang("he"), outputs=lang_outputs)

        # Initial status and models
        status = (
            f"**{t('docs_folder')}** `{get_docs_path_display()}`\n\n"
            + get_index_status()
        )
        c["status_md"].value = status
        models = get_ollama_models()
        c["model_dd"].choices = models
        if models:
            default_model = get_default_model(models)
            c["model_dd"].value = default_model if default_model in models else models[0]
        else:
            c["model_dd"].value = None

    demo, _ = create_interface(binder=binder)
    return demo


if __name__ == "__main__":
    from importlib.util import find_spec

    if find_spec("gradio") is None:
        raise SystemExit(
            "The standalone UI needs Gradio. Run python -m pip install -r app/requirements-gradio.txt "
            "from the project root."
        )
    from ui import interface_css

    start_watcher()
    if not load_persisted_index():
        rebuild_index()
    demo_app = setup_ui()
    # Serve custom favicon if present
    _fav = BASE_DIR / "static" / "favicon.ico"
    favicon = str(_fav) if _fav.exists() else None
    demo_app.launch(server_name="0.0.0.0", server_port=7860, favicon_path=favicon, css=interface_css())
