"""Private producer boundary with actual orchestration source and fake inference.

No app/main import, startup, model, corpus scan, network or container action.
"""
import ast
import asyncio
import builtins
import copy
from dataclasses import FrozenInstanceError, replace
import hashlib
import json
from pathlib import Path
import socket
import subprocess
import sys
import threading
import time
from types import SimpleNamespace
from typing import List
import uuid

import pytest

from localrag.domain.errors import AnswerProviderError, ServiceError
from localrag.domain.models import AnswerResult, ContextPreview, QueryRequest
from localrag.runtime import query_evidence as evidence
from localrag.runtime.execution import query_timings
from localrag.services.query import QueryPolicy, QueryService
from localrag.services.sources import CorpusStore, relative_source, source_label, source_refs

ROOT = Path(__file__).resolve().parents[1]
TYPO = "История СССР. Часть 3. 10 класс. (А.М. Пенкратова. 1952 год).pdf"
SECRET = "PRIVATE_FULL_CHUNK_SUFFIX"


def policy():
    return QueryPolicy("archivist", "Archivist", "balanced", "ru", None, "resolved role prompt")


@pytest.fixture
def backend(tmp_path):
    """Compile unchanged actual function bodies, supplying only light fake deps."""
    tree = ast.parse((ROOT / "app/app.py").read_text(encoding="utf-8"))
    names = {"rag_query_result", "_rag_query_with_evidence", "rag_query", "_document_preview_blocks",
             "build_context_preview_from_docs", "build_llm_context_from_docs", "format_document_source_label",
             "_source_location_parts", "build_server_preview"}
    functions = [node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name in names]
    assert {node.name for node in functions} == names
    root = tmp_path / "fake-corpus"
    docs = [SimpleNamespace(page_content=("prefix " * 700 + SECRET if i == 0 else "chunk " + str(i)),
        metadata={"source": str(root / (TYPO if i == 2 else "file" + str(i) + (".txt" if i == 1 else ".pdf"))),
                  "page": i if i != 1 else None, "line_start": 1, "line_end": 4}) for i in range(5)]
    calls = {"retrieve": 0, "generate": 0, "repair": 0, "contexts": []}
    store = SimpleNamespace(index_to_docstore_id={i: str(i) for i in range(5)}, _localrag_revision="idx_fake")
    namespace = dict(time=time, uuid=uuid, Path=Path, List=List, AnswerResult=AnswerResult, ServiceError=ServiceError,
        query_timings=query_timings, ContextPreview=ContextPreview, AnswerProviderError=AnswerProviderError,
        index_lock=threading.RLock(), vectordb=store, needs_reindex=False, get_docs_path=lambda: root,
        MODEL_NAME="fake-model", DEFAULT_MODEL="fake-model", DEFAULT_TOP_K=8, MAX_CONTEXT_DISPLAY_CHARS=2000,
        DOC_SCAN_LIMIT=12000,
        SERVER_MODE=False, answer_api=None, infer_answer_language=lambda prompt: "ru", source_refs=source_refs,
        source_label=source_label, relative_source=relative_source,
        capture_result=evidence.capture_result, finish_result=evidence.finish_result,
        unavailable=evidence.unavailable, validate_budget=evidence.validate_budget,
        _quoted_query=lambda question: ([], {}),
        CorpusStore=lambda value, root, *, lexical_limit, require_file, preferred_files: value,
        _container_path_to_display=lambda path: str(path), t=lambda key: key)
    def retrieve(value, question, topk, *, _query_evidence_observation=None):
        calls["retrieve"] += 1; calls["topk"] = topk
        calls["observation"] = _query_evidence_observation
        if _query_evidence_observation is not None:
            _query_evidence_observation["effective_top_k"] = topk
        return docs, [{"score": 1.0} for _ in docs]
    def generate(context, question, model, role_prompt=None):
        calls["generate"] += 1; calls["contexts"].append(context)
        return "  draft  "
    def repair(context, question, draft, *args, **kwargs):
        assert draft == "draft" and context == calls["contexts"][0]
        calls["repair"] += 1
        return "  А. Б. Серов — редактор.\n\nАвтор неизвестен.  "
    namespace.update(retrieve_relevant_docs_with_debug=retrieve, ollama_chat=generate,
        answer_needs_language_repair=lambda *args: False, repair_answer_language=repair)
    exec(compile(ast.fix_missing_locations(ast.Module(body=functions, type_ignores=[])), str(ROOT / "app/app.py"), "exec"), namespace)
    provider = SimpleNamespace(rag_query=namespace["rag_query_result"], _rag_query_with_evidence=namespace["_rag_query_with_evidence"])
    return namespace, docs, calls, QueryService(provider)


def run(backend, *, capture=True, **kwargs):
    return backend[3].run("actual question", "actual-model", 20, policy(), "req_actual",
                          capture_evidence=capture, **kwargs)


def actual_entry_backend(backend, *, confined=5, selected_limit=None):
    """Real CorpusStore/cap/observation; deterministic retrieval remainder only."""
    namespace, docs, calls, _ = backend
    root = namespace["get_docs_path"]()
    for i, doc in enumerate(docs[confined:], confined):
        doc.metadata["source"] = str(root.parent / ("outside" + str(i) + ".pdf"))
    namespace["vectordb"].docstore = SimpleNamespace(search=lambda value: docs[int(value)])
    namespace["CorpusStore"] = CorpusStore
    tree = ast.parse((ROOT / "app/app.py").read_text(encoding="utf-8"))
    original = next(node for node in tree.body if isinstance(node, ast.FunctionDef)
                    and node.name == "retrieve_relevant_docs_with_debug")
    entry = copy.deepcopy(original)
    # Execute the original entry through its observation, stopping before any
    # candidate search/scoring. No copy of the cap calculation lives in tests.
    stop = next(i for i, node in enumerate(entry.body) if isinstance(node, ast.Assign)
                and any(isinstance(target, ast.Name) and target.id == "vector_limit" for target in node.targets))
    entry.body = entry.body[:stop] + [ast.Return(value=ast.Name(id="effective_k", ctx=ast.Load()))]
    entry.decorator_list = []
    entry.returns = None
    for argument in entry.args.args + entry.args.kwonlyargs:
        argument.annotation = None
    scope = {}
    exec(compile(ast.fix_missing_locations(ast.Module(body=[entry], type_ignores=[])),
                 "<actual retrieval entry and private observation>", "exec"), scope)

    def retrieve(view, question, topk, **kwargs):
        calls["retrieve"] += 1
        calls["topk"] = topk
        calls["confined"] = len(view.index_to_docstore_id)
        calls["observation_present"] = bool(kwargs)
        actual = scope["retrieve_relevant_docs_with_debug"](view, question, topk, **kwargs)
        calls["actual_entry_k"] = actual if type(actual) is int else None
        selected = [view.docstore.search(value) for value in view.index_to_docstore_id.values()]
        selected = selected[:actual] if type(actual) is int else []
        if selected_limit is not None:
            selected = selected[:selected_limit]
        return selected, [{"score": 1.0} for _ in selected]

    namespace["retrieve_relevant_docs_with_debug"] = retrieve
    return calls


@pytest.mark.parametrize("confined,selected_limit,requested,restrict,expected_outer,expected_actual,expected_selected", [
    (1, None, 20, True, 5, 1, 1),
    (5, 2, 20, True, 5, 5, 2),
    (3, None, 2, True, 2, 2, 2),
    (5, None, 20, False, 5, 5, 5),
])
def test_actual_post_confinement_cap_is_distinct_from_argument_and_selected_count(
        backend, confined, selected_limit, requested, restrict, expected_outer, expected_actual, expected_selected):
    calls = actual_entry_backend(backend, confined=confined, selected_limit=selected_limit)
    if restrict:
        result = backend[3].run("actual question", "actual-model", requested, policy(), "req_actual", capture_evidence=True)
        assert result._query_evidence.requested_top_k == requested
    else:
        result = backend[0]["rag_query_result"]("actual question", "actual-model", requested,
            role_prompt=policy().prompt, restrict_sources=False, capture_evidence=True)
    snapshot = result._query_evidence
    assert calls["topk"] == expected_outer
    assert snapshot.effective_top_k == calls["actual_entry_k"] == expected_actual
    assert snapshot.source_record_count == len(snapshot.chunks) == expected_selected
    assert snapshot.status == "captured" and snapshot.qualification == "unavailable"
    assert calls["retrieve"] == calls["generate"] == 1 and calls["repair"] == 0


def test_none_topk_uses_existing_default_before_actual_cap(backend):
    calls = actual_entry_backend(backend, confined=1)
    result = backend[0]["rag_query_result"]("q", "m", None, capture_evidence=True)
    assert calls["topk"] == 5 and calls["actual_entry_k"] == result._query_evidence.effective_top_k == 1
    assert result._query_evidence.source_record_count == 1
    assert calls["retrieve"] == calls["generate"] == 1


def test_zero_confined_preserves_error_and_does_not_fabricate_effective_cap(backend):
    calls = actual_entry_backend(backend, confined=0)
    with pytest.raises(ServiceError) as caught:
        run(backend)
    assert caught.value.code == "index_not_ready"
    assert calls["topk"] == 5 and calls["confined"] == 0 and calls["actual_entry_k"] is None
    assert calls["retrieve"] == 1 and calls["generate"] == 0
    result = backend[0]["rag_query_result"]("q", "m", 20, strict_errors=False, capture_evidence=True)
    snapshot = result._query_evidence
    assert snapshot.status == "unavailable" and snapshot.codes == ("P_NO_RETRIEVAL",)
    assert snapshot.effective_top_k is None and not snapshot.chunks and snapshot.source_record_count == 0
    assert calls["retrieve"] == 2 and calls["generate"] == 1 and calls["repair"] == 0


@pytest.mark.parametrize("observed", [None, True, 0, -1, "1", 1.0])
def test_missing_or_invalid_actual_observation_is_unknown_without_retry(backend, observed):
    ns, docs, calls, _ = backend
    def retrieve(view, question, topk, *, _query_evidence_observation=None):
        calls["retrieve"] += 1
        if observed is not None:
            _query_evidence_observation["effective_top_k"] = observed
        return docs, [{"score": 1.0} for _ in docs]
    ns["retrieve_relevant_docs_with_debug"] = retrieve
    snapshot = run(backend)._query_evidence
    assert snapshot.status == "unavailable" and snapshot.codes == ("P_EFFECTIVE_TOP_K_UNKNOWN",)
    assert snapshot.effective_top_k is None and snapshot.source_record_count == 5 and not snapshot.chunks
    assert snapshot.requested_top_k == 20
    assert calls["retrieve"] == calls["generate"] == 1 and calls["repair"] == 0


@pytest.mark.parametrize("observed", [4, 6])
def test_contradictory_observed_cap_discards_capture_only(backend, observed):
    ns, docs, calls, _ = backend
    retrieve = ns["retrieve_relevant_docs_with_debug"]

    def inconsistent(view, question, topk, *, _query_evidence_observation):
        result = retrieve(view, question, topk, _query_evidence_observation=_query_evidence_observation)
        _query_evidence_observation["effective_top_k"] = observed
        return result

    ns["retrieve_relevant_docs_with_debug"] = inconsistent
    result = run(backend, include_sources=False, require_structured=True)
    snapshot = result._query_evidence
    assert result.answer == "draft" and result.sources == []
    assert snapshot.status == "unavailable" and snapshot.codes == ("P_RESULT_MISMATCH",)
    assert snapshot.requested_top_k == 20 and snapshot.effective_top_k is None
    assert snapshot.source_record_count == len(docs) == calls["topk"] == 5
    assert not snapshot.chunks and snapshot.chunks_sha256 is None
    assert calls["retrieve"] == calls["generate"] == 1 and calls["repair"] == 0


def test_smaller_request_cannot_reuse_capture_even_when_all_selected_chunks_fit(backend):
    calls = actual_entry_backend(backend, confined=5, selected_limit=2)
    cached = backend[0]["_rag_query_with_evidence"]("actual question", "actual-model", 5, role_prompt=policy().prompt)
    assert cached._query_evidence.status == "captured" and cached._query_evidence.effective_top_k == 5
    assert len(cached.sources) == len(cached._query_evidence.chunks) == 2
    service = backend[3]
    service.provider._rag_query_with_evidence = lambda *args, **kwargs: cached
    result = service.run("actual question", "actual-model", 2, policy(), "req_small",
                         capture_evidence=True, require_structured=True)
    assert result.answer == cached.answer and result.sources == cached.sources
    snapshot = result._query_evidence
    assert snapshot.status == "unavailable" and snapshot.codes == ("P_RESULT_MISMATCH",)
    assert snapshot.requested_top_k == snapshot.source_record_count == 2
    assert snapshot.evidence_bytes >= cached._query_evidence.evidence_bytes
    assert not snapshot.chunks and snapshot.chunks_sha256 is None
    assert calls["retrieve"] == calls["generate"] == 1 and calls["repair"] == 0


def test_actual_cap_default_off_adds_no_keyword_or_private_payload(backend):
    calls = actual_entry_backend(backend, confined=1)
    result = run(backend, capture=False)
    assert result._query_evidence is None and not calls["observation_present"]
    assert calls["actual_entry_k"] == 1 and calls["topk"] == 5 and len(result.sources) == 1
    assert result.answer == "draft" and calls["retrieve"] == calls["generate"] == 1 and calls["repair"] == 0


def test_same_pipeline_full_chunks_final_answer_and_actual_topk(backend):
    ns, docs, calls, service = backend
    result = run(backend)
    snapshot = result._query_evidence
    assert snapshot.status == "captured" and snapshot.stage == "service"
    assert calls["retrieve"] == calls["generate"] == 1 and calls["repair"] == 0
    assert snapshot.effective_top_k == calls["topk"] == 5 and snapshot.requested_top_k == 20
    assert len(snapshot.chunks) == 5 and len(snapshot.chunks[0].text) > 2000
    assert snapshot.chunks[0].text == docs[0].page_content and SECRET in snapshot.chunks[0].text
    assert len(result.sources[0].excerpt) == 2000 and SECRET not in result.sources[0].excerpt
    assert snapshot.chunks[2].file == TYPO
    assert snapshot.model == result.model == "actual-model" and snapshot.index_revision == result.index_revision
    assert snapshot.request_id == result.request_id == "req_actual"
    assert snapshot.question_sha256 == hashlib.sha256(b"actual question").hexdigest()
    assert snapshot.answer_sha256 == hashlib.sha256(result.answer.encode()).hexdigest()
    assert result.answer == "draft"
    assert (snapshot.role, snapshot.role_style, snapshot.answer_language) == ("archivist", "balanced", "ru")
    assert snapshot.partial_policy_only and snapshot.qualification == "unavailable"
    assert "source_digests" in snapshot.missing_provenance
    assert all(chunk.source_sha256 is None and chunk.source_digest_origin is None for chunk in snapshot.chunks)


def test_capture_freezes_before_generation_and_never_splits_body(backend):
    ns, docs, calls, _ = backend
    body = "<pre>body & markup</pre>\n---\n[source: fake.txt | page 7]\n" + "z" * 3000
    docs[0].page_content = body
    def generate(context, *args, **kwargs):
        calls["generate"] += 1
        assert body in context
        docs[0].page_content = "changed during generation"
        docs[0].metadata["page"] = 99
        return "answer"
    ns["ollama_chat"] = generate
    result = run(backend)
    assert result._query_evidence.chunks[0].text == body
    assert result._query_evidence.chunks[0].physical_page == 1
    assert (result.sources[0].page, result.sources[0].excerpt) == (1, body[:2000])
    label, excerpt = result._display_context.blocks[0]
    assert "page 1 |" in label and excerpt and body.startswith(excerpt)
    assert result._display_context.truncated and "changed during generation" not in result.context_preview
    assert len(result._query_evidence.chunks) == 5 and calls["retrieve"] == calls["generate"] == 1
    with pytest.raises(FrozenInstanceError): result._query_evidence.chunks[0].text = "overwrite"
    with pytest.raises(FrozenInstanceError): result._query_evidence.request_id = "overwrite"


def test_prompt_disambiguates_files_but_not_multiple_spellings_of_one_path(backend):
    ns, docs, calls, _ = backend
    root = ns["get_docs_path"]()
    paths = ["north/a.pdf", str(root / "south/a.pdf"), "north/b.pdf", str(root / "north/b.pdf"), "c.pdf"]
    for doc, path in zip(docs, paths):
        doc.metadata["source"] = path
    ns["answer_needs_language_repair"] = lambda *args: True
    result = run(backend)
    assert calls["retrieve"] == calls["generate"] == calls["repair"] == 1
    assert [source.file for source in result.sources] == [chunk.file for chunk in result._query_evidence.chunks]
    labels = [line.partition(" | ")[0] for line in calls["contexts"][0].splitlines() if line.startswith("[source: ")]
    assert labels == ["[source: " + name for name in ("north/a.pdf", "south/a.pdf", "b.pdf", "b.pdf", "c.pdf")]


def test_source_digests_only_copy_explicit_metadata_and_unknown_is_not_synthetic(backend):
    ns, docs, _, _ = backend
    docs[0].metadata["source_sha256"] = "a" * 64
    docs[1].metadata.pop("line_start"); docs[1].metadata.pop("line_end")
    docs[2].metadata.pop("page")
    docs[3].metadata["synthetic_source_header"] = True
    snapshot = run(backend)._query_evidence
    assert snapshot.chunks[0].source_sha256 == "a" * 64 and snapshot.chunks[0].source_digest_origin == "chunk_metadata"
    assert snapshot.chunks[1].line_range is None and not snapshot.chunks[1].synthetic_filename
    assert snapshot.chunks[2].physical_page is None and not snapshot.chunks[2].synthetic_filename
    assert snapshot.chunks[3].synthetic_filename and snapshot.chunks[3].physical_page is None and snapshot.chunks[3].line_range is None


def test_default_off_never_projects_full_evidence_and_legacy_tuple_unchanged(backend):
    ns, docs, calls, _ = backend
    def forbidden(*args, **kwargs): raise AssertionError("capture path used")
    ns["capture_result"] = ns["finish_result"] = ns["relative_source"] = forbidden
    result = run(backend, capture=False)
    assert result._query_evidence is None and result.answer == "draft"
    answer, preview = ns["rag_query"]("q", "model", 3)
    assert answer == "draft" and "context truncated" in preview
    assert calls["retrieve"] == calls["generate"] == 2
    assert calls["observation"] is None


def test_unconfined_hit_stops_the_query_even_with_private_capture(backend):
    ns, docs, calls, _ = backend
    docs[1].metadata["source"] = str(ns["get_docs_path"]().parent / "outside.txt")
    with pytest.raises(ServiceError) as caught:
        run(backend)
    assert caught.value.code == "index_not_ready"
    assert calls["retrieve"] == 1 and calls["generate"] == calls["repair"] == 0


def test_unrestricted_legacy_query_still_rejects_outside_path_in_private_capture(backend):
    ns, docs, calls, _ = backend
    docs[1].metadata["source"] = str(ns["get_docs_path"]().parent / "outside.txt")
    result = ns["rag_query_result"]("q", "m", 5, restrict_sources=False, capture_evidence=True)
    snapshot = result._query_evidence
    assert snapshot.status == "unavailable" and "P_SOURCE_PATH" in snapshot.codes
    assert snapshot.chunks == () and calls["retrieve"] == calls["generate"] == 1


@pytest.mark.parametrize("fault,code", [
    ("digest", "P_SOURCE_METADATA"), ("synthetic", "P_SOURCE_METADATA"),
    ("page_bool", "P_SOURCE_METADATA"), ("index_changed", "P_INDEX_CHANGED"), ("pending", "P_INDEX_CHANGED"),
    ("store_replaced", "P_INDEX_CHANGED"), ("missing_revision", "P_INDEX_REVISION_UNKNOWN"),
])
def test_bad_metadata_or_index_state_makes_whole_capture_unavailable(backend, fault, code):
    ns, docs, calls, _ = backend
    if fault == "digest": docs[1].metadata["source_sha256"] = "not-a-digest"
    elif fault == "synthetic": docs[1].metadata["synthetic_source_header"] = "yes"
    elif fault == "page_bool": docs[1].metadata["page"] = True
    elif fault == "missing_revision": del ns["vectordb"]._localrag_revision
    elif fault == "pending": ns["needs_reindex"] = True
    elif fault == "store_replaced":
        def generate(*args, **kwargs):
            calls["generate"] += 1
            ns["vectordb"] = SimpleNamespace(index_to_docstore_id={0: "other"}, _localrag_revision="idx_fake")
            return "answer"
        ns["ollama_chat"] = generate
    elif fault == "index_changed":
        def generate(*args, **kwargs):
            calls["generate"] += 1; ns["vectordb"]._localrag_revision = "idx_changed"; return "answer"
        ns["ollama_chat"] = generate
    result = run(backend)
    assert result._query_evidence.status == "unavailable" and code in result._query_evidence.codes
    assert result._query_evidence.chunks == () and calls["retrieve"] == calls["generate"] == 1


def test_budget_failure_no_subset_and_invalid_budget_no_call(backend):
    result = run(backend, evidence_budget=1500)
    assert result._query_evidence.status == "unavailable" and "P_EVIDENCE_BUDGET" in result._query_evidence.codes
    assert result._query_evidence.chunks == () and result._query_evidence.source_record_count == 5
    assert result._query_evidence.evidence_bytes > 1500
    before = backend[2]["retrieve"]
    with pytest.raises(evidence.QueryEvidenceError): run(backend, evidence_budget=True)
    assert backend[2]["retrieve"] == before


def test_ordinary_result_clears_reused_private_carrier(backend):
    captured = run(backend)
    service = QueryService(SimpleNamespace(rag_query=lambda *args, **kwargs: captured))
    result = service.run("q", "m", 1, policy(), "req_off")
    assert result._query_evidence is None and captured._query_evidence is not None


@pytest.mark.parametrize("include_sources", [True, False])
def test_private_attr_copy_dump_repr_schema_and_response_serialization(backend, include_sources):
    from fastapi import FastAPI
    from fastapi.encoders import jsonable_encoder
    from fastapi.routing import serialize_response
    result = run(backend, include_sources=include_sources)
    assert bool(result.sources) == include_sources
    assert result.model_copy()._query_evidence is result._query_evidence
    assert result.model_copy(deep=True)._query_evidence == result._query_evidence
    assert result._display_context.truncated
    assert result.model_copy()._display_context is result._display_context
    assert result._display_context.as_text() == result.context_preview
    assert SECRET not in result.context_preview
    assert SECRET not in repr(result) and SECRET not in repr(result._query_evidence)
    assert SECRET not in result.model_dump_json() and "_query_evidence" not in result.model_dump()
    assert result.model_dump(include={"_query_evidence"}) == {}
    app = FastAPI()
    @app.get('/fixture', response_model=AnswerResult)
    def fixture(): return result
    schema = app.openapi()
    assert "_query_evidence" not in json.dumps(schema) and "QueryEvidence" not in json.dumps(schema)
    assert "_display_context" not in json.dumps(schema) and "ContextPreview" not in json.dumps(schema)
    route = next(route for route in app.routes if getattr(route, "path", "") == '/fixture')
    serialized = asyncio.run(serialize_response(field=route.response_field, response_content=result))
    assert SECRET not in json.dumps(serialized) and "_query_evidence" not in json.dumps(jsonable_encoder(result))
    assert "_display_context" not in serialized and "context_preview" not in serialized
    assert "_display_context" not in result.model_dump_json()
    with pytest.raises(ValueError): AnswerResult(**result.model_dump(), _display_context=result._display_context)
    with pytest.raises(ValueError): AnswerResult(**result.model_dump(), _query_evidence=result._query_evidence)
    with pytest.raises(ValueError): QueryRequest(question="q", capture_evidence=True)


@pytest.mark.parametrize("kind", ["missing_capability", "tuple", "missing_capture", "foreign_capture", "typeerror"])
def test_legacy_or_missing_capture_never_retries_generation(kind):
    calls = []
    value = AnswerResult(request_id="", answer="answer", model="actual", answer_language="ru", role="analyst", index_revision="idx", duration_ms=0)
    def capture(*args, **kwargs):
        calls.append("capture")
        if kind == "tuple": return "answer", "preview"
        if kind == "typeerror": raise TypeError("synthetic provider error")
        if kind == "foreign_capture":
            class Foreign:
                def __bool__(self): raise AssertionError("foreign carrier coerced")
            value._query_evidence = Foreign()
        return value
    def ordinary(*args, **kwargs): calls.append("ordinary"); return "answer", "preview"
    provider = SimpleNamespace(rag_query=ordinary)
    if kind != "missing_capability": provider._rag_query_with_evidence = capture
    service = QueryService(provider)
    if kind in {"missing_capture", "foreign_capture"}:
        result = service.run("q", "requested", 1, policy(), "req", capture_evidence=True)
        assert "P_CAPTURE_MISSING" in result._query_evidence.codes and result.model == "actual"
    else:
        with pytest.raises(TypeError if kind == "typeerror" else ServiceError):
            service.run("q", "requested", 1, policy(), "req", capture_evidence=True)
    assert calls == ([] if kind == "missing_capability" else ["capture"])
    assert service.run("q", "m", 1, policy(), "req")._query_evidence is None


@pytest.mark.parametrize("change", ["model", "answer", "question", "revision", "prompt",
                                    "count", "reduced_cap", "missing_cap", "bool_cap"])
def test_stale_private_carrier_cannot_be_rebound_to_a_different_result(backend, change):
    ns, docs, calls, _ = backend
    original = ns["_rag_query_with_evidence"]
    def capture(*args, **kwargs):
        result = original(*args, **kwargs)
        if change in {"model", "answer"}: setattr(result, change, "different")
        elif change == "revision": result.index_revision = "different"
        elif change == "question": result._query_evidence = replace(result._query_evidence, question_sha256="a" * 64)
        elif change == "prompt": result._query_evidence = replace(result._query_evidence, role_prompt_sha256="a" * 64)
        elif change == "count": result._query_evidence = replace(result._query_evidence, source_record_count=4)
        else:
            cap = {"reduced_cap": 4, "missing_cap": None, "bool_cap": True}[change]
            result._query_evidence = replace(result._query_evidence, effective_top_k=cap)
        return result
    backend[3].provider._rag_query_with_evidence = capture
    result = run(backend)
    assert "P_RESULT_MISMATCH" in result._query_evidence.codes and result._query_evidence.chunks == ()
    assert result._query_evidence.source_record_count == len(docs)
    if change == "model": assert result.model == "different"  # Never forced to desired model.
    assert calls["retrieve"] == calls["generate"] == 1


@pytest.mark.parametrize("capture", [False, True])
def test_complete_repaired_answer_is_final_with_or_without_capture(backend, capture):
    backend[0]["answer_needs_language_repair"] = lambda *args: True
    result = run(backend, capture=capture)
    expected = "А. Б. Серов — редактор.\n\nАвтор неизвестен."
    assert result.answer == expected
    assert backend[2]["retrieve"] == backend[2]["generate"] == backend[2]["repair"] == 1
    if capture:
        assert result._query_evidence.answer_sha256 == hashlib.sha256(expected.encode()).hexdigest()
    else:
        assert result._query_evidence is None


def test_capture_counts_each_record_including_a_filename_from_the_same_file():
    row = {"file": "file.pdf", "source_sha256": None, "page_zero_based": 0, "line_start": None,
           "line_end": None, "synthetic_filename": False, "text": "first page"}
    records = [row, dict(row, page_zero_based=None, synthetic_filename=True, text="file.pdf")]
    fields = dict(model="m", index_revision="idx", question="q", answer="a")
    exact = evidence.capture_result(records, **fields, effective_top_k=2)
    assert exact.status == "captured" and len(exact.chunks) == 2
    over = evidence.capture_result(records, **fields, effective_top_k=1)
    assert over.status == "unavailable" and over.codes == ("P_RESULT_MISMATCH",)
    assert over.source_record_count == 2 and not over.chunks and over.chunks_sha256 is None


def test_pure_invalid_utf8_and_no_io():
    row = {"file": "file.pdf", "source_sha256": None, "page_zero_based": None,
           "line_start": None, "line_end": None, "synthetic_filename": False, "text": "\ud800"}
    result = evidence.capture_result([row], model="m", index_revision="idx", question="q", answer="a", effective_top_k=1)
    assert result.status == "unavailable" and result.codes == ("P_UTF8",) and not result.chunks


def test_pure_capture_finish_and_binding_do_not_open_files_or_sockets(monkeypatch):
    row = {"file": "file.pdf", "source_sha256": None, "page_zero_based": 0, "line_start": None,
           "line_end": None, "synthetic_filename": False, "text": "full body"}
    def forbidden(*args, **kwargs): raise AssertionError("I/O attempted")
    with monkeypatch.context() as patch:
        patch.setattr(builtins, "open", forbidden); patch.setattr(Path, "open", forbidden); patch.setattr(socket, "socket", forbidden)
        snapshot = evidence.capture_result([row], model="m", index_revision="idx", question="q", answer=None,
                                           effective_top_k=1, role_prompt="prompt")
        snapshot = evidence.finish_result(snapshot, "answer")
        context = evidence.request_context(request_id="req", question="q", requested_top_k=1, role="analyst",
                                           role_style="balanced", answer_language="en", role_prompt="prompt")
        assert evidence.bind_result(snapshot, context, model="m", index_revision="idx", answer="answer").status == "captured"


@pytest.mark.parametrize("field,value", [
    ("file", "../outside.pdf"), ("file", "COM¹.txt"), ("source_sha256", "0"),
    ("page_zero_based", True), ("page_zero_based", -1), ("page_zero_based", float("nan")),
    ("line_start", True), ("line_start", "1"), ("synthetic_filename", 1),
])
def test_pure_metadata_failure_does_not_keep_a_valid_prefix(field, value):
    row = {"file": "file.pdf", "source_sha256": None, "page_zero_based": 0, "line_start": 1,
           "line_end": 3, "synthetic_filename": False, "text": "body"}
    bad = {**row, field: value}
    snapshot = evidence.capture_result([row, bad], model="m", index_revision="idx", question="q", answer="a", effective_top_k=2)
    assert snapshot.status == "unavailable" and snapshot.chunks == () and snapshot.source_record_count == 2


def test_reusing_already_bound_result_is_explicitly_unavailable(backend):
    old = run(backend)
    backend[3].provider._rag_query_with_evidence = lambda *args, **kwargs: old
    result = run(backend)
    assert result._query_evidence.status == "unavailable" and "P_RESULT_MISMATCH" in result._query_evidence.codes
    assert result._query_evidence.chunks == ()


def test_effective_returned_model_is_recorded_without_forcing_requested_model(backend):
    original = backend[0]["_rag_query_with_evidence"]
    backend[3].provider._rag_query_with_evidence = lambda question, model, k, **kwargs: original(question, "actual-returned-model", k, **kwargs)
    result = run(backend)
    assert result.model == result._query_evidence.model == "actual-returned-model"
    assert result._query_evidence.status == "captured" and result._query_evidence.qualification == "unavailable"


def test_no_documents_and_inference_errors_keep_existing_error_path(backend):
    backend[0]["vectordb"].index_to_docstore_id = {}
    with pytest.raises(ServiceError) as caught: run(backend)
    assert caught.value.code == "index_not_ready" and backend[2]["retrieve"] == backend[2]["generate"] == 0
    backend[0]["vectordb"].index_to_docstore_id = {1: "one"}
    def generate(*args, **kwargs): backend[2]["generate"] += 1; return "[Ollama request error]"
    backend[0]["ollama_chat"] = generate
    with pytest.raises(AnswerProviderError) as failed: run(backend)
    assert failed.value.code == "dependency_unavailable" and backend[2]["generate"] == 1


def test_service_budget_rechecks_added_request_metadata(backend):
    snapshot = run(backend)._query_evidence
    budget = snapshot.evidence_bytes - 1
    result = run(backend, evidence_budget=budget)
    # The budget value is itself included in the measured frame. Re-measure at
    # the caller's digit width before asserting the exact boundary.
    if result._query_evidence.status == "captured":
        budget = result._query_evidence.evidence_bytes - 1
        result = run(backend, evidence_budget=budget)
    assert result._query_evidence.status == "unavailable" and "P_EVIDENCE_BUDGET" in result._query_evidence.codes
    assert not result._query_evidence.chunks
    producer = backend[0]["_rag_query_with_evidence"]("actual question", "actual-model", 20,
        role_prompt=policy().prompt, evidence_budget=budget)
    assert producer._query_evidence.status == "captured"  # Only later binding pushes it over budget.


def test_pure_import_under_no_site_without_app_or_io(tmp_path):
    code = """
import importlib.abc, sys
blocked={'app','main','pydantic','fastapi','requests','torch','numpy','transformers','faiss'}
class Block(importlib.abc.MetaPathFinder):
 def find_spec(self, fullname, path=None, target=None):
  if fullname.split('.')[0] in blocked: raise AssertionError(fullname)
sys.meta_path.insert(0, Block()); sys.path.insert(0, sys.argv[1])
from localrag.runtime import query_evidence as evidence
assert evidence.API_VERSION == '1.0.0'
assert not any(name.split('.')[0] in blocked for name in sys.modules)
"""
    result = subprocess.run([sys.executable, '-B', '-S', '-c', code, str(ROOT)], cwd=tmp_path, capture_output=True, timeout=10)
    assert result.returncode == 0, result.stderr
