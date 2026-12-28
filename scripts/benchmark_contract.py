"""Versioned source-reference contract; stdlib only, no runtime/model imports.

Bounded token matching is deliberately not whole-answer factual verification.
All review/approval fields are operator declarations, not source-truth proofs.
"""
from __future__ import annotations

import argparse
from dataclasses import dataclass
import hashlib
import json
import math
from pathlib import Path
import re
from typing import Any
import unicodedata


CONTRACT_VERSION = "1.0.0"
BENCHMARK_SCHEMA = "localrag.benchmark.v2"
MANIFEST_SCHEMA = "localrag.benchmark-manifest.v1"
MATCHER_VERSION = "localrag.facts.v1"
PARENT_COMMIT = "0d4b470019d17d908bf06acff17a2f2abad2b265"
PARENT_PATH = "eval/rag_eval_extended.json"
PARENT_LF_SHA256 = "4a7e8ac7eae49d559fe55f9e8360ea09373c5d5d1d35cda7b22911510e67b98c"
PARENT_CRLF_SHA256 = "f9ea4aad326c285b3f6951e506e4eb59f4ae57ad878e734cb376e4ab9f35a1ed"
ROOT = Path(__file__).resolve().parents[1]
_PACKET_FILES = {"cases.json", "reviewed-sources.json", "source-grounding-prep-20261015.md", "verification.json"}


# The dataset version selects a fixed parent and matcher. Never use an input
# manifest to choose a file path or a trusted parent digest.
_V2_PATH = "eval/benchmarks/rag_eval_extended.v2.json"
_V2_SHA256 = "ea9884322cb5c4d96ebb4127f463b64fe62ac2a87bb3b463a0a1602418555513"
_PARENTS = {
    "2.0.0": {"git_commit": PARENT_COMMIT, "path": PARENT_PATH,
              "git_lf_sha256": PARENT_LF_SHA256, "historical_raw_sha256": [PARENT_LF_SHA256, PARENT_CRLF_SHA256]},
    "3.0.0": {"git_commit": "330bdca541e0dd8608f2158598e76676c279fa02", "path": _V2_PATH,
              "git_lf_sha256": _V2_SHA256, "historical_raw_sha256": [_V2_SHA256]},
}
_V3_MATCHER = "localrag.facts.v2"


class BenchmarkContractError(ValueError):
    def __init__(self, code: str, message: str):
        self.code = code
        self.message = message
        super().__init__(f"{code}: {message}")


@dataclass(frozen=True)
class BenchmarkBundle:
    seed: dict | list
    manifest: dict | None
    seed_sha256: str
    manifest_sha256: str | None
    source_packet_sha256: str | None
    case_ids: tuple[str, ...]
    historical: bool
    source_packet_verified: bool

    def __post_init__(self) -> None:
        # Detect accidental nested mutation without changing the public constructor.
        object.__setattr__(self, "_seed_fingerprint", _sha(_canonical(self.seed)))
        object.__setattr__(self, "_manifest_fingerprint", _sha(_canonical(self.manifest)))


def _require(condition: bool, code: str, message: str) -> None:
    if not condition:
        raise BenchmarkContractError(code, message)


def _obj(value: Any, keys: set[str], label: str) -> None:
    _require(type(value) is dict, "E_TYPE", f"{label} must be an object")
    _require(set(value) == keys, "E_SCHEMA", f"{label} has missing or unknown fields")


def _text(value: Any, label: str) -> None:
    _require(type(value) is str and bool(value.strip()), "E_TYPE", f"{label} must be nonempty text")


def _list(value: Any, label: str, *, nonempty: bool = True) -> None:
    _require(type(value) is list, "E_TYPE", f"{label} must be an array")
    _require(not nonempty or bool(value), "E_SCHEMA", f"{label} cannot be empty")


def _strings(value: Any, label: str, *, nonempty: bool = True) -> None:
    _list(value, label, nonempty=nonempty)
    for item in value:
        _text(item, label)
    _require(len(value) == len(set(value)), "E_SCHEMA", f"{label} contains duplicates")


def _hash(value: Any, label: str) -> None:
    _require(type(value) is str and re.fullmatch(r"[0-9a-f]{64}", value) is not None,
             "E_TYPE", f"{label} must be lowercase SHA256")


def _relative(value: Any, label: str, *, filename: bool = False) -> None:
    _text(value, label)
    _require(not any(c in value for c in ("\\", ":", "\0")) and not value.startswith("/")
             and all(part not in {"", ".", ".."} for part in value.split("/"))
             and (not filename or "/" not in value), "E_SCHEMA", f"{label} must be a relative identifier")


def _sha(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def _canonical(value: Any) -> bytes:
    try:
        return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")
    except (TypeError, ValueError) as exc:
        raise BenchmarkContractError("E_TYPE", "value cannot form finite canonical JSON") from exc


def _pairs(pairs: list) -> dict:
    result = {}
    for key, value in pairs:
        _require(key not in result, "E_JSON", "duplicate JSON key")
        result[key] = value
    return result


def _finite(value: Any) -> None:
    if type(value) is float:
        _require(math.isfinite(value), "E_JSON", "non-finite JSON number")
    elif type(value) is dict:
        for item in value.values():
            _finite(item)
    elif type(value) is list:
        for item in value:
            _finite(item)


def _decode(raw: bytes) -> Any:
    try:
        value = json.loads(raw.decode("utf-8"), object_pairs_hook=_pairs,
                           parse_constant=lambda value: (_ for _ in ()).throw(
                               BenchmarkContractError("E_JSON", "non-finite JSON constant")))
    except (UnicodeError, json.JSONDecodeError) as exc:
        raise BenchmarkContractError("E_JSON", "invalid UTF-8 JSON") from exc
    _finite(value)
    return value


def _read(path: str | Path) -> bytes:
    try:
        return Path(path).read_bytes()
    except (OSError, ValueError, TypeError) as exc:
        raise BenchmarkContractError("E_IO", "cannot read contract input") from exc


def _dataset_version(seed: Any) -> str:
    version = seed.get("version") if type(seed) is dict else None
    _require(type(version) is str and version in _PARENTS, "E_SCHEMA", "unsupported benchmark version")
    return version


def packet_files(seed: dict) -> frozenset[str]:
    """Fixed names for the size check and the file contract, never manifest paths."""
    names = frozenset(_PACKET_FILES)
    if _dataset_version(seed) == "3.0.0":
        names |= {"source-amendments-v3.json", "S05-p005.png"}
    return names


def _parent(path: str | Path | None = None, version: str = "2.0.0") -> list:
    lineage = _PARENTS[version]
    raw = _read(path if path is not None else ROOT / lineage["path"])
    _require(_sha(raw) in lineage["historical_raw_sha256"]
             and _sha(raw.replace(b"\r\n", b"\n")) == lineage["git_lf_sha256"],
             "E_LINEAGE", "parent bytes do not match the immutable parent identities")
    parent = _decode(raw)
    if version == "3.0.0":
        parent = parent["cases"]
    _require(type(parent) is list and len(parent) == 30, "E_COVERAGE", "parent must have thirty cases")
    return parent


def _tokens(value: str) -> tuple[str, ...]:
    return tuple(re.findall(r"[^\W_]+", unicodedata.normalize("NFKC", value).casefold()))


def _case(case: Any, *, allow_whole_answer: bool = False) -> None:
    _obj(case, {"id", "question", "expected_source", "expected_sources", "facts", "grounding_status",
                "unresolved_legacy_predicates", "notes"}, "case")
    for key in ("id", "question", "notes"):
        _text(case[key], f"case.{key}")
    _relative(case["expected_source"], "expected_source", filename=True)
    _strings(case["expected_sources"], "expected_sources")
    for source in case["expected_sources"]:
        _relative(source, "expected_sources", filename=True)
    _require(case["expected_source"] in case["expected_sources"], "E_SCHEMA", "primary source missing")
    _require(case["grounding_status"] in ("supported", "unknown"), "E_SCHEMA", "invalid grounding status")
    _strings(case["unresolved_legacy_predicates"], "unresolved predicates", nonempty=False)
    if case["grounding_status"] == "unknown":
        _require(case["facts"] is None and bool(case["unresolved_legacy_predicates"]),
                 "E_SCHEMA", "unknown facts must remain unresolved, never empty passing facts")
        return
    _require(not case["unresolved_legacy_predicates"], "E_SCHEMA", "supported case has unresolved predicates")
    _obj(case["facts"], {"all_of"}, "facts")
    _list(case["facts"]["all_of"], "all_of")
    ids = []
    for group in case["facts"]["all_of"]:
        fields = {"id", "any_of", "equivalence_rationale"}
        if allow_whole_answer and type(group) is dict and "whole_answer" in group:
            fields.add("whole_answer")
        _obj(group, fields, "fact group")
        if "whole_answer" in group:
            _strings(group["whole_answer"], "whole answer alternatives")
            _require(all(_tokens(v) for v in group["whole_answer"]), "E_SCHEMA", "empty whole answer")
        _text(group["id"], "fact id")
        _text(group["equivalence_rationale"], "equivalence rationale")
        _strings(group["any_of"], "fact any_of")
        _require(all(_tokens(v) for v in group["any_of"]), "E_SCHEMA", "variant has no word tokens")
        ids.append(group["id"])
    _require(len(ids) == len(set(ids)), "E_SCHEMA", "duplicate fact group id")


def _predicate(case: dict, *, old: bool = False) -> dict:
    return {"facts": case["expected_contains"] if old else case["facts"],
            "expected_source": case["expected_source"],
            "expected_sources": case.get("expected_sources", [case["expected_source"]])}


def _validate(seed: Any, manifest: Any, seed_hash: str, parent: list) -> tuple[str, ...]:
    _obj(seed, {"schema_version", "benchmark_id", "version", "matcher_version", "cases"}, "seed")
    _obj(manifest, {"schema_version", "contract_version", "benchmark_id", "version", "matcher_version",
          "seed_sha256", "parent", "source_packet", "sources", "cases", "ordered_case_ids",
          "status", "approval", "thresholds", "review_artifacts"}, "manifest")
    _require(seed["schema_version"] == BENCHMARK_SCHEMA and manifest["schema_version"] == MANIFEST_SCHEMA,
             "E_SCHEMA", "unsupported protocol/schema")
    version = _dataset_version(seed)
    legacy_parent = version == "2.0.0"
    matcher = MATCHER_VERSION if legacy_parent else _V3_MATCHER
    contract = CONTRACT_VERSION if legacy_parent else "1.1.0"
    _require(manifest["contract_version"] == contract, "E_SCHEMA", "unsupported contract version")
    for key, expected in (("benchmark_id", "rag_eval_extended"), ("version", version), ("matcher_version", matcher)):
        _require(seed[key] == expected and manifest[key] == expected, "E_SCHEMA", f"unsupported {key}")
    _hash(manifest["seed_sha256"], "seed_sha256")
    _require(manifest["seed_sha256"] == seed_hash, "E_HASH", "raw seed hash mismatch")
    lineage = manifest["parent"]
    _obj(lineage, {"git_commit", "path", "git_lf_sha256", "historical_raw_sha256"}, "parent")
    _require(lineage == _PARENTS[version], "E_LINEAGE", "parent lineage mismatch")
    _list(seed["cases"], "cases")
    for case in seed["cases"]:
        _case(case, allow_whole_answer=not legacy_parent)
    ids = tuple(c["id"] for c in seed["cases"])
    parent_ids = tuple(c["id"] for c in parent)
    _strings(manifest["ordered_case_ids"], "ordered_case_ids")
    _require(ids == parent_ids == tuple(manifest["ordered_case_ids"]),
             "E_COVERAGE", "all thirty original IDs in original order are required")
    _list(manifest["cases"], "manifest cases")
    _require(len(manifest["cases"]) == len(ids), "E_COVERAGE", "incomplete manifest cases")
    source_names = {}
    _list(manifest["sources"], "sources")
    for source in manifest["sources"]:
        _obj(source, {"id", "file", "sha256"}, "source")
        _text(source["id"], "source id")
        _relative(source["file"], "source file", filename=True)
        _hash(source["sha256"], "source sha256")
        _require(source["id"] not in source_names and source["file"] not in source_names.values(),
                 "E_SCHEMA", "duplicate source identity")
        source_names[source["id"]] = source["file"]
    for case, old, record in zip(seed["cases"], parent, manifest["cases"]):
        _obj(record, {"id", "parent_case_sha256", "case_sha256", "parent_question_sha256", "question_sha256",
              "parent_predicates_sha256", "predicates_sha256", "grounding_status", "review_status", "reviewer",
              "evidence", "rationale"}, "manifest case")
        _require(record["id"] == case["id"], "E_COVERAGE", "manifest case order mismatch")
        old_predicate = _predicate(old, old=legacy_parent)
        _require(case["expected_source"] == old_predicate["expected_source"]
                 and case["expected_sources"] == old_predicate["expected_sources"],
                 "E_LINEAGE", "literal parent source identifiers changed")
        hashes = {"parent_case_sha256": _sha(_canonical(old)), "case_sha256": _sha(_canonical(case)),
                  "parent_question_sha256": _sha(old["question"].encode("utf-8")),
                  "question_sha256": _sha(case["question"].encode("utf-8")),
                  "parent_predicates_sha256": _sha(_canonical(old_predicate)),
                  "predicates_sha256": _sha(_canonical(_predicate(case)))}
        for name, expected in hashes.items():
            _hash(record[name], name)
            _require(record[name] == expected, "E_LINEAGE", f"{case['id']} {name} mismatch")
        _require(record["grounding_status"] == case["grounding_status"], "E_SCHEMA", "grounding status mismatch")
        _require(record["review_status"] in ("pending", "approved"), "E_SCHEMA", "invalid review status")
        if record["review_status"] == "approved":
            _text(record["reviewer"], "approved source reviewer")
        else:
            _require(record["reviewer"] is None, "E_SCHEMA", "pending review cannot name an approver")
        _text(record["rationale"], "case rationale")
        _list(record["evidence"], "case evidence")
        evidence_sources = set()
        for evidence in record["evidence"]:
            _obj(evidence, {"source_id", "physical_page", "line_range", "printed_page"}, "evidence")
            _text(evidence["source_id"], "evidence source id")
            _require(evidence["source_id"] in source_names, "E_SCHEMA", "unknown evidence source")
            file = source_names[evidence["source_id"]]
            _require(file in case["expected_sources"], "E_LINEAGE", "evidence source is not a parent lookup")
            evidence_sources.add(file)
            page, lines = evidence["physical_page"], evidence["line_range"]
            if file.lower().endswith(".pdf"):
                _require(type(page) is int and page > 0 and lines is None, "E_TYPE", "PDF requires physical page, not invented TXT lines")
            else:
                _require(page is None and type(lines) is list and len(lines) == 2
                         and all(type(n) is int and n > 0 for n in lines) and lines[0] <= lines[1],
                         "E_TYPE", "TXT requires a positive ordered line range")
            if evidence["printed_page"] is not None:
                _text(evidence["printed_page"], "printed page")
        _require(set(case["expected_sources"]) == evidence_sources, "E_SCHEMA", "each allowed source needs evidence")
    _require(set(source_names.values()) == {file for c in seed["cases"] for file in c["expected_sources"]},
             "E_COVERAGE", "source inventory must cover exactly the allowed legacy identifiers")
    _obj(manifest["thresholds"], {"strict", "loose", "hit_ratio"}, "thresholds")
    _require(all(type(v) in (int, float) and v == 1.0 and math.isfinite(v) for v in manifest["thresholds"].values()),
             "E_TYPE", "thresholds must be finite numeric 1.0 (not booleans or strings)")
    _require(manifest["status"] in ("provisional", "approved"), "E_SCHEMA", "invalid manifest status")
    _obj(manifest["approval"], {"kind", "reviewer"}, "approval")
    _require(manifest["approval"]["kind"] == "operator_declared", "E_SCHEMA", "approval is an operator declaration only")
    if manifest["status"] == "approved":
        _text(manifest["approval"]["reviewer"], "manifest approver")
    else:
        _require(manifest["approval"]["reviewer"] is None, "E_SCHEMA", "provisional manifest has no release approver")
    packet = manifest["source_packet"]
    _obj(packet, {"files", "sha256", "acceptance", "review_kind"}, "source_packet")
    _obj(packet["files"], packet_files(seed), "source packet files")
    for name, value in packet["files"].items():
        _relative(name, "packet identifier", filename=True)
        _hash(value, "packet file hash")
    _hash(packet["sha256"], "packet sha256")
    _require(packet["sha256"] == _sha(_canonical(packet["files"])), "E_HASH", "source packet index hash mismatch")
    _require(packet["acceptance"] == "traceable_references_only" and packet["review_kind"] == "operator_declared",
             "E_SCHEMA", "source packet does not constitute whole-answer approval")
    _obj(manifest["review_artifacts"], {"root-review.md", "packet-integrity-audit.json"}, "review artifacts")
    for value in manifest["review_artifacts"].values():
        _hash(value, "review artifact hash")
    return ids


def load_benchmark(seed_path: str | Path, manifest_path: str | Path | None = None, *,
                   historical: bool = False, parent_seed_path: str | Path | None = None,
                   source_packet_dir: str | Path | None = None) -> BenchmarkBundle:
    """Load identities/schema. Private packet verification is optional for inspection."""
    _require(type(historical) is bool, "E_TYPE", "historical must be boolean")
    raw = _read(seed_path)
    seed = _decode(raw)
    if historical:
        _require(type(seed) is list and manifest_path is None and source_packet_dir is None,
                 "E_LEGACY", "historical mode requires a v1 list without v2 manifest/packet")
        parent = _parent(seed_path)
        return BenchmarkBundle(parent, None, _sha(raw), None, None, tuple(c["id"] for c in parent), True, False)
    _require(type(seed) is not list, "E_LEGACY", "v1 arrays require explicit historical mode")
    _require(manifest_path is not None, "E_SCHEMA", "versioned benchmarks require a manifest")
    manifest_raw = _read(manifest_path)
    _require(b"\r" not in raw and b"\r" not in manifest_raw, "E_SCHEMA", "versioned JSON files require LF bytes")
    manifest = _decode(manifest_raw)
    version = _dataset_version(seed)
    parent_path = Path(parent_seed_path) if parent_seed_path is not None else ROOT / _PARENTS[version]["path"]
    ids = _validate(seed, manifest, _sha(raw), _parent(parent_path, version))
    verified = source_packet_dir is not None
    if verified:
        directory = Path(source_packet_dir)
        for name, expected in manifest["source_packet"]["files"].items():
            _require(_sha(_read(directory / name)) == expected, "E_PACKET", "private source packet bytes mismatch")
    bundle = BenchmarkBundle(seed, manifest, _sha(raw), _sha(manifest_raw), manifest["source_packet"]["sha256"], ids, False, verified)
    # Retain the lineage input accepted by this load, including relative paths
    # before a caller changes cwd. This private attribute is not a public field.
    object.__setattr__(bundle, "_parent_seed_path", parent_path.resolve())
    return bundle


def match_case(case: dict, answer: str, source_files: list[str]) -> dict:
    """All groups required; token presence and literal lookup only, never truth."""
    _case(case, allow_whole_answer=True)
    _require(type(answer) is str, "E_TYPE", "answer must be text")
    # Several retrieved chunks may legitimately cite the same file.
    _list(source_files, "source filenames", nonempty=False)
    for file in source_files:
        _relative(file, "source filename", filename=True)
    matches = [file for file in case["expected_sources"] if file in source_files]
    words = _tokens(answer)
    results = []
    if case["facts"] is not None:
        for group in case["facts"]["all_of"]:
            matched_variant = None
            for variant in group["any_of"]:
                needle = _tokens(variant)
                if any(words[i:i+len(needle)] == needle for i in range(len(words)-len(needle)+1)):
                    matched_variant = variant
                    break
            if matched_variant is None:
                # A terse answer can be correct alone but ambiguous inside a sentence.
                matched_variant = next((v for v in group.get("whole_answer", ()) if _tokens(v) == words), None)
            results.append({"id": group["id"], "matched": matched_variant is not None, "matched_variant": matched_variant})
    count = len(results)
    hits = sum(r["matched"] for r in results)
    unknown = case["grounding_status"] == "unknown"
    passed = not unknown and count > 0 and hits == count and bool(matches)
    return {"status": "unknown" if unknown else "passed" if passed else "failed", "fact_count": count,
            "matched_count": hits, "hit_ratio": hits / count if count else None, "facts": results,
            "source_matches": matches, "source_ok": bool(matches), "passed": passed,
            "whole_answer_factual_accuracy": "unknown"}


def release_preflight(bundle: BenchmarkBundle) -> dict:
    """Fail closed on unresolved source review; does not authorize model execution."""
    _require(type(bundle) is BenchmarkBundle, "E_TYPE", "expected BenchmarkBundle")
    _require(type(bundle.historical) is bool and type(bundle.source_packet_verified) is bool,
             "E_TYPE", "bundle mode/verification flags must be booleans")
    _require(_sha(_canonical(bundle.seed)) == bundle._seed_fingerprint
             and _sha(_canonical(bundle.manifest)) == bundle._manifest_fingerprint,
             "E_HASH", "loaded bundle was mutated; reload exact input bytes")
    errors = []
    unknown, pending = [], []
    if bundle.historical:
        errors.append({"code": "P_LEGACY", "message": "historical v1 is not v2 qualification"})
    else:
        ids = _validate(bundle.seed, bundle.manifest, bundle.seed_sha256,
                        _parent(getattr(bundle, "_parent_seed_path", None), _dataset_version(bundle.seed)))
        _require(ids == bundle.case_ids and bundle.source_packet_sha256 == bundle.manifest["source_packet"]["sha256"],
                 "E_HASH", "bundle identity mismatch")
        manifest = bundle.manifest
        unknown = [c["id"] for c in bundle.seed["cases"] if c["grounding_status"] != "supported"]
        pending = [c["id"] for c in manifest["cases"] if c["review_status"] != "approved"]
        for blocked, code, message in (
            (manifest["status"] != "approved", "P_PROVISIONAL", "manifest is not release approved"),
            (not bundle.source_packet_verified, "P_PACKET", "private source packet bytes not verified"),
            (bool(unknown), "P_SOURCE_UNKNOWN", "source grounding remains unknown"),
            (bool(pending), "P_REVIEW_PENDING", "independent source reviews incomplete"),
        ):
            if blocked:
                errors.append({"code": code, "message": message})
    return {"approved": not errors, "errors": errors, "unknown_case_ids": unknown,
            "pending_review_case_ids": pending, "case_count": len(bundle.case_ids),
            "seed_sha256": bundle.seed_sha256, "manifest_sha256": bundle.manifest_sha256,
            "source_packet_sha256": bundle.source_packet_sha256,
            "whole_answer_factual_accuracy": "unknown", "resource_approval": "not_granted"}


def _main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--seed", required=True)
    parser.add_argument("--manifest")
    parser.add_argument("--historical", action="store_true")
    parser.add_argument("--source-packet-dir")
    parser.add_argument("--preflight", action="store_true", help="exit 1 when source qualification is blocked")
    args = parser.parse_args()
    try:
        bundle = load_benchmark(args.seed, args.manifest, historical=args.historical, source_packet_dir=args.source_packet_dir)
        result = release_preflight(bundle)
        print(json.dumps(result, ensure_ascii=False, allow_nan=False))
        return 1 if args.preflight and not result["approved"] else 0
    except BenchmarkContractError as exc:
        print(json.dumps({"error": {"code": exc.code, "message": exc.message}}))
        return 2


if __name__ == "__main__":
    raise SystemExit(_main())
