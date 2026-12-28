"""Pure file/token fixtures. No app, model, network or real source approval."""
import copy
import hashlib
import json
from pathlib import Path
import subprocess
import sys

import pytest

from scripts import benchmark_contract as contract


ROOT = Path(__file__).resolve().parents[1]
SEED = ROOT / "eval/benchmarks/rag_eval_extended.v2.json"
MANIFEST = ROOT / "eval/benchmarks/rag_eval_extended.v2.manifest.json"


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


def canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")


def encoded(value):
    return (json.dumps(value, ensure_ascii=False, indent=2) + "\n").encode("utf-8")


def documents():
    return json.loads(SEED.read_bytes()), json.loads(MANIFEST.read_bytes())


def predicate(case, old=False):
    return {"facts": case["expected_contains"] if old else case["facts"],
            "expected_source": case["expected_source"],
            "expected_sources": case.get("expected_sources", [case["expected_source"]])}


def reseal(seed, manifest):
    """Fixture authoring only; never attest actual source truth by rehashing."""
    manifest["seed_sha256"] = sha(encoded(seed))
    for case, record in zip(seed["cases"], manifest["cases"]):
        record["case_sha256"] = sha(canonical(case))
        record["question_sha256"] = sha(case["question"].encode("utf-8"))
        record["predicates_sha256"] = sha(canonical(predicate(case)))
        record["grounding_status"] = case["grounding_status"]


def write_pair(tmp_path, seed=None, manifest=None, *, seal=False):
    if seed is None:
        seed, manifest = documents()
    if seal:
        reseal(seed, manifest)
    seed_path, manifest_path = tmp_path / "seed.json", tmp_path / "manifest.json"
    seed_path.write_bytes(encoded(seed))
    manifest_path.write_bytes(encoded(manifest))
    # The fixture serialization matches authoring byte layout for unchanged data.
    return seed_path, manifest_path


def error(code, callback):
    with pytest.raises(contract.BenchmarkContractError) as caught:
        callback()
    assert caught.value.code == code
    assert caught.value.message


def case(number):
    return documents()[0]["cases"][number - 1]


def matched(number, answer, files=None):
    c = case(number)
    return contract.match_case(c, answer, files if files is not None else [c["expected_source"]])


def private_fixture(tmp_path, manifest):
    directory = tmp_path / "packet"
    directory.mkdir()
    for name in manifest["source_packet"]["files"]:
        raw = ("SYNTHETIC, NOT SOURCE APPROVAL: " + name).encode()
        (directory / name).write_bytes(raw)
        manifest["source_packet"]["files"][name] = sha(raw)
    manifest["source_packet"]["sha256"] = sha(canonical(manifest["source_packet"]["files"]))
    return directory


def approved_fixture(tmp_path):
    """Hypothetical data only. Does not resolve real RAG-030 or actual review."""
    seed, manifest = documents()
    unresolved = seed["cases"][-1]
    unresolved.update(grounding_status="supported", unresolved_legacy_predicates=[],
                      notes="SYNTHETIC hypothetical source fact, not the actual book.",
                      facts={"all_of": [{"id": "fixture-grade", "any_of": ["1 класс"],
                          "equivalence_rationale": "SYNTHETIC fixture only; no real source attestation."}]})
    for record in manifest["cases"]:
        record.update(review_status="approved", reviewer="SYNTHETIC reviewer, not actual acceptance")
    manifest.update(status="approved", approval={"kind": "operator_declared", "reviewer": "SYNTHETIC fixture approver"})
    directory = private_fixture(tmp_path, manifest)
    paths = write_pair(tmp_path, seed, manifest, seal=True)
    return paths, directory


def test_actual_bundle_is_provisional_all_thirty_and_no_quality_pass():
    bundle = contract.load_benchmark(SEED, MANIFEST)
    result = contract.release_preflight(bundle)
    assert bundle.case_ids == tuple(f"RAG-{i:03}" for i in range(1, 31))
    assert result["case_count"] == 30
    assert not result["approved"]
    assert result["unknown_case_ids"] == ["RAG-030"]
    assert result["pending_review_case_ids"] == list(bundle.case_ids)
    assert {e["code"] for e in result["errors"]} == {"P_PROVISIONAL", "P_PACKET", "P_SOURCE_UNKNOWN", "P_REVIEW_PENDING"}
    assert result["whole_answer_factual_accuracy"] == "unknown"
    assert result["resource_approval"] == "not_granted"


def test_new_lf_hashes_and_unchanged_legacy_meaning():
    seed, manifest = documents()
    parent_raw = (ROOT / contract.PARENT_PATH).read_bytes()
    assert sha(parent_raw) in {contract.PARENT_LF_SHA256, contract.PARENT_CRLF_SHA256}
    assert sha(parent_raw.replace(b"\r\n", b"\n")) == contract.PARENT_LF_SHA256
    assert b"\r" not in SEED.read_bytes() + MANIFEST.read_bytes()
    assert sha(SEED.read_bytes()) == manifest["seed_sha256"]
    assert sha(canonical(manifest["source_packet"]["files"])) == manifest["source_packet"]["sha256"]
    parent = json.loads(parent_raw)
    assert [c["id"] for c in seed["cases"]] == [c["id"] for c in parent]
    for old, new, record in zip(parent, seed["cases"], manifest["cases"]):
        assert record["parent_case_sha256"] == sha(canonical(old))
        assert old["expected_source"] == new["expected_source"]
    attributes = (ROOT / ".gitattributes").read_text()
    assert "/eval/benchmarks/rag_eval_extended.v2.json text eol=lf" in attributes
    assert "/eval/benchmarks/rag_eval_extended.v2.manifest.json text eol=lf" in attributes
    assert "eval/rag_eval_extended.json" not in attributes
    public = (SEED.read_bytes() + MANIFEST.read_bytes()).decode()
    assert "C:/" not in public and "C:\\" not in public and ".png" not in public


def test_valid_fixture_preflight_is_only_operator_claim(tmp_path):
    paths, directory = approved_fixture(tmp_path)
    bundle = contract.load_benchmark(*paths, source_packet_dir=directory)
    result = contract.release_preflight(bundle)
    assert result["approved"] and not result["errors"]
    assert result["whole_answer_factual_accuracy"] == "unknown"
    assert result["resource_approval"] == "not_granted"


def test_claiming_manifest_approval_does_not_resolve_unknown(tmp_path):
    seed, manifest = documents()
    manifest.update(status="approved", approval={"kind": "operator_declared", "reviewer": "fixture"})
    for record in manifest["cases"]:
        record.update(review_status="approved", reviewer="fixture")
    directory = private_fixture(tmp_path, manifest)
    paths = write_pair(tmp_path, seed, manifest)
    result = contract.release_preflight(contract.load_benchmark(*paths, source_packet_dir=directory))
    assert not result["approved"]
    assert [e["code"] for e in result["errors"]] == ["P_SOURCE_UNKNOWN"]
    assert result["case_count"] == 30


@pytest.mark.parametrize("mutation", ["drop", "duplicate", "reorder", "add", "empty"])
def test_case_coverage_cannot_be_changed(tmp_path, mutation):
    seed, manifest = documents()
    if mutation == "drop": seed["cases"].pop()
    if mutation == "duplicate": seed["cases"][-1] = copy.deepcopy(seed["cases"][0])
    if mutation == "reorder": seed["cases"][0], seed["cases"][1] = seed["cases"][1], seed["cases"][0]
    if mutation == "add": seed["cases"].append(copy.deepcopy(seed["cases"][0]))
    if mutation == "empty": seed["cases"] = []
    manifest["seed_sha256"] = sha(encoded(seed))
    paths = write_pair(tmp_path, seed, manifest)
    error("E_SCHEMA" if mutation == "empty" else "E_COVERAGE", lambda: contract.load_benchmark(*paths))


@pytest.mark.parametrize("target", ["manifest_order", "manifest_drop", "manifest_case_order"])
def test_manifest_coverage(tmp_path, target):
    seed, manifest = documents()
    if target == "manifest_order": manifest["ordered_case_ids"].reverse()
    if target == "manifest_drop": manifest["cases"].pop()
    if target == "manifest_case_order": manifest["cases"].reverse()
    error("E_COVERAGE", lambda: contract.load_benchmark(*write_pair(tmp_path, seed, manifest)))


@pytest.mark.parametrize("target", ["parent_case_sha256", "case_sha256", "parent_question_sha256",
                         "question_sha256", "parent_predicates_sha256", "predicates_sha256"])
def test_per_case_parent_new_lineage_hashes(tmp_path, target):
    seed, manifest = documents()
    manifest["cases"][0][target] = "0" * 64
    error("E_LINEAGE", lambda: contract.load_benchmark(*write_pair(tmp_path, seed, manifest)))


def test_parent_commit_and_actual_parent_bytes(tmp_path):
    seed, manifest = documents()
    manifest["parent"]["git_commit"] = "a" * 40
    error("E_LINEAGE", lambda: contract.load_benchmark(*write_pair(tmp_path, seed, manifest)))
    wrong_parent = tmp_path / "parent.json"
    wrong_parent.write_bytes(b"[]\n")
    error("E_LINEAGE", lambda: contract.load_benchmark(SEED, MANIFEST, parent_seed_path=wrong_parent))


@pytest.mark.parametrize("approved", [False, True])
def test_explicit_parent_survives_preflight_without_default_parent(tmp_path, monkeypatch, approved):
    parent = tmp_path / "explicit-parent.json"
    parent.write_bytes((ROOT / contract.PARENT_PATH).read_bytes())
    if approved:
        paths, directory = approved_fixture(tmp_path)
    else:
        paths, directory = (SEED, MANIFEST), None
    monkeypatch.setattr(contract, "ROOT", tmp_path / "no-default-parent")
    bundle = contract.load_benchmark(*paths, parent_seed_path=parent, source_packet_dir=directory)
    result = contract.release_preflight(bundle)
    assert result["approved"] is approved
    assert result["case_count"] == 30
    assert result["whole_answer_factual_accuracy"] == "unknown"
    assert result["resource_approval"] == "not_granted"
    if not approved:
        assert result["unknown_case_ids"] == ["RAG-030"]
        assert result["pending_review_case_ids"] == list(bundle.case_ids)
        assert {entry["code"] for entry in result["errors"]} == {
            "P_PROVISIONAL", "P_PACKET", "P_SOURCE_UNKNOWN", "P_REVIEW_PENDING"}


def test_relative_explicit_parent_survives_working_directory_change(tmp_path, monkeypatch):
    parent = tmp_path / "parent.json"
    parent.write_bytes((ROOT / contract.PARENT_PATH).read_bytes())
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(contract, "ROOT", tmp_path / "no-default-parent")
    bundle = contract.load_benchmark(SEED, MANIFEST, parent_seed_path="parent.json")
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)
    assert not contract.release_preflight(bundle)["approved"]


def test_explicit_parent_is_revalidated_after_load(tmp_path, monkeypatch):
    parent = tmp_path / "parent.json"
    parent.write_bytes((ROOT / contract.PARENT_PATH).read_bytes())
    monkeypatch.setattr(contract, "ROOT", tmp_path / "no-default-parent")
    bundle = contract.load_benchmark(SEED, MANIFEST, parent_seed_path=parent)
    parent.write_bytes(b"[]\n")
    error("E_LINEAGE", lambda: contract.release_preflight(bundle))


def test_source_lookup_cannot_be_renamed_even_with_resealed_case(tmp_path):
    seed, manifest = documents()
    seed["cases"][21]["expected_source"] = seed["cases"][21]["expected_source"].replace("Пенкратова", "Панкратова")
    seed["cases"][21]["expected_sources"] = [seed["cases"][21]["expected_source"]]
    error("E_LINEAGE", lambda: contract.load_benchmark(*write_pair(tmp_path, seed, manifest, seal=True)))


def test_raw_seed_hash_mismatch(tmp_path):
    paths = write_pair(tmp_path)
    paths[0].write_bytes(paths[0].read_bytes() + b" ")
    error("E_HASH", lambda: contract.load_benchmark(*paths))


@pytest.mark.parametrize("which", [0, 1])
def test_new_crlf_not_silently_rehashed(tmp_path, which):
    paths = write_pair(tmp_path)
    paths[which].write_bytes(paths[which].read_bytes().replace(b"\n", b"\r\n"))
    error("E_SCHEMA", lambda: contract.load_benchmark(*paths))


def test_legacy_is_explicit_historical_only_and_both_bytes_supported(tmp_path):
    parent_raw = (ROOT / contract.PARENT_PATH).read_bytes().replace(b"\r\n", b"\n")
    for suffix, raw in (("lf", parent_raw), ("crlf", parent_raw.replace(b"\n", b"\r\n"))):
        p = tmp_path / (suffix + ".json")
        p.write_bytes(raw)
        error("E_LEGACY", lambda: contract.load_benchmark(p, MANIFEST))
        b = contract.load_benchmark(p, historical=True)
        assert not contract.release_preflight(b)["approved"]
        assert contract.release_preflight(b)["errors"][0]["code"] == "P_LEGACY"
        error("E_LEGACY", lambda: contract.load_benchmark(p, MANIFEST, historical=True))
    error("E_LEGACY", lambda: contract.load_benchmark(SEED, historical=True))
    error("E_TYPE", lambda: contract.load_benchmark(SEED, MANIFEST, historical="true"))


@pytest.mark.parametrize("raw", [b"", b"\xff", b'{"a":1,"a":2}', b'{"x":NaN}', b'{"x":Infinity}', b'{"x":1e999}'])
def test_strict_json_rejects_empty_invalid_duplicate_and_nonfinite(tmp_path, raw):
    p = tmp_path / "bad.json"
    p.write_bytes(raw)
    error("E_JSON", lambda: contract.load_benchmark(p, MANIFEST))


@pytest.mark.parametrize("value", ["nan", "1.0", None, True, 0.99, float("nan"), float("inf")])
def test_threshold_types_nonfinite_and_no_relaxation(tmp_path, value):
    seed, manifest = documents()
    manifest["thresholds"]["strict"] = value
    expected = "E_JSON" if type(value) is float and not value <= 1.0 else "E_TYPE"
    error(expected, lambda: contract.load_benchmark(*write_pair(tmp_path, seed, manifest)))


@pytest.mark.parametrize("value", [10**400, -(10**400)])
def test_huge_integer_threshold_is_typed_invalid_input(tmp_path, value):
    seed, manifest = documents()
    manifest["thresholds"]["strict"] = value
    error("E_TYPE", lambda: contract.load_benchmark(*write_pair(tmp_path, seed, manifest)))


@pytest.mark.parametrize("value,code", [
    (10**400, "E_TYPE"), (-(10**400), "E_TYPE"), (True, "E_TYPE"),
    ("1.0", "E_TYPE"), (float("inf"), "E_JSON"),
])
def test_invalid_threshold_cli_is_structured_exit_two(tmp_path, value, code):
    seed, manifest = documents()
    manifest["thresholds"]["strict"] = value
    seed_path, manifest_path = write_pair(tmp_path, seed, manifest)
    result = subprocess.run([sys.executable, "-B", "-I", "-S", str(ROOT / "scripts/benchmark_contract.py"),
        "--seed", str(seed_path), "--manifest", str(manifest_path), "--preflight"],
        cwd=tmp_path, capture_output=True, encoding="utf-8")
    assert result.returncode == 2
    assert json.loads(result.stdout)["error"]["code"] == code
    assert "Traceback" not in result.stderr


@pytest.mark.parametrize("target", ["seed_schema", "manifest_schema", "version", "matcher", "extra_field", "empty_groups", "bad_fact_type", "empty_variants", "unknown_with_facts"])
def test_schema_and_type_rejection(tmp_path, target):
    seed, manifest = documents()
    if target == "seed_schema": seed["schema_version"] = "localrag.server-eval.v1"
    if target == "manifest_schema": manifest["schema_version"] = "localrag.benchmark.v1"
    if target == "version": seed["version"] = 2
    if target == "matcher": seed["matcher_version"] = "unknown"
    if target == "extra_field": seed["cases"][0]["quality_passed"] = True
    if target == "empty_groups": seed["cases"][0]["facts"]["all_of"] = []
    if target == "bad_fact_type": seed["cases"][0]["facts"]["all_of"][0]["any_of"] = [1]
    if target == "empty_variants": seed["cases"][0]["facts"]["all_of"][0]["any_of"] = []
    if target == "unknown_with_facts": seed["cases"][-1]["facts"] = {"all_of": []}
    paths = write_pair(tmp_path, seed, manifest, seal=True)
    error("E_TYPE" if target == "bad_fact_type" else "E_SCHEMA", lambda: contract.load_benchmark(*paths))


def test_packet_index_and_actual_private_bytes(tmp_path):
    seed, manifest = documents()
    manifest["source_packet"]["sha256"] = "0" * 64
    error("E_HASH", lambda: contract.load_benchmark(*write_pair(tmp_path, seed, manifest)))
    seed, manifest = documents()
    directory = private_fixture(tmp_path, manifest)
    paths = write_pair(tmp_path, seed, manifest)
    bundle = contract.load_benchmark(*paths, source_packet_dir=directory)
    assert bundle.source_packet_verified
    (directory / "cases.json").write_bytes(b"tampered")
    error("E_PACKET", lambda: contract.load_benchmark(*paths, source_packet_dir=directory))


@pytest.mark.parametrize("target", ["absolute_source", "bad_page", "invented_pdf_lines", "missing_source_evidence", "reviewer", "status"])
def test_manifest_locators_and_attestation_schema(tmp_path, target):
    seed, manifest = documents()
    if target == "absolute_source": manifest["sources"][0]["file"] = "C:/private/book.txt"
    if target == "bad_page": manifest["cases"][3]["evidence"][0]["physical_page"] = True
    if target == "invented_pdf_lines": manifest["cases"][3]["evidence"][0]["line_range"] = [1,2]
    if target == "missing_source_evidence": manifest["cases"][9]["evidence"] = manifest["cases"][9]["evidence"][:1]
    if target == "reviewer": manifest["cases"][0]["review_status"] = "approved"
    if target == "status": manifest["status"] = "source_prepared"
    expected = "E_TYPE" if target in {"bad_page", "invented_pdf_lines", "reviewer"} else "E_SCHEMA"
    error(expected, lambda: contract.load_benchmark(*write_pair(tmp_path, seed, manifest)))


def test_nested_bundle_mutation_fails_closed():
    bundle = contract.load_benchmark(SEED, MANIFEST)
    bundle.manifest["status"] = "approved"
    error("E_HASH", lambda: contract.release_preflight(bundle))


def test_extra_source_inventory_is_not_silently_accepted(tmp_path):
    seed, manifest = documents()
    manifest["sources"].append({"id":"extra", "file":"unrelated.pdf", "sha256":"0"*64})
    error("E_COVERAGE", lambda: contract.load_benchmark(*write_pair(tmp_path, seed, manifest)))


def test_repeated_chunk_source_names_are_not_duplicate_case_coverage():
    file=case(1)["expected_source"]
    result=matched(1,"Корней Чуковский",[file,file,file])
    assert result["passed"] and result["source_matches"] == [file]


def test_019_both_compilers_are_mandatory():
    assert matched(19, "Составители В. Е. Степанова и А. Я. Шевеленко.")["passed"]
    assert not matched(19, "Составитель В. Е. Степанова.")["passed"]
    assert not matched(19, "Составитель А. Я. Шевеленко.")["passed"]


AUTHORS = ["Н. Я. Виленкин", "К. И. Нешков", "С. И. Шварцбурд", "А. Д. Семушин", "А. С. Чесноков"]


@pytest.mark.parametrize("omitted", range(5))
def test_025_all_five_authors_required(omitted):
    answer = ", ".join(a for i,a in enumerate(AUTHORS) if i != omitted)
    result = matched(25, answer)
    assert not result["passed"] and result["matched_count"] == 4 and result["fact_count"] == 5


def test_025_optional_correct_editor_does_not_substitute_for_authors():
    assert not matched(25, "Редактор А. И. Маркушевич.")["passed"]
    assert matched(25, "Авторы: " + ", ".join(AUTHORS) + "; редактор А. И. Маркушевич.")["passed"]


def test_022_true_person_and_unchanged_literal_lookup():
    file = case(22)["expected_source"]
    assert "Пенкратова" in file
    assert matched(22, "Соавтор А. М. Панкратова; также редактор.", [file])["passed"]
    assert not matched(22, "А. М. Пенкратова", [file])["passed"]
    assert not matched(22, "А. М. Панкратова", [file.replace("Пенкратова", "Панкратова")])["passed"]


def test_005_supported_coauthor_and_editor_and_no_fuzzy_names():
    assert matched(5, "А. Н. Колмогоров - соавтор и редактор.")["passed"]
    assert not matched(5, "А. Н. Калмогоров")["passed"]


def test_020_distinct_whole_tokens_not_id_hardcoding():
    assert not matched(20, "XV век")["passed"]
    assert not matched(20, "V век")["passed"]
    assert matched(20, "V–XV века")["passed"]
    renamed = case(20)
    renamed["id"] = "unrelated-id"
    assert not contract.match_case(renamed, "XV", renamed["expected_sources"])["passed"]
    assert contract.match_case(renamed, "V - XV", renamed["expected_sources"])["passed"]


def test_other_mandatory_groups_not_general_or():
    assert not matched(4, "10 класс")["passed"]
    assert matched(4, "Для 10 и 11 классов.")["passed"]
    assert not matched(11, "в труде и в быту")["passed"]
    assert matched(11, "В труде и в быту, в учебной и общественной работе.")["passed"]


@pytest.mark.parametrize("number", [6,13,14])
def test_only_reviewed_equivalent_grade_forms(number):
    assert matched(number, "Для 1 класса.")["passed"] is False  # not an authored variant
    assert matched(number, "1 класс")["passed"]
    assert not matched(number, "2 класс, издание 1")["passed"]


def test_030_never_passes_from_filename_digit_or_abstention():
    for answer in ("1", "1 класс", "Первая школьная книга", "Неизвестно"):
        result = matched(30, answer)
        assert result["status"] == "unknown" and not result["passed"]
        assert result["fact_count"] == 0 and result["hit_ratio"] is None


def test_known_extra_false_fact_not_auto_verified_by_bounded_pass():
    result = matched(2, "Айболит поехал в Африку. Волки верхом на кобыле повезли его.")
    assert result["passed"]
    assert result["whole_answer_factual_accuracy"] == "unknown"
    sole = matched(5, "Единственный автор А.Н. Колмогоров.")
    assert sole["passed"] and sole["whole_answer_factual_accuracy"] == "unknown"


@pytest.mark.parametrize("answer,files", [(1,[]),(None,[]),(True,[]),("text","a.txt"),("text",[False]),("text",["C:/book.txt"])])
def test_match_input_type_validation(answer, files):
    error("E_SCHEMA" if files == ["C:/book.txt"] else "E_TYPE", lambda: contract.match_case(case(1), answer, files))


def test_imports_and_help_are_thin_without_app_or_third_party():
    script = "import sys; sys.path.insert(0, sys.argv[1]); import benchmark_contract; assert not any(n in sys.modules for n in ['app','fastapi','requests','torch','numpy'])"
    result = subprocess.run([sys.executable,"-B","-I","-S","-c",script,str(ROOT/"scripts")],capture_output=True,text=True)
    assert result.returncode == 0, result.stderr
    for args in ([str(ROOT/"scripts/benchmark_contract.py"),"--help"],["-m","scripts.benchmark_contract","--help"]):
        result = subprocess.run([sys.executable,"-B",*args],cwd=ROOT,capture_output=True,text=True)
        assert result.returncode == 0 and "--preflight" in result.stdout


def test_actual_preflight_cli_exits_one_and_invalid_input_exits_two(tmp_path):
    script=ROOT/"scripts/benchmark_contract.py"
    result=subprocess.run([sys.executable,"-B",str(script),"--seed",str(SEED),"--manifest",str(MANIFEST),"--preflight"],capture_output=True,text=True)
    assert result.returncode == 1
    assert not json.loads(result.stdout)["approved"]
    result=subprocess.run([sys.executable,"-B",str(script),"--seed",str(tmp_path/"missing")],capture_output=True,text=True)
    assert result.returncode == 2 and json.loads(result.stdout)["error"]["code"] == "E_IO"


V3_SEED = ROOT / "eval/benchmarks/rag_eval_extended.v3.json"
V3_MANIFEST = ROOT / "eval/benchmarks/rag_eval_extended.v3.manifest.json"


def test_edition_dataset_has_its_own_lineage_and_requires_independent_review():
    old, origin = documents()
    bundle = contract.load_benchmark(V3_SEED, V3_MANIFEST)
    assert bundle.seed["version"] == "3.0.0"
    assert bundle.case_ids == tuple(origin["ordered_case_ids"])
    assert bundle.manifest["parent"]["git_lf_sha256"] == origin["seed_sha256"]
    assert bundle.manifest["sources"] == origin["sources"]
    assert bundle.manifest["thresholds"] == origin["thresholds"]
    changed = [new["id"] for new, previous in zip(bundle.seed["cases"], old["cases"], strict=True)
               if new != previous]
    assert changed == ["RAG-003", "RAG-012", "RAG-030"]
    assert old["cases"][-1]["grounding_status"] == "unknown"
    assert bundle.manifest["cases"][-1]["evidence"] == [
        dict(source_id="S05", physical_page=5, printed_page=None, line_range=None)
    ]
    assert bundle.source_packet_sha256 != origin["source_packet"]["sha256"]
    assert set(bundle.manifest["source_packet"]["files"]) == set(origin["source_packet"]["files"]) | {
        "source-amendments-v3.json", "S05-p005.png"
    }
    result = contract.release_preflight(bundle)
    assert not result["approved"] and result["unknown_case_ids"] == []
    assert result["pending_review_case_ids"] == list(bundle.case_ids)
    assert {e["code"] for e in result["errors"]} == {"P_PROVISIONAL", "P_PACKET", "P_REVIEW_PENDING"}


def test_short_answers_match_the_question_and_source():
    cases = json.loads(V3_SEED.read_bytes())["cases"]
    for row, correct, wrong in (
        (cases[2], ("Шакал.", "Телеграмму привёз шакал."), ("Гиппопотам.", "Шакал отправил телеграмму.")),
        (cases[11], ("Для студентов архитектурных специальностей.", "Студентам архитектурных вузов."),
         ("Для вузов.", "Для студентов медицинских специальностей.")),
    ):
        for answer in correct:
            assert contract.match_case(row, answer, row["expected_sources"])["passed"]
            assert not contract.match_case(row, answer, ["Чужая книга.pdf"])["passed"]
        for answer in wrong:
            assert not contract.match_case(row, answer, row["expected_sources"])["passed"]


def test_edition_requires_fact_and_literal_source():
    edition = json.loads(V3_SEED.read_bytes())["cases"][-1]
    assert edition["id"] == "RAG-030" and "издание" in edition["question"]
    expected = [edition["expected_source"]]
    for answer in ("Седьмое.", "Издание седьмое", "7", "7-е.", "7-ое издание", "Это 7-е издание.",
                   "Издание № 7", "VII издание", "Скан седьмого издания"):
        result = contract.match_case(edition, answer, expected)
        assert result["passed"] and result["fact_count"] == 1, answer
        assert result["whole_answer_factual_accuracy"] == "unknown"
    for answer in ("1987", "1 класс", "7 класс", "7-й класс", "Седьмой класс", "17-е издание",
                   "Издание 17", "В 1987 году", "Издание шестое", "VII класс", "1"):
        assert not contract.match_case(edition, answer, expected)["passed"], answer
    assert not contract.match_case(edition, "Седьмое.", ["Другая книга.pdf"])["passed"]


def test_dataset_cannot_use_another_versions_manifest_packet_or_parent(tmp_path):
    error("E_SCHEMA", lambda: contract.load_benchmark(V3_SEED, MANIFEST))
    error("E_SCHEMA", lambda: contract.load_benchmark(SEED, V3_MANIFEST))
    error("E_LINEAGE", lambda: contract.load_benchmark(V3_SEED, V3_MANIFEST,
                                                      parent_seed_path=ROOT / contract.PARENT_PATH))
    seed, manifest = json.loads(V3_SEED.read_bytes()), json.loads(V3_MANIFEST.read_bytes())
    manifest["source_packet"] = documents()[1]["source_packet"]
    error("E_SCHEMA", lambda: contract.load_benchmark(*write_pair(tmp_path, seed, manifest)))
    old, old_manifest = documents()
    old["cases"][0]["facts"]["all_of"][0]["whole_answer"] = ["extra"]
    error("E_SCHEMA", lambda: contract.load_benchmark(*write_pair(tmp_path, old, old_manifest, seal=True)))


def test_edition_parent_rechecked_at_preflight(tmp_path):
    parent = tmp_path / "v2.json"
    parent.write_bytes(SEED.read_bytes())
    bundle = contract.load_benchmark(V3_SEED, V3_MANIFEST, parent_seed_path=parent)
    parent.write_bytes(b"{}\n")
    error("E_LINEAGE", lambda: contract.release_preflight(bundle))
