"""Pure supplied-input consistency checks; no I/O or runtime measurement.

Availability is NOT source/model truth, live verification, quality or permission.
The private envelope/HTML are not accepted by the existing Web-v2 checker.
"""
import hashlib
import html
import json
import math
import re
import unicodedata

__all__ = ["WebEvalBindingError", "canonical_bytes", "canonical_sha256", "assess_binding", "DEFAULT_EVIDENCE_BUDGET"]
API_VERSION = "1.0.0"
DEFAULT_EVIDENCE_BUDGET = 262144
MAX_EVIDENCE_BUDGET = 4194304
MAX_INTEGER = 9007199254740991
_PROVENANCE = {"candidate", "build_sha256", "model", "model_sha256", "corpus_sha256", "index_revision", "index_artifact_sha256", "index_build_sha256"}
_POLICY = {"schema_version", "top_k", "role", "role_style", "answer_language", "prompt_sha256", "generation_sha256", "refinement_sha256", "index_build_sha256"}
_SOURCE = {"file", "source_sha256", "physical_page", "line_range", "synthetic_filename", "text"}
_CODES = ("P_OBSERVATION", "P_BUILD", "P_MODEL", "P_CORPUS", "P_INDEX_PROVENANCE", "P_INDEX_NOT_READY", "P_REVISION", "P_POLICY", "P_RETRIEVAL", "P_SOURCE_IDENTITY", "P_EVIDENCE_BUDGET")


class WebEvalBindingError(ValueError):
    def __init__(self, code, message):
        self.code, self.message = code, message
        super().__init__(code + ": " + message)


def _require(condition, code, message):
    if not condition:
        raise WebEvalBindingError(code, message)


def _text(value, *, nonempty=True, maximum=None):
    _require(type(value) is str and (not nonempty or bool(value.strip())), "E_TYPE", "text required")
    _require(maximum is None or len(value) <= maximum, "E_TYPE", "text exceeds declared bound")
    try:
        return value.encode("utf-8")
    except UnicodeError as exc:
        raise WebEvalBindingError("E_TYPE", "text must be valid UTF-8") from exc


def _integer(value, low, high):
    # Check magnitude before serialization/float conversion, including huge ints.
    _require(type(value) is int and low <= value <= high, "E_TYPE", "bounded integer required")


def _keys(value, keys):
    _require(type(value) is dict, "E_TYPE", "object required")
    _require(all(type(key) is str for key in value), "E_TYPE", "object keys must be plain strings")
    _require(set(value) == keys, "E_SCHEMA", "missing or unknown object fields")


def _schema(value, expected):
    _require(type(value) is str and value == expected, "E_SCHEMA", "unsupported schema")


def _hash(value, size=64):
    _require(type(value) is str and re.fullmatch(r"[0-9a-f]{" + str(size) + "}", value) is not None,
             "E_TYPE", "lowercase hexadecimal identity required")


def canonical_bytes(value):
    """Finite canonical JSON of plain values; no coercion or input mutation."""
    def validate(item, depth=0):
        _require(depth <= 64, "E_TYPE", "JSON nesting exceeds bound")
        if item is None or type(item) is bool:
            return
        if type(item) is str:
            _text(item, nonempty=False)
        elif type(item) is int:
            _integer(item, -MAX_INTEGER, MAX_INTEGER)
        elif type(item) is float:
            _require(math.isfinite(item), "E_TYPE", "finite number required")
        elif type(item) is list:
            for child in item:
                validate(child, depth + 1)
        elif type(item) is dict:
            for key, child in item.items():
                _text(key, nonempty=False)
                validate(child, depth + 1)
        else:
            raise WebEvalBindingError("E_TYPE", "plain JSON value required")
    validate(value)
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")


def canonical_sha256(value):
    return hashlib.sha256(canonical_bytes(value)).hexdigest()


def _file(value):
    _text(value, maximum=1024)
    parts = value.split("/")
    _require(not any(char in value for char in '\\:<>|?*"')
             and all(ord(char) >= 32 and ord(char) != 127 for char in value)
             and all(part not in {"", ".", ".."} and not part.endswith((" ", ".")) for part in parts),
             "E_SOURCE", "unsafe relative source identifier")
    reserved = {"CON", "PRN", "AUX", "NUL", "CONIN$", "CONOUT$"} | {
        prefix + digit for prefix in ("COM", "LPT") for digit in "123456789¹²³"}
    # Compare device stems lexically on every component, without rewriting IDs.
    _require(all(part.split(".")[0].rstrip(" ").upper() not in reserved for part in parts),
             "E_SOURCE", "portable source alias rejected")
    _require(parts[-1].lower().endswith((".pdf", ".txt")), "E_SOURCE", "this contract supports PDF/TXT sources only")


def _inventory(value):
    if value is None:
        return None
    _require(type(value) is list and 0 < len(value) <= 10000, "E_TYPE", "bounded nonempty inventory required")
    files, names, rows = set(), set(), []
    for row in value:
        _keys(row, {"file", "sha256"})
        _file(row["file"])
        _hash(row["sha256"])
        name = unicodedata.normalize("NFKC", row["file"].rsplit("/", 1)[-1]).casefold()
        _require(row["file"] not in files and name not in names, "E_SOURCE", "duplicate/ambiguous source basename")
        files.add(row["file"])
        names.add(name)
        rows.append(dict(row))
    return sorted(rows, key=lambda row: row["file"])


def _provenance(value):
    _keys(value, _PROVENANCE)
    for key, item in value.items():
        if item is None:
            continue
        if key == "candidate":
            _hash(item, 40)
        elif key in {"model", "index_revision"}:
            _text(item, maximum=256)
        else:
            _hash(item)


def _policy(value):
    if value is None:
        return
    _keys(value, _POLICY)
    _schema(value["schema_version"], "localrag.web-effective-policy.v1")
    _integer(value["top_k"], 1, 50)
    _require(type(value["role"]) is str and re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,63}", value["role"]) is not None,
             "E_TYPE", "resolved role identifier required")
    _require(type(value["role_style"]) is str and value["role_style"] in {"concise", "balanced", "detailed"}, "E_TYPE", "resolved style required")
    _require(type(value["answer_language"]) is str and value["answer_language"] in {"en", "ru", "nl", "zh", "he"}, "E_TYPE", "resolved language required")
    for key in ("prompt_sha256", "generation_sha256", "refinement_sha256", "index_build_sha256"):
        _hash(value[key])


def _context(value, observed=False):
    keys = {"schema_version", "provenance", "policy", "inventory"}
    if observed:
        keys |= {"index_status", "needs_reindex", "index_lineage"}
    _keys(value, keys)
    _schema(value["schema_version"], "localrag.web-eval-observation.v1" if observed else "localrag.web-eval-expectation.v1")
    _provenance(value["provenance"])
    _policy(value["policy"])
    inventory = _inventory(value["inventory"])
    if observed:
        _text(value["index_status"], maximum=64)
        _require(type(value["needs_reindex"]) is bool, "E_TYPE", "explicit needs_reindex boolean required")
        lineage = value["index_lineage"]
        if lineage is not None:
            _keys(lineage, {"schema_version", "index_revision", "corpus_sha256", "index_build_sha256", "index_artifact_sha256"})
            _schema(lineage["schema_version"], "localrag.web-index-provenance.v1")
            for key, item in lineage.items():
                if item is not None and key != "schema_version":
                    _text(item, maximum=256) if key == "index_revision" else _hash(item)
    return inventory


def _records(value):
    _require(type(value) is list and len(value) <= 256, "E_TYPE", "bounded source-record array required")
    records = []
    for row in value:
        _keys(row, _SOURCE)
        _file(row["file"])
        _hash(row["source_sha256"])
        _require(type(row["synthetic_filename"]) is bool, "E_TYPE", "explicit synthetic flag required")
        page, lines = row["physical_page"], row["line_range"]
        if page is not None:
            _integer(page, 1, 2147483647)
        if lines is not None:
            _require(type(lines) is list and len(lines) == 2, "E_TYPE", "ordered line pair required")
            for number in lines:
                _integer(number, 1, 2147483647)
            _require(lines[0] <= lines[1], "E_SOURCE", "source lines reversed")
        if row["synthetic_filename"]:
            _require(page is None and lines is None, "E_SOURCE", "filename metadata has no physical locator")
        elif row["file"].lower().endswith(".pdf"):
            _require(lines is None, "E_SOURCE", "PDF uses physical page or unknown, not TXT lines")
        else:
            _require(page is None, "E_SOURCE", "TXT uses lines or unknown, not PDF page")
        raw = _text(row["text"], nonempty=False)
        records.append({**row, "line_range": list(lines) if lines is not None else None,
                        "text_sha256": hashlib.sha256(raw).hexdigest()})
    return records


def _retrieval(value):
    _keys(value, {"schema_version", "request_id", "model", "index_revision", "policy", "question", "answer", "records"})
    _schema(value["schema_version"], "localrag.web-retrieval-observation.v1")
    _text(value["request_id"], maximum=200)
    _text(value["model"], maximum=256)
    if value["index_revision"] is not None:
        _text(value["index_revision"], maximum=256)
    _policy(value["policy"])
    _text(value["question"], maximum=8000)
    _text(value["answer"], nonempty=False)
    return _records(value["records"])


def _render(records):
    blocks = []
    for index, row in enumerate(records):
        kind = "filename_metadata" if row["synthetic_filename"] else "content"
        locator = "physical_page" if row["physical_page"] is not None else "line_range" if row["line_range"] is not None else "unknown"
        attributes = {"data-localrag-source-index": str(index), "data-localrag-source-file": row["file"],
            "data-localrag-source-sha256": row["source_sha256"], "data-localrag-text-sha256": row["text_sha256"],
            "data-localrag-source-kind": kind, "data-localrag-locator-kind": locator}
        if row["physical_page"] is not None:
            attributes["data-localrag-physical-page"] = str(row["physical_page"])
        if row["line_range"] is not None:
            attributes["data-localrag-line-start"], attributes["data-localrag-line-end"] = map(str, row["line_range"])
        attrs = " ".join(key + '="' + html.escape(value, quote=True) + '"' for key, value in attributes.items())
        blocks.append("<pre " + attrs + ">" + html.escape(row["text"], quote=False) + "</pre>")
    return "".join(blocks)


def assess_binding(expected, observation=None, retrieval=None, *, evidence_budget=DEFAULT_EVIDENCE_BUDGET):
    """Compare supplied declarations/observations; never measure or authorize."""
    _integer(evidence_budget, 1, MAX_EVIDENCE_BUDGET)
    expected_inventory = _context(expected)
    actual_inventory = _context(observation, observed=True) if observation is not None else None
    records = _retrieval(retrieval) if retrieval is not None else []
    rendered = _render(records)
    evidence_bytes = len(canonical_bytes(records)) + len(rendered.encode("utf-8"))
    codes = set()
    e = expected["provenance"]
    if observation is None:
        codes.add("P_OBSERVATION")
    else:
        o = observation["provenance"]
        for keys, code in ((["candidate", "build_sha256"], "P_BUILD"), (["model", "model_sha256"], "P_MODEL"),
                           (["index_revision"], "P_REVISION")):
            if any(e[key] is None or o[key] is None or e[key] != o[key] for key in keys):
                codes.add(code)
        if any(inventory is None or provenance["corpus_sha256"] != canonical_sha256(inventory)
               for inventory, provenance in ((expected_inventory, e), (actual_inventory, o))) or expected_inventory != actual_inventory:
            codes.add("P_CORPUS")
        lineage = observation["index_lineage"]
        if (lineage is None or any(e[key] is None or o[key] is None or e[key] != o[key]
                                  for key in ("index_artifact_sha256", "index_build_sha256"))
                or any(lineage[key] is None or lineage[key] != o[key]
                       for key in ("index_revision", "corpus_sha256", "index_build_sha256", "index_artifact_sha256"))):
            codes.add("P_INDEX_PROVENANCE")
        if observation["needs_reindex"] or observation["index_status"] not in {"ready_loaded", "ready_ask"}:
            codes.add("P_INDEX_NOT_READY")
        if expected["policy"] is None or observation["policy"] is None or expected["policy"] != observation["policy"]:
            codes.add("P_POLICY")
        for context in (expected, observation):
            if context["policy"] is None or context["policy"]["index_build_sha256"] != context["provenance"]["index_build_sha256"]:
                codes.add("P_INDEX_PROVENANCE")
        if retrieval is not None:
            if retrieval["model"] != o["model"]:
                codes.add("P_MODEL")
            if retrieval["index_revision"] is None or retrieval["index_revision"] != o["index_revision"]:
                codes.add("P_REVISION")
            if retrieval["policy"] is None or retrieval["policy"] != observation["policy"]:
                codes.add("P_POLICY")
    retrieval_policy = retrieval["policy"] if retrieval is not None else None
    if not records or (retrieval_policy is not None and len(records) > retrieval_policy["top_k"]):
        codes.add("P_RETRIEVAL")
    for inventory in (expected_inventory, actual_inventory):
        if inventory is None:
            continue
        source_map = {row["file"]: row["sha256"] for row in inventory}
        for row in records:
            _require(row["file"] in source_map, "E_SOURCE", "source record outside supplied inventory")
            if row["source_sha256"] != source_map[row["file"]]:
                codes.add("P_SOURCE_IDENTITY")
    if evidence_bytes > evidence_budget:
        codes.add("P_EVIDENCE_BUDGET")
    result = {"schema_version": "localrag.web-eval-availability.v1", "status": "unavailable" if codes else "available",
        "codes": [code for code in _CODES if code in codes], "binding": None, "binding_sha256": None,
        "source_records": None, "source_records_sha256": None, "rendered_html": None, "envelope": None, "envelope_sha256": None,
        "source_record_count": len(records), "evidence_bytes": evidence_bytes,
        "trust": "supplied_declarations_and_observations_only", "quality": "unknown", "resource_approval": "not_granted"}
    if codes:
        return result
    o = observation["provenance"]
    binding = {"schema_version": "localrag.web-runtime-binding.v1", "candidate": o["candidate"], "model": o["model"],
        "model_sha256": o["model_sha256"], "corpus_sha256": o["corpus_sha256"], "index_revision": o["index_revision"],
        "index_policy_sha256": canonical_sha256(observation["policy"])}
    binding_hash, records_hash = canonical_sha256(binding), canonical_sha256(records)
    envelope = {"schema_version": "localrag.web-eval-envelope.v1", "request_id": retrieval["request_id"],
        "question_sha256": hashlib.sha256(retrieval["question"].encode("utf-8")).hexdigest(),
        "answer_sha256": hashlib.sha256(retrieval["answer"].encode("utf-8")).hexdigest(),
        "policy_sha256": canonical_sha256(retrieval["policy"]), "index_revision": retrieval["index_revision"],
        "binding_sha256": binding_hash, "source_records_sha256": records_hash,
        "expectation_sha256": canonical_sha256(expected), "observation_sha256": canonical_sha256(observation),
        "retrieval_sha256": canonical_sha256(retrieval)}
    result.update(binding=binding, binding_sha256=binding_hash, source_records=records,
        source_records_sha256=records_hash, rendered_html=rendered, envelope=envelope, envelope_sha256=canonical_sha256(envelope))
    return result
