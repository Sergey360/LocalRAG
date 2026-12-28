from collections.abc import Iterable
from dataclasses import dataclass
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, PrivateAttr, field_validator, model_validator


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class QueryRequest(StrictModel):
    question: str = Field(min_length=1, max_length=8000)
    model: str | None = Field(default=None, min_length=1, max_length=200,
                              pattern=r"^[A-Za-z0-9][A-Za-z0-9._:/-]*$")
    role: str = Field(default="analyst", pattern=r"^[a-z0-9][a-z0-9_-]{0,63}$")
    role_style: Literal["concise", "balanced", "detailed"] | None = None
    answer_language: Literal["en", "ru", "nl", "zh", "he"] | None = None
    top_k: int = Field(default=8, ge=1, le=50)
    include_sources: bool = True

    @field_validator("question")
    @classmethod
    def nonblank_question(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("Question must be nonblank.")
        return value


class SourceRef(StrictModel):
    file: str
    page: int | None = None
    line_start: int | None = None
    line_end: int | None = None
    excerpt: str
    score: float | None = None
    score_kind: Literal["hybrid_rank"] | None = None
    synthetic: bool = False


@dataclass(frozen=True, slots=True)
class ContextPreview:
    """Bounded display labels and excerpts from a single retrieval."""

    blocks: tuple[tuple[str, str], ...]
    truncated: bool = False

    @classmethod
    def from_blocks(cls, blocks: Iterable[tuple[str, str]], limit: int) -> "ContextPreview":
        visible = []
        for label, excerpt in blocks:
            # Charge the legacy text separators without interpreting document text.
            if visible:
                limit -= len("\n---\n")
            limit -= len(label) + 1
            if limit < 0:
                return cls(tuple(visible), truncated=True)
            if len(excerpt) > limit:
                prefix = excerpt[:limit].rstrip()
                if prefix:
                    visible.append((label, prefix))
                return cls(tuple(visible), truncated=True)
            visible.append((label, excerpt))
            limit -= len(excerpt)
        return cls(tuple(visible))

    def as_text(self) -> str:
        text = "\n---\n".join(f"{label}\n{excerpt}" for label, excerpt in self.blocks)
        if self.truncated:
            text += "\n\n... (context truncated; adjust TOP_K or MAX_CONTEXT_DISPLAY_CHARS)"
        return text


class AnswerResult(StrictModel):
    _query_evidence: object | None = PrivateAttr(default=None)
    _display_context: ContextPreview | None = PrivateAttr(default=None)

    request_id: str
    answer: str
    model: str
    answer_language: str
    role: str
    role_style: str = "balanced"
    sources: list[SourceRef] = Field(default_factory=list)
    index_revision: str | None
    duration_ms: int
    # Presentation compatibility data stays outside the public JSON contract.
    context_preview: str = Field(default="", exclude=True)
    retrieval_debug: list[dict] = Field(default_factory=list, exclude=True)


class ModelOperation(StrictModel):
    model: str = Field(min_length=1, max_length=200,
                       pattern=r"^[A-Za-z0-9][A-Za-z0-9._:/-]*$")


class ConfigPatch(StrictModel):
    default_model: str | None = Field(default=None, min_length=1, max_length=200,
                                      pattern=r"^[A-Za-z0-9][A-Za-z0-9._:/-]*$")
    allowed_models: list[str] | None = Field(default=None, min_length=1, max_length=100)

    @field_validator("allowed_models")
    @classmethod
    def validate_names(cls, value):
        if value is not None:
            for name in value:
                ModelOperation(model=name)
            if len(set(value)) != len(value):
                raise ValueError("Duplicate model names.")
        return value

    @model_validator(mode="after")
    def require_patch(self):
        if self.default_model is None and self.allowed_models is None:
            raise ValueError("No configuration fields supplied.")
        return self


class IndexStatus(StrictModel):
    status: str
    ready: bool
    indexed_file_count: int
    index_revision: str | None
    needs_reindex: bool


class ModelInfo(StrictModel):
    name: str
    available: bool


class ModelList(StrictModel):
    default_model: str
    models: list[ModelInfo]
    model_changes_enabled: bool = True


class RoleInfo(StrictModel):
    id: str
    name: str
    custom: bool


class RoleList(StrictModel):
    default_role: str
    roles: list[RoleInfo]
    styles: list[str]
    languages: list[str]


class ErrorDetail(StrictModel):
    code: str
    message: str
    request_id: str
    retryable: bool


class ErrorResponse(StrictModel):
    error: ErrorDetail


class Job(StrictModel):
    job_id: str
    kind: Literal["index_rebuild", "model_pull", "model_delete"]
    status: Literal["queued", "running", "succeeded", "failed"]
    created_at: str
    started_at: str | None
    finished_at: str | None
    request_id: str
    result: dict | None
    error: ErrorDetail | None


class SafeConfig(StrictModel):
    mode: Literal["web", "server", "api-only"]
    ui_enabled: bool
    auth_enabled: bool
    admin_enabled: bool
    default_model: str
    allowed_models: list[str]
    max_queue_size: int
    concurrent_queries: Literal[1]
    query_timeout_seconds: float
    max_body_bytes: int
    max_question_chars: int
    max_top_k: int
    jobs_lifecycle: Literal["process_memory"]
