"""Private copied query evidence, not runtime provenance or qualification.

Pure stdlib: callers supply already confined metadata from the one retrieval.
No I/O, retrieval, HTML parsing, source/model hashing or public serialization.
"""
from dataclasses import dataclass, replace
import hashlib
import json
import re

API_VERSION = "1.0.0"
DEFAULT_CAPTURE_BUDGET = 262144
MAX_CAPTURE_BUDGET = 4194304
_MISSING = ("build", "model_digest", "corpus_index_lineage", "generation_refinement_policy")


class QueryEvidenceError(ValueError):
    def __init__(self, code):
        self.code = code
        super().__init__(code)


@dataclass(frozen=True, slots=True, repr=False)
class ChunkSnapshot:
    file: str
    source_sha256: str | None
    source_digest_origin: str | None
    physical_page: int | None
    line_range: tuple[int, int] | None
    synthetic_filename: bool
    text: str
    text_sha256: str


@dataclass(frozen=True, slots=True, repr=False)
class RequestContext:
    request_id: str
    question_sha256: str
    requested_top_k: int
    role: str
    role_style: str
    answer_language: str
    role_prompt_sha256: str


@dataclass(frozen=True, slots=True, repr=False)
class QueryEvidence:
    status: str = "unavailable"
    stage: str = "producer"
    codes: tuple[str, ...] = ()
    chunks: tuple[ChunkSnapshot, ...] = ()
    chunks_sha256: str | None = None
    source_record_count: int = 0
    evidence_bytes: int = 0
    budget: int = DEFAULT_CAPTURE_BUDGET
    model: str | None = None
    index_revision: str | None = None
    question_sha256: str | None = None
    answer_sha256: str | None = None
    effective_top_k: int | None = None
    role_prompt_sha256: str | None = None
    request_id: str | None = None
    requested_top_k: int | None = None
    role: str | None = None
    role_style: str | None = None
    answer_language: str | None = None
    partial_policy_only: bool = True
    missing_provenance: tuple[str, ...] = _MISSING
    qualification: str = "unavailable"


def validate_budget(value):
    if type(value) is not int or not 1 <= value <= MAX_CAPTURE_BUDGET:
        raise QueryEvidenceError("E_BUDGET")
    return value


def _utf8(value, *, nonempty=False):
    if type(value) is not str or (nonempty and not value.strip()):
        raise QueryEvidenceError("P_SOURCE_METADATA")
    try:
        return value.encode("utf-8")
    except UnicodeError as exc:
        raise QueryEvidenceError("P_UTF8") from exc


def _hash_text(value, *, nonempty=False):
    return hashlib.sha256(_utf8(value, nonempty=nonempty)).hexdigest()


def _integer(value, minimum=1):
    if type(value) is not int or not minimum <= value <= 2147483647:
        raise QueryEvidenceError("P_SOURCE_METADATA")


def _source_id(value):
    if type(value) is not str or not value.strip():
        raise QueryEvidenceError("P_SOURCE_PATH")
    _utf8(value, nonempty=True)
    if len(value) > 1024:
        raise QueryEvidenceError("P_SOURCE_PATH")
    parts = value.split("/")
    devices = {"CON", "PRN", "AUX", "NUL", "CONIN$", "CONOUT$"} | {
        prefix + digit for prefix in ("COM", "LPT") for digit in "123456789¹²³"}
    if (any(char in value for char in '\\:<>|?*"') or any(ord(char) < 32 or ord(char) == 127 for char in value)
            or any(part in {"", ".", ".."} or part.endswith((" ", "."))
                   or part.split(".")[0].rstrip(" ").upper() in devices for part in parts)):
        raise QueryEvidenceError("P_SOURCE_PATH")


def unavailable(code, *, count=0, budget=DEFAULT_CAPTURE_BUDGET, evidence_bytes=0):
    return QueryEvidence(codes=(code,), source_record_count=count, budget=validate_budget(budget), evidence_bytes=evidence_bytes)


def _chunk_data(chunks):
    if type(chunks) is not tuple or any(type(chunk) is not ChunkSnapshot for chunk in chunks):
        raise QueryEvidenceError("P_RESULT_MISMATCH")
    return [{"file": c.file, "source_sha256": c.source_sha256, "source_digest_origin": c.source_digest_origin, "physical_page": c.physical_page,
             "line_range": list(c.line_range) if c.line_range is not None else None,
             "synthetic_filename": c.synthetic_filename, "text": c.text, "text_sha256": c.text_sha256} for c in chunks]


def _canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")


def _seal(snapshot):
    chunks = _chunk_data(snapshot.chunks)
    payload = {field: getattr(snapshot, field) for field in snapshot.__dataclass_fields__
               if field not in {"chunks", "evidence_bytes"}}
    payload.update(schema_version="localrag.query-evidence.v1", chunks=chunks)
    size = len(_canonical(payload))
    if size > snapshot.budget:
        codes = snapshot.codes + (() if "P_EVIDENCE_BUDGET" in snapshot.codes else ("P_EVIDENCE_BUDGET",))
        return replace(snapshot, status="unavailable", codes=codes, chunks=(), chunks_sha256=None,
                       evidence_bytes=max(size, snapshot.evidence_bytes))
    return replace(snapshot, evidence_bytes=max(size, snapshot.evidence_bytes))


def capture_result(records, *, model, index_revision, question, answer, effective_top_k,
                   role_prompt=None, invalidated=False, budget=DEFAULT_CAPTURE_BUDGET):
    """Copy projected metadata/text BEFORE public source/preview truncation."""
    validate_budget(budget)
    count = len(records) if type(records) is list else 0
    if type(invalidated) is not bool:
        return unavailable("P_SOURCE_METADATA", count=count, budget=budget)
    if invalidated:
        return unavailable("P_INDEX_CHANGED", count=count, budget=budget)
    if index_revision is None:
        return unavailable("P_INDEX_REVISION_UNKNOWN", count=count, budget=budget)
    if type(records) is not list or not records:
        return unavailable("P_NO_RETRIEVAL", count=count, budget=budget)
    try:
        _utf8(model, nonempty=True)
        _utf8(index_revision, nonempty=True)
        _integer(effective_top_k)
        if count > effective_top_k:
            return unavailable("P_RESULT_MISMATCH", count=count, budget=budget)
        question_hash = _hash_text(question)
        answer_hash = _hash_text(answer) if answer is not None else None
        prompt_hash = _hash_text(role_prompt) if role_prompt is not None else None
        chunks = []
        for row in records:
            keys = {"file", "source_sha256", "page_zero_based", "line_start", "line_end", "synthetic_filename", "text"}
            if type(row) is not dict or any(type(key) is not str for key in row) or set(row) != keys:
                raise QueryEvidenceError("P_SOURCE_METADATA")
            _source_id(row["file"])
            digest = row["source_sha256"]
            if digest is not None and (type(digest) is not str or re.fullmatch(r"[0-9a-f]{64}", digest) is None):
                raise QueryEvidenceError("P_SOURCE_METADATA")
            if type(row["synthetic_filename"]) is not bool:
                raise QueryEvidenceError("P_SOURCE_METADATA")
            page, start, end = row["page_zero_based"], row["line_start"], row["line_end"]
            for value, minimum in ((page, 0), (start, 1), (end, 1)):
                if value is not None:
                    _integer(value, minimum)
            if (start is None) != (end is None) or (start is not None and start > end):
                raise QueryEvidenceError("P_SOURCE_METADATA")
            synthetic = row["synthetic_filename"]
            physical_page = page + 1 if row["file"].lower().endswith(".pdf") and page is not None and not synthetic else None
            lines = (start, end) if row["file"].lower().endswith(".txt") and start is not None and not synthetic else None
            chunks.append(ChunkSnapshot(row["file"], digest, "chunk_metadata" if digest is not None else None, physical_page, lines, synthetic,
                                        row["text"], _hash_text(row["text"])))
        chunks = tuple(chunks)
        chunk_hash = hashlib.sha256(_canonical(_chunk_data(chunks))).hexdigest()
        missing = _MISSING + (("source_digests",) if any(c.source_sha256 is None for c in chunks) else ())
        return _seal(QueryEvidence(status="captured", chunks=chunks, chunks_sha256=chunk_hash,
            source_record_count=count, budget=budget, model=model, index_revision=index_revision,
            question_sha256=question_hash, answer_sha256=answer_hash, effective_top_k=effective_top_k,
            role_prompt_sha256=prompt_hash, missing_provenance=missing))
    except QueryEvidenceError as exc:
        return unavailable(exc.code, count=count, budget=budget)


def finish_result(snapshot, answer, *, invalidated=False):
    """Finalize the pre-generation copied chunks with this pipeline's answer."""
    if type(snapshot) is not QueryEvidence:
        return unavailable("P_NO_RETRIEVAL")
    if type(invalidated) is not bool:
        return unavailable("P_SOURCE_METADATA", count=snapshot.source_record_count, budget=snapshot.budget)
    if invalidated:
        return unavailable("P_INDEX_CHANGED", count=snapshot.source_record_count, budget=snapshot.budget)
    try:
        return _seal(replace(snapshot, answer_sha256=_hash_text(answer)))
    except QueryEvidenceError as exc:
        return unavailable(exc.code, count=snapshot.source_record_count, budget=snapshot.budget)


def request_context(*, request_id, question, requested_top_k, role, role_style, answer_language, role_prompt):
    """Partial pre-call request policy; never full effective-policy provenance."""
    try:
        for value in (request_id, role, role_style, answer_language):
            _utf8(value, nonempty=True)
        _integer(requested_top_k)
        return RequestContext(request_id, _hash_text(question), requested_top_k, role, role_style,
                              answer_language, _hash_text(role_prompt))
    except QueryEvidenceError as exc:
        raise QueryEvidenceError("P_REQUEST_BINDING") from exc


def bind_result(snapshot, context, *, model, index_revision, answer):
    """Bind the one returned result; never overwrite it to satisfy a request."""
    if type(snapshot) is not QueryEvidence:
        snapshot = unavailable("P_CAPTURE_MISSING")
    if type(snapshot.status) is not str or snapshot.status not in {"captured", "unavailable"}:
        return unavailable("P_RESULT_MISMATCH")
    if type(context) is not RequestContext:
        return unavailable("P_REQUEST_BINDING", count=snapshot.source_record_count, budget=snapshot.budget)
    if snapshot.status == "captured":
        try:
            for value in (snapshot.model, snapshot.index_revision, snapshot.question_sha256, snapshot.answer_sha256,
                          snapshot.chunks_sha256, context.request_id, context.question_sha256, context.role,
                          context.role_style, context.answer_language, context.role_prompt_sha256):
                _utf8(value, nonempty=True)
            if snapshot.role_prompt_sha256 is not None:
                _utf8(snapshot.role_prompt_sha256)
            _integer(context.requested_top_k)
            _integer(snapshot.effective_top_k)
            _integer(snapshot.source_record_count)
            valid = (type(snapshot.stage) is str and snapshot.stage == "producer"
                     and type(snapshot.chunks) is tuple and len(snapshot.chunks) == snapshot.source_record_count
                     and snapshot.source_record_count <= snapshot.effective_top_k <= context.requested_top_k
                     and snapshot.model == model and snapshot.index_revision == index_revision
                     and snapshot.question_sha256 == context.question_sha256
                     and snapshot.answer_sha256 == _hash_text(answer)
                     and snapshot.role_prompt_sha256 == context.role_prompt_sha256
                     and snapshot.chunks_sha256 == hashlib.sha256(_canonical(_chunk_data(snapshot.chunks))).hexdigest())
        except QueryEvidenceError:
            valid = False
        if not valid:
            count = len(snapshot.chunks) if type(snapshot.chunks) is tuple else 0
            snapshot = unavailable("P_RESULT_MISMATCH", count=count, budget=snapshot.budget,
                                   evidence_bytes=snapshot.evidence_bytes)
    try:
        _utf8(model, nonempty=True)
        if index_revision is not None:
            _utf8(index_revision, nonempty=True)
        actual_answer_hash = _hash_text(answer)
    except QueryEvidenceError:
        return unavailable("P_RESULT_MISMATCH", count=snapshot.source_record_count, budget=snapshot.budget)
    return _seal(replace(snapshot, stage="service", model=model, index_revision=index_revision,
        question_sha256=context.question_sha256, answer_sha256=actual_answer_hash, request_id=context.request_id,
        requested_top_k=context.requested_top_k, role=context.role, role_style=context.role_style,
        answer_language=context.answer_language))
