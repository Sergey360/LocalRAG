import os
from dataclasses import dataclass, field
from urllib.parse import urlsplit


DEFAULT_LLM_MODEL = "gemma4:12b-it-qat"
LIGHT_LLM_MODEL = "gemma4:e4b-it-qat"


def boolean(name: str, default: bool) -> bool:
    value = os.environ.get(name)
    if value is None:
        return default
    if value.lower() not in {"0", "1", "true", "false"}:
        raise ValueError(f"Invalid {name}.")
    return value.lower() in {"1", "true"}


def integer(name: str, default: int, low: int, high: int) -> int:
    try:
        value = int(os.environ.get(name, str(default)))
    except ValueError:
        raise ValueError(f"Invalid {name}.") from None
    if not low <= value <= high:
        raise ValueError(f"Invalid {name}.")
    return value


def allowed_models_from_env(default: str) -> tuple[str, ...]:
    names = os.environ.get("LOCALRAG_ALLOWED_MODELS", default).split(",")
    return tuple(dict.fromkeys(name.strip() for name in names if name.strip()))


@dataclass(frozen=True)
class ModelAPI:
    """An operator-selected endpoint. Only host is suitable for the user interface."""

    base_url: str = field(repr=False)
    key: str = field(repr=False, default="")

    @property
    def host(self) -> str:
        return urlsplit(self.base_url).netloc

    @staticmethod
    def normalize_url(url: str, option: str) -> str:
        """Share endpoint validation with the standalone, standard-library CLI."""
        try:
            parts = urlsplit(url)
            if (parts.scheme not in ("https", "http") or not parts.hostname or parts.port == 0
                    or parts.username is not None or any(c in url for c in "?#\\")
                    or any(c.isspace() or not c.isprintable() for c in url)):
                raise ValueError()
        except ValueError:
            raise ValueError(f"{option} must be an HTTP(S) URL without credentials, query or fragment.") from None
        return url.rstrip("/")

    @classmethod
    def from_env(cls, role: str):
        model_var = {"answer": "LLM_MODEL", "embedding": "EMBED_MODEL"}[role]
        prefix = f"LOCALRAG_{role.upper()}_API_"
        url = os.environ.get(prefix + "BASE_URL", "")
        key = os.environ.get(prefix + "KEY", "")
        if not url and not key:
            return None
        url = cls.normalize_url(url, prefix + "BASE_URL")
        if key and (not key.isascii() or not key.isprintable() or " " in key):
            raise ValueError(f"{prefix}KEY must be a printable ASCII token without whitespace.")
        from localrag.domain.models import ModelOperation
        try:
            ModelOperation(model=os.environ.get(model_var, ""))
        except ValueError:
            raise ValueError(f"Set {model_var} to the exact model ID for the {role} API.") from None
        return cls(url, key)


@dataclass(frozen=True)
class ServerSettings:
    mode: str = "web"
    auth_enabled: bool = False
    ui_enabled: bool = True
    admin_enabled: bool = True
    docs_enabled: bool = True
    metrics_enabled: bool = True
    keys_file: str | None = None
    default_model: str = DEFAULT_LLM_MODEL
    allowed_models: tuple[str, ...] = (DEFAULT_LLM_MODEL,)
    max_queue_size: int = 8
    query_timeout_seconds: float = 300
    max_body_bytes: int = 65536
    max_question_chars: int = 8000
    max_top_k: int = 50
    model_changes_enabled: bool = True
    answer_api: ModelAPI | None = field(default=None, repr=False)
    embedding_api: ModelAPI | None = field(default=None, repr=False)

    @classmethod
    def from_env(cls):
        mode = os.environ.get("LOCALRAG_MODE", "web")
        if mode not in {"web", "server", "api-only"}:
            raise ValueError("Invalid LOCALRAG_MODE.")
        server = mode != "web"
        auth = boolean("LOCALRAG_AUTH_ENABLED", server)
        if server and not auth:
            raise ValueError("Server modes require authentication.")
        if integer("LOCALRAG_MAX_CONCURRENT_QUERIES", 1, 1, 1) != 1:
            raise ValueError("Only one inference worker is supported.")
        if integer("WEB_CONCURRENCY", 1, 1, 1) != 1:
            raise ValueError("Only one ASGI worker is supported.")
        answer_api = ModelAPI.from_env("answer")
        embedding_api = ModelAPI.from_env("embedding")
        default = (os.environ.get("LLM_MODEL") or os.environ.get("OLLAMA_MODEL")
                   or os.environ.get("MODEL_NAME") or DEFAULT_LLM_MODEL)
        allowed = allowed_models_from_env(default)
        from localrag.domain.models import ModelOperation
        try:
            for name in allowed:
                ModelOperation(model=name)
        except ValueError:
            # Pydantic includes the operator's input in its default diagnostic.
            raise ValueError("Invalid model name in the default or allowed models.") from None
        if default not in allowed:
            raise ValueError("Default model must be allowed.")
        return cls(
            mode=mode, auth_enabled=auth, ui_enabled=mode != "api-only" and
            boolean("LOCALRAG_UI_ENABLED", not server), admin_enabled=boolean("LOCALRAG_ADMIN_ENABLED", True),
            docs_enabled=boolean("LOCALRAG_DOCS_ENABLED", not server),
            metrics_enabled=boolean("LOCALRAG_METRICS_ENABLED", not server),
            keys_file=os.environ.get("LOCALRAG_API_KEYS_FILE"), default_model=default, allowed_models=allowed,
            max_queue_size=integer("LOCALRAG_MAX_QUEUE_SIZE", 8, 0, 1000),
            query_timeout_seconds=integer("LOCALRAG_QUERY_TIMEOUT_SECONDS", 300, 1, 3600),
            max_body_bytes=integer("LOCALRAG_MAX_BODY_BYTES", 65536, 1024, 1048576),
            max_question_chars=integer("LOCALRAG_MAX_QUESTION_CHARS", 8000, 1, 8000),
            max_top_k=integer("LOCALRAG_MAX_TOP_K", 50, 1, 50),
            model_changes_enabled=boolean("LOCALRAG_MODEL_CHANGES_ENABLED", True) and answer_api is None,
            answer_api=answer_api, embedding_api=embedding_api,
        )
