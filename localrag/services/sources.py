import math
import stat
from pathlib import Path, PureWindowsPath
from types import SimpleNamespace

from localrag.domain.models import SourceRef


class SourceChanged(Exception):
    """The selected file no longer matches the text in the index."""


def source_version(info) -> tuple[int, int]:
    return info.st_size, info.st_mtime_ns


class CorpusStore:
    """Keep lexical rows within the scan limit and count all allowed vector slots."""

    def __init__(self, store, root, *, lexical_limit: int | None = None, require_file: bool = False,
                 preferred_files=()):
        self.store = store
        self.root = root
        self.require_file = require_file
        self.docstore = getattr(store, "docstore", None)
        mapping = getattr(store, "index_to_docstore_id", {}) or {}
        if self.docstore is None:
            self.index_to_docstore_id = mapping
            self.permitted_count = len(mapping)
        else:
            paths = {}
            documents = {}
            self.index_to_docstore_id = {}
            self.permitted_count = 0
            # Negative slices need the end of the filtered sequence.
            bounded = lexical_limit is not None and lexical_limit >= 0
            prioritize = preferred_files and bounded and 0 < lexical_limit < len(mapping)
            ordinary, extras, represented = [], [], set()
            for index, doc_id in mapping.items():
                doc = self.docstore.search(doc_id)
                source = _checked_source(doc, root, require_file, paths)
                if source is None:
                    continue
                self.permitted_count += 1
                if bounded and doc_id in documents:
                    continue
                if prioritize:
                    # A copied citation can point beyond the lexical window.
                    # Keep one passage per named file before extra passages.
                    named = source in preferred_files or source.rpartition("/")[2] in preferred_files
                    passage = named and not doc.metadata.get("synthetic_source_header")
                    if len(documents) == lexical_limit:
                        if passage and ordinary:
                            victim = ordinary.pop()
                        elif passage and source not in represented and extras:
                            victim = extras.pop()
                        else:
                            continue
                        del documents[self.index_to_docstore_id.pop(victim)]
                    if not passage:
                        ordinary.append(index)
                    elif source in represented:
                        extras.append(index)
                    else:
                        represented.add(source)
                elif bounded and len(documents) >= lexical_limit:
                    continue
                self.index_to_docstore_id[index] = doc_id
                documents[doc_id] = doc
            self.docstore = SimpleNamespace(_dict=documents, search=documents.get)
        # A removed file still occupies positions in the loaded FAISS index.
        self.skipped_slots = len(mapping) - self.permitted_count if require_file else 0

    def similarity_search_with_score(self, question, k):
        if hasattr(self.store, "similarity_search_with_score"):
            values = self.store.similarity_search_with_score(question, k=k)
        else:
            values = [(doc, None) for doc in self.store.similarity_search(question, k=k)]
        paths = {}
        return [(doc, score) for doc, score in values
                if _checked_source(doc, self.root, self.require_file, paths) is not None]


def corpus_relative_path(raw, root: Path, *, strict_io: bool = False, require_file: bool = False,
                         expected_version: tuple[int, int] | None = None) -> str | None:
    """Reject redirected paths. Server queries also require an existing regular file."""
    if not isinstance(raw, (str, Path)) or not str(raw):
        return None
    try:
        path = Path(raw)
        if path.is_absolute():
            path = path.relative_to(root)
        if not path.parts or ".." in path.parts or PureWindowsPath(path.as_posix()).anchor:
            return None
        value = path.as_posix()
        if "\\" in value or any(ord(char) < 32 for char in value):
            return None
        # Inspect the original components. resolve() alone silently accepts a
        # link pointing back inside and attributes the chunk to its target.
        candidate = root
        for part in path.parts:
            if PureWindowsPath(part).drive:
                return None
            candidate = candidate / part
            try:
                info = candidate.lstat()
            except FileNotFoundError:
                if strict_io:
                    raise
                if require_file:
                    return None
                break
            if stat.S_ISLNK(info.st_mode) or (
                getattr(info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
            ):
                return None
        if require_file:
            if not stat.S_ISREG(info.st_mode):
                return None
            if expected_version is not None and source_version(info) != expected_version:
                raise SourceChanged()
        resolved = (root / path).resolve().relative_to(root.resolve())
        return resolved.as_posix() if resolved.parts else None
    except OSError:
        if strict_io:
            raise
        return None
    except (ValueError, RuntimeError):
        return None


def _checked_source(document, root: Path, require_file: bool, paths: dict[str, str | None] | None,
                    *, check_version: bool = False) -> str | None:
    # A NAS file can contribute many passages. Share only exact strings within
    # one pass. Each scan, vector result set and final selection starts fresh.
    metadata = getattr(document, "metadata", None)
    if not isinstance(metadata, dict):
        return None
    raw = metadata.get("source")
    cacheable = paths is not None and type(raw) is str
    if cacheable and raw in paths:
        return paths[raw]
    version = metadata.get("_source_version") if check_version else None
    value = corpus_relative_path(raw, root, require_file=require_file, expected_version=version)
    if cacheable:
        paths[raw] = value
    return value


def relative_source(document, root: Path, *, require_file: bool = False) -> str | None:
    return _checked_source(document, root, require_file, None)


def source_refs(documents: list, debug_rows: list[dict], root: Path, *, require_file: bool = False) -> list[SourceRef]:
    sources = []
    paths = {}
    for rank, document in enumerate(documents):
        # A stale hit must stop this answer, without blocking unrelated questions.
        file = _checked_source(document, root, require_file, paths, check_version=True)
        if file is None:
            continue
        metadata = getattr(document, "metadata", {}) or {}
        synthetic = bool(metadata.get("synthetic_source_header"))
        page = metadata.get("page")
        page = page + 1 if type(page) is int and page >= 0 and not synthetic else None
        start, end = metadata.get("line_start"), metadata.get("line_end")
        if synthetic or type(start) is not int or type(end) is not int or start < 1 or end < start:
            start, end = None, None
        score = debug_rows[rank].get("score") if rank < len(debug_rows) else None
        try:
            score = float(score) if type(score) in (float, int) else None
        except OverflowError:
            # An unrepresentable score must not discard an otherwise valid source.
            score = None
        if score is not None and not math.isfinite(score):
            score = None
        sources.append(SourceRef(
            file=file, page=page, line_start=start, line_end=end,
            excerpt=str(getattr(document, "page_content", "") or "")[:2000],
            score=score, score_kind="hybrid_rank" if score is not None else None,
            synthetic=synthetic,
        ))
    return sources


def source_label(source: SourceRef) -> str:
    parts = [source.file]
    if source.page is not None:
        parts.append(f"page {source.page}")
    if source.line_start is not None:
        parts.append(f"lines {source.line_start}-{source.line_end}")
    if source.synthetic:
        parts.append("filename metadata")
    return "[" + " | ".join(parts) + "]"


def source_preview(sources: list[SourceRef]) -> str:
    return "\n---\n".join(f"{source_label(source)}\n{source.excerpt}" for source in sources)
