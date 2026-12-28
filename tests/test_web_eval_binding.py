"""Pure synthetic inputs, never source/model/runtime approval or measurement."""
import builtins
import copy
from html.parser import HTMLParser
from pathlib import Path
import socket
import subprocess
import sys

import pytest

from localrag.runtime import web_eval_binding as helper

ROOT = Path(__file__).resolve().parents[1]
TYPO = "История СССР. Часть 3. 10 класс. (А.М. Пенкратова. 1952 год).pdf"


@pytest.fixture
def supplied():
    inventory = [{"file": "paper.pdf", "sha256": "1" * 64},
                 {"file": "notes.txt", "sha256": "2" * 64},
                 {"file": TYPO, "sha256": "3" * 64},
                 {"file": "quote'&file.txt", "sha256": "4" * 64}]
    policy = {"schema_version": "localrag.web-effective-policy.v1", "top_k": 6, "role": "archivist",
        "role_style": "balanced", "answer_language": "ru", "prompt_sha256": "f" * 64,
        "generation_sha256": "d" * 64, "refinement_sha256": "e" * 64, "index_build_sha256": "c" * 64}
    provenance = {"candidate": "a" * 40, "build_sha256": "6" * 64, "model": "SYNTHETIC-model", "model_sha256": "b" * 64,
        "corpus_sha256": helper.canonical_sha256(sorted(inventory, key=lambda row: row["file"])),
        "index_revision": "SYNTHETIC-index", "index_artifact_sha256": "5" * 64, "index_build_sha256": "c" * 64}
    expected = {"schema_version": "localrag.web-eval-expectation.v1", "provenance": provenance,
        "policy": policy, "inventory": inventory}
    observed = copy.deepcopy(expected)
    observed.update(schema_version="localrag.web-eval-observation.v1", index_status="ready_loaded", needs_reindex=False,
        index_lineage={"schema_version": "localrag.web-index-provenance.v1",
            **{key: provenance[key] for key in ("index_revision", "corpus_sha256", "index_artifact_sha256", "index_build_sha256")}})
    records = []
    for index in range(5):
        source = inventory[index % len(inventory)]
        records.append({"file": source["file"], "source_sha256": source["sha256"],
            "physical_page": 2 if source["file"].endswith(".pdf") else None,
            "line_range": [1, 4] if source["file"].endswith(".txt") else None,
            "synthetic_filename": False, "text": "SYNTHETIC chunk " + str(index)})
    retrieval = {"schema_version": "localrag.web-retrieval-observation.v1", "request_id": "SYNTHETIC-request",
        "model": provenance["model"], "index_revision": provenance["index_revision"], "policy": copy.deepcopy(policy),
        "question": "SYNTHETIC question", "answer": "SYNTHETIC answer", "records": records}
    return expected, observed, retrieval


def assess(supplied, **kwargs):
    return helper.assess_binding(*supplied, **kwargs)


def error(code, callback):
    with pytest.raises(helper.WebEvalBindingError) as caught:
        callback()
    assert caught.value.code == code
    assert caught.value.message and code in str(caught.value)


def test_complete_supplied_consistency_is_not_verification_or_approval(supplied):
    original = copy.deepcopy(supplied)
    result = assess(supplied)
    assert result == assess(supplied)
    assert supplied == original
    assert result["status"] == "available" and result["codes"] == []
    assert result["trust"] == "supplied_declarations_and_observations_only"
    assert result["quality"] == "unknown" and result["resource_approval"] == "not_granted"
    assert "verified" not in result
    assert result["binding"]["schema_version"] == "localrag.web-runtime-binding.v1"
    assert set(result["binding"]) == {"schema_version", "candidate", "model", "model_sha256", "corpus_sha256", "index_revision", "index_policy_sha256"}
    for field in ("binding", "source_records", "envelope"):
        assert result[field + "_sha256"] == helper.canonical_sha256(result[field])


@pytest.mark.parametrize("location,field,code", [
    ("expected", "candidate", "P_BUILD"), ("observed", "candidate", "P_BUILD"),
    ("expected", "build_sha256", "P_BUILD"), ("observed", "build_sha256", "P_BUILD"),
    ("expected", "model_sha256", "P_MODEL"), ("observed", "model_sha256", "P_MODEL"),
    ("observed", "model", "P_MODEL"), ("observed", "corpus_sha256", "P_CORPUS"),
    ("observed", "index_revision", "P_REVISION"), ("observed", "index_build_sha256", "P_INDEX_PROVENANCE"),
    ("observed", "index_artifact_sha256", "P_INDEX_PROVENANCE"),
])
def test_missing_provenance_is_unavailable_not_filled(supplied, location, field, code):
    supplied[0 if location == "expected" else 1]["provenance"][field] = None
    result = assess(supplied)
    assert result["status"] == "unavailable" and code in result["codes"]
    for key in ("binding", "source_records", "envelope", "rendered_html"):
        assert result[key] is None


@pytest.mark.parametrize("mutation,code", [
    ("build", "P_BUILD"), ("build_artifact", "P_BUILD"), ("model", "P_MODEL"), ("corpus", "P_CORPUS"), ("lineage", "P_INDEX_PROVENANCE"),
    ("lineage_corpus", "P_INDEX_PROVENANCE"), ("lineage_revision", "P_INDEX_PROVENANCE"),
    ("needs_reindex", "P_INDEX_NOT_READY"), ("not_ready", "P_INDEX_NOT_READY"), ("revision", "P_REVISION"),
    ("resolved_model", "P_MODEL"), ("resolved_revision", "P_REVISION"), ("source_digest", "P_SOURCE_IDENTITY"),
    ("inventory_missing", "P_CORPUS"), ("policy_missing", "P_POLICY"), ("retrieval_policy_missing", "P_POLICY"),
])
def test_stale_or_mismatched_supplied_state_is_unavailable(supplied, mutation, code):
    expected, observed, retrieval = supplied
    if mutation == "build": observed["provenance"]["candidate"] = "e" * 40
    elif mutation == "build_artifact": observed["provenance"]["build_sha256"] = "e" * 64
    elif mutation == "model": observed["provenance"]["model_sha256"] = "e" * 64
    elif mutation == "corpus": observed["provenance"]["corpus_sha256"] = "e" * 64
    elif mutation == "lineage": observed["index_lineage"] = None
    elif mutation == "lineage_corpus": observed["index_lineage"]["corpus_sha256"] = "e" * 64
    elif mutation == "lineage_revision": observed["index_lineage"]["index_revision"] = "stale"
    elif mutation == "needs_reindex": observed["needs_reindex"] = True
    elif mutation == "not_ready": observed["index_status"] = "changes_detected"
    elif mutation == "revision": observed["provenance"]["index_revision"] = "stale"
    elif mutation == "resolved_model": retrieval["model"] = "fallback-model"
    elif mutation == "resolved_revision": retrieval["index_revision"] = "stale"
    elif mutation == "source_digest": retrieval["records"][0]["source_sha256"] = "e" * 64
    elif mutation == "inventory_missing": observed["inventory"] = None
    elif mutation == "policy_missing": observed["policy"] = None
    elif mutation == "retrieval_policy_missing": retrieval["policy"] = None
    result = assess(supplied)
    assert result["status"] == "unavailable" and code in result["codes"]


@pytest.mark.parametrize("field,value", [
    ("top_k", 7), ("role", "analyst"), ("role_style", "detailed"), ("answer_language", "en"),
    ("prompt_sha256", "1" * 64), ("generation_sha256", "1" * 64),
    ("refinement_sha256", "1" * 64), ("index_build_sha256", "1" * 64),
])
@pytest.mark.parametrize("target", [1, 2])
def test_every_actual_effective_policy_field_is_compared(supplied, field, value, target):
    supplied[target]["policy"][field] = value
    assert "P_POLICY" in assess(supplied)["codes"]


def test_retrieval_count_must_fit_the_effective_policy_even_when_all_policies_match(supplied):
    records = supplied[2]["records"]
    records.append(dict(records[0], physical_page=None, synthetic_filename=True, text="paper.pdf"))
    exact = assess(supplied)
    assert exact["status"] == "available" and exact["source_record_count"] == 6
    assert [row["text"] for row in exact["source_records"]] == [row["text"] for row in records]
    assert exact["source_records"][-1]["synthetic_filename"] is True
    records.append(dict(records[0], text="one more chunk"))
    over = assess(supplied)
    assert over["status"] == "unavailable" and over["codes"] == ["P_RETRIEVAL"]
    assert over["source_record_count"] == 7 and over["evidence_bytes"] > exact["evidence_bytes"]
    for field in ("binding", "binding_sha256", "source_records", "source_records_sha256",
                  "rendered_html", "envelope", "envelope_sha256"):
        assert over[field] is None
    assert assess(supplied, evidence_budget=1)["codes"] == ["P_RETRIEVAL", "P_EVIDENCE_BUDGET"]
    records[-1]["file"] = "unlisted.pdf"
    error("E_SOURCE", lambda: assess(supplied))


def test_retrieval_count_uses_its_own_policy_and_keeps_policy_disagreement(supplied):
    supplied[2]["policy"]["top_k"] = 4
    assert assess(supplied)["codes"] == ["P_POLICY", "P_RETRIEVAL"]


def test_no_observation_or_retrieval_never_creates_a_binding(supplied):
    expected, observed, _ = supplied
    result = helper.assess_binding(expected)
    assert result["codes"] == ["P_OBSERVATION", "P_RETRIEVAL"] and result["binding"] is None
    assert helper.assess_binding(expected, observed)["codes"] == ["P_RETRIEVAL"]
    supplied[2]["records"] = []
    assert "P_RETRIEVAL" in assess(supplied)["codes"]


@pytest.mark.parametrize("path", [
    (0, "schema_version"), (0, "policy", "schema_version"),
    (1, "schema_version"), (1, "policy", "schema_version"), (1, "index_lineage", "schema_version"),
    (2, "schema_version"), (2, "policy", "schema_version"),
])
def test_every_private_schema_is_versioned_and_strict(supplied, path):
    target = supplied[path[0]]
    for key in path[1:-1]: target = target[key]
    target[path[-1]] = "unknown-protocol"
    error("E_SCHEMA", lambda: assess(supplied))


def test_missing_observation_does_not_ignore_malformed_retrieval(supplied):
    supplied[2]["verified"] = True
    error("E_SCHEMA", lambda: helper.assess_binding(supplied[0], None, supplied[2]))


def test_source_order_is_bound_and_inventory_order_has_no_filename_aliases(supplied):
    first = assess(supplied)
    supplied[1]["inventory"].reverse()
    assert assess(supplied)["binding"] == first["binding"]
    supplied[2]["records"].reverse()
    changed = assess(supplied)
    assert changed["source_records_sha256"] != first["source_records_sha256"]
    assert [row["file"] for row in changed["source_records"]] == [row["file"] for row in supplied[2]["records"]]


@pytest.mark.parametrize("mutation,code", [
    ("unknown_schema", "E_SCHEMA"), ("unknown_field", "E_SCHEMA"), ("verified_flag", "E_SCHEMA"),
    ("topk_bool", "E_TYPE"), ("topk_string", "E_TYPE"), ("topk_nan", "E_TYPE"), ("topk_inf", "E_TYPE"), ("topk_huge", "E_TYPE"),
    ("page_bool", "E_TYPE"), ("page_huge", "E_TYPE"), ("line_bool", "E_TYPE"), ("line_reverse", "E_SOURCE"),
    ("synthetic_int", "E_TYPE"), ("synthetic_locator", "E_SOURCE"), ("pdf_lines", "E_SOURCE"), ("txt_page", "E_SOURCE"),
    ("outside_inventory", "E_SOURCE"), ("traversal", "E_SOURCE"), ("absolute", "E_SOURCE"), ("windows", "E_SOURCE"),
    ("ambiguous_basename", "E_SOURCE"), ("case_alias", "E_SOURCE"), ("portable_alias", "E_SOURCE"),
    ("source_unknown_field", "E_SCHEMA"), ("bad_digest", "E_TYPE"), ("unpaired_surrogate", "E_TYPE"),
])
def test_malformed_inputs_are_typed_failures(supplied, mutation, code):
    expected, observed, retrieval = supplied
    row = retrieval["records"][0]
    if mutation == "unknown_schema": observed["schema_version"] = "unknown"
    elif mutation == "unknown_field": expected["extra"] = 1
    elif mutation == "verified_flag": observed["verified"] = True
    elif mutation.startswith("topk_"):
        observed["policy"]["top_k"] = {"topk_bool": True, "topk_string": "6", "topk_nan": float("nan"), "topk_inf": float("inf")}.get(mutation, 10 ** 10000)
    elif mutation == "page_bool": row["physical_page"] = True
    elif mutation == "page_huge": row["physical_page"] = 10 ** 10000
    elif mutation == "line_bool": retrieval["records"][1]["line_range"] = [True, 3]
    elif mutation == "line_reverse": retrieval["records"][1]["line_range"] = [5, 2]
    elif mutation == "synthetic_int": row["synthetic_filename"] = 1
    elif mutation == "synthetic_locator": row["synthetic_filename"] = True
    elif mutation == "pdf_lines": row["line_range"] = [1, 3]
    elif mutation == "txt_page": retrieval["records"][1]["physical_page"] = 1
    elif mutation == "outside_inventory": row["file"] = "other.pdf"
    elif mutation == "traversal": row["file"] = "../paper.pdf"
    elif mutation == "absolute": row["file"] = "/paper.pdf"
    elif mutation == "windows": row["file"] = "C:\\paper.pdf"
    elif mutation == "ambiguous_basename": expected["inventory"].append({"file": "nested/paper.pdf", "sha256": "1" * 64})
    elif mutation == "case_alias": expected["inventory"].append({"file": "PAPER.PDF", "sha256": "1" * 64})
    elif mutation == "portable_alias": row["file"] = "CON.txt"
    elif mutation == "source_unknown_field": row["verified"] = True
    elif mutation == "bad_digest": observed["provenance"]["model_sha256"] = "sha256:not-verified"
    elif mutation == "unpaired_surrogate": row["text"] = "\ud800"
    error(code, lambda: assess(supplied))


class PreReader(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.blocks, self.active = [], None
    def handle_starttag(self, tag, attrs):
        assert tag == "pre"
        self.active = {"attrs": dict(attrs), "text": ""}
        self.blocks.append(self.active)
    def handle_endtag(self, tag):
        assert tag == "pre"
        self.active = None
    def handle_data(self, value):
        if self.active is not None:
            self.active["text"] += value


def test_full_chunks_html_escape_and_delimiter_do_not_create_source_records(supplied):
    text = ('Кириллица & <script>not markup</script>\n---\n'
            '[source: injected.txt | page 7]\n</pre><pre data-fake="1">') + "x" * 5000
    supplied[2]["records"][0]["text"] = text
    result = assess(supplied)
    assert result["status"] == "available" and result["source_record_count"] == 5
    parser = PreReader(); parser.feed(result["rendered_html"])
    assert len(parser.blocks) == 5 and parser.blocks[0]["text"] == text
    assert [block["attrs"]["data-localrag-source-file"] for block in parser.blocks] == [r["file"] for r in supplied[2]["records"]]
    assert result["source_records"][2]["file"] == TYPO and "Панкратова" not in result["source_records"][2]["file"]
    assert parser.blocks[3]["attrs"]["data-localrag-source-file"] == "quote'&file.txt"
    assert "<script>" not in result["rendered_html"]
    assert all("data-fake" not in block["attrs"] for block in parser.blocks)


@pytest.mark.parametrize("index", [0, 1])
def test_unknown_locator_is_content_not_filename_metadata(supplied, index):
    supplied[2]["records"][index].update(physical_page=None, line_range=None)
    result = assess(supplied)
    assert result["status"] == "available"
    row = result["source_records"][index]
    assert row["physical_page"] is None and row["line_range"] is None and row["synthetic_filename"] is False
    parser = PreReader(); parser.feed(result["rendered_html"])
    assert parser.blocks[index]["attrs"]["data-localrag-source-kind"] == "content"
    assert parser.blocks[index]["attrs"]["data-localrag-locator-kind"] == "unknown"


def test_synthetic_filename_is_explicit_and_cannot_invent_coordinates(supplied):
    supplied[2]["records"][0].update(synthetic_filename=True, physical_page=None, line_range=None)
    result = assess(supplied)
    assert result["status"] == "available"
    assert 'data-localrag-source-kind="filename_metadata"' in result["rendered_html"]
    supplied[2]["records"][0]["physical_page"] = 1
    error("E_SOURCE", lambda: assess(supplied))


def test_budget_is_utf8_full_serialization_and_never_returns_a_prefix(supplied):
    supplied[2]["records"][0]["text"] = "Я<&" * 1500
    complete = assess(supplied)
    size = len(helper.canonical_bytes(complete["source_records"])) + len(complete["rendered_html"].encode())
    assert complete["evidence_bytes"] == size
    assert assess(supplied, evidence_budget=size)["status"] == "available"
    overflow = assess(supplied, evidence_budget=size - 1)
    assert overflow["codes"] == ["P_EVIDENCE_BUDGET"] and overflow["evidence_bytes"] == size
    assert overflow["source_record_count"] == 5
    assert all(overflow[key] is None for key in ("source_records", "rendered_html", "binding", "envelope"))


def test_default_budget_rejects_large_complete_evidence_without_truncating(supplied):
    supplied[2]["records"][0]["text"] = "Я" * 200000
    result = assess(supplied)
    assert result["codes"] == ["P_EVIDENCE_BUDGET"]
    assert result["source_record_count"] == 5 and result["source_records"] is None
    complete = assess(supplied, evidence_budget=4194304)
    assert complete["status"] == "available" and len(complete["source_records"][0]["text"]) == 200000


@pytest.mark.parametrize("kind", ["bool", "string", "nan", "inf", "huge", "zero", "too_large"])
def test_invalid_budgets_fail_typed(supplied, kind):
    value = {"bool": True, "string": "100", "nan": float("nan"), "inf": float("inf"), "zero": 0, "too_large": 4194305}.get(kind, 10 ** 10000)
    error("E_TYPE", lambda: assess(supplied, evidence_budget=value))


@pytest.mark.parametrize("kind", ["nan", "inf", "huge", "tuple", "bytes", "bad_key"])
def test_canonical_values_fail_without_coercion_or_overflow(kind):
    value = {"nan": float("nan"), "inf": float("inf"), "tuple": (), "bytes": b'x', "bad_key": {1: "x"}}.get(kind, 10 ** 10000)
    error("E_TYPE", lambda: helper.canonical_bytes(value))


def test_canonical_nesting_bound_fails_typed():
    value = None
    for _ in range(66): value = [value]
    error("E_TYPE", lambda: helper.canonical_bytes(value))


def test_hashes_bind_request_answer_policy_revision_and_source_text(supplied):
    first = assess(supplied)
    for field in ("question", "answer", "request_id"):
        changed = copy.deepcopy(supplied)
        changed[2][field] += " changed"
        result = assess(changed)
        assert result["envelope_sha256"] != first["envelope_sha256"]
    supplied[2]["records"][0]["text"] += " changed"
    changed = assess(supplied)
    assert changed["source_records_sha256"] != first["source_records_sha256"]
    assert changed["envelope_sha256"] != first["envelope_sha256"]


def test_output_does_not_alias_mutable_input_or_revalidate_old_results(supplied):
    result = assess(supplied)
    supplied[2]["records"][1]["line_range"][0] = 2
    assert result["source_records"][1]["line_range"] == [1, 4]
    supplied[1]["policy"]["top_k"] = 7
    assert "P_POLICY" in assess(supplied)["codes"]


def test_assessment_uses_no_io_network_or_retrieval_callback(supplied, monkeypatch):
    def forbidden(*args, **kwargs):
        raise AssertionError("I/O or network attempted")
    with monkeypatch.context() as patch:
        patch.setattr(builtins, "open", forbidden)
        patch.setattr(Path, "open", forbidden)
        patch.setattr(socket, "socket", forbidden)
        assert assess(supplied)["status"] == "available"
    called = []
    def callback(): called.append(True)
    error("E_TYPE", lambda: helper.assess_binding(supplied[0], supplied[1], callback))
    assert called == []


def test_import_is_stdlib_only_under_no_site_with_blocked_runtime(tmp_path):
    code = """
import importlib.abc, sys
blocked={'requests','fastapi','starlette','pydantic','app','main','torch','numpy','transformers','sentence_transformers','faiss'}
class Block(importlib.abc.MetaPathFinder):
 def find_spec(self, fullname, path=None, target=None):
  if fullname.split('.')[0] in blocked: raise AssertionError(fullname)
sys.meta_path.insert(0, Block())
sys.path.insert(0, sys.argv[1])
from localrag.runtime import web_eval_binding as helper
assert helper.API_VERSION == '1.0.0'
assert not any(name.split('.')[0] in blocked for name in sys.modules)
"""
    result = subprocess.run([sys.executable, '-B', '-S', '-c', code, str(ROOT)], cwd=tmp_path, capture_output=True, timeout=10)
    assert result.returncode == 0, result.stderr


def renamed_source(supplied, name):
    """Reseal synthetic declarations only; never open the named device/file."""
    expected, observed, retrieval = supplied
    for context in (expected, observed):
        for row in context["inventory"]:
            if row["file"] == "paper.pdf": row["file"] = name
        context["provenance"]["corpus_sha256"] = helper.canonical_sha256(sorted(context["inventory"], key=lambda row: row["file"]))
    observed["index_lineage"]["corpus_sha256"] = observed["provenance"]["corpus_sha256"]
    for row in retrieval["records"]:
        if row["file"] == "paper.pdf":
            row.update(file=name, physical_page=2 if name.endswith(".pdf") else None,
                       line_range=[1, 1] if name.endswith(".txt") else None)
    return supplied


DEVICE_NAMES = tuple(prefix + digit + ".txt" for prefix in ("COM", "LPT") for digit in "123456789¹²³") + (
    "CON.txt", "PRN.pdf", "AUX.txt", "NUL.txt", "CONIN$.txt", "CONOUT$.pdf",
    "NUL .txt", "COM1 .pdf", "PRN .txt", "COM² .pdf", "CONOUT$ .txt", "com¹.txt",
)


@pytest.mark.parametrize("name", DEVICE_NAMES)
@pytest.mark.parametrize("parent_component", [False, True])
def test_device_aliases_are_rejected_in_files_and_parent_components(supplied, name, parent_component):
    identifier = "root/" + name + "/paper.pdf" if parent_component else name
    error("E_SOURCE", lambda: assess(renamed_source(supplied, identifier)))


@pytest.mark.parametrize("name", [
    "ordinary name.txt", "COM0.txt", "COM10.txt", "LPT0.txt", "LPT10.txt", "COM⁴.txt", "LPT⁴.txt",
    "COM１.txt", "COM 1.txt", "COM1 report.txt", "CONIN$x.txt", "CON OUT.txt", "NUL report.txt",
    "PRN x.txt", "История настоящая.pdf", "目录.txt", "model　name.txt",
    "bookshelf/COM1 report/paper.pdf", "bookshelf/目录/paper.pdf",
])
def test_ordinary_unicode_interior_spaces_and_near_misses_keep_literal_identity(supplied, name):
    result = assess(renamed_source(supplied, name))
    assert result["status"] == "available"
    assert result["source_records"][0]["file"] == name


def callback_key(original, calls, string_subclass=False):
    class BadKey:
        def __hash__(self):
            calls.append("hash")
            return hash(original)
        def __eq__(self, other):
            calls.append("equality")
            raise RuntimeError("SYNTHETIC_PRIVATE_MARKER")
        def __str__(self):
            calls.append("coercion")
            raise RuntimeError("SYNTHETIC_PRIVATE_MARKER")
        def __repr__(self):
            calls.append("representation")
            raise RuntimeError("SYNTHETIC_PRIVATE_MARKER")
    if string_subclass:
        class BadString(str):
            __hash__ = BadKey.__hash__
            __eq__ = BadKey.__eq__
            __str__ = BadKey.__str__
            __repr__ = BadKey.__repr__
        return BadString(original)
    return BadKey()


@pytest.mark.parametrize("path", [
    (0,), (0, "provenance"), (0, "policy"), (0, "inventory", 0),
    (1,), (1, "provenance"), (1, "policy"), (1, "inventory", 0), (1, "index_lineage"),
    (2,), (2, "policy"), (2, "records", 0),
])
@pytest.mark.parametrize("string_subclass", [False, True])
def test_nonplain_keys_fail_before_hash_equality_or_coercion_callbacks(supplied, path, string_subclass):
    target = supplied[path[0]]
    for key in path[1:]: target = target[key]
    original = next(iter(target))
    value = target.pop(original)
    calls = []
    target[callback_key(original, calls, string_subclass)] = value
    # Dict construction itself necessarily hashes the caller's object; only
    # operations performed by the helper are covered by this boundary promise.
    calls.clear()
    with pytest.raises(helper.WebEvalBindingError) as caught:
        assess(supplied)
    assert caught.value.code == "E_TYPE" and calls == []
    assert "SYNTHETIC_PRIVATE_MARKER" not in str(caught.value)
    # Preserve the already-correct canonical API's key validation order too.
    with pytest.raises(helper.WebEvalBindingError) as canonical_error:
        helper.canonical_bytes(target)
    assert canonical_error.value.code == "E_TYPE" and calls == []
