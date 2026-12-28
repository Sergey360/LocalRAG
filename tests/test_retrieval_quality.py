from pathlib import Path
import importlib.util
import sys

import pytest


ROOT_DIR = Path(__file__).resolve().parent.parent
APP_DIR = ROOT_DIR / "app"
APP_MODULE_PATH = ROOT_DIR / "app" / "app.py"
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))
SPEC = importlib.util.spec_from_file_location("localrag_core", APP_MODULE_PATH)
assert SPEC is not None and SPEC.loader is not None
rag_core = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(rag_core)


class FakeDoc:
    def __init__(self, page_content, source, page=0):
        self.page_content = page_content
        self.metadata = {"source": source, "page": page}


class FakeDocStore:
    def __init__(self, documents):
        self._dict = documents

    def search(self, doc_id):
        return self._dict[doc_id]


class FakeVectorDb:
    def __init__(self, documents, vector_results):
        self.docstore = FakeDocStore(documents)
        self.index_to_docstore_id = {idx: doc_id for idx, doc_id in enumerate(documents)}
        self._vector_results = vector_results

    def similarity_search_with_score(self, question, k):
        return self._vector_results[:k]


def test_is_low_signal_pdf_chunk_filters_ocr_noise():
    noisy = FakeDoc(
        "Ах! У Ш Шш Ж sJP jkvJj/ 10",
        "/hostfs/c/Temp/PDF/Букварь.pdf",
    )
    good = FakeDoc(
        (
            "Айболит получил телеграмму и сразу поехал в Африку лечить больных зверей. "
            "Он торопился помочь детям и не стал откладывать поездку."
        ),
        "/hostfs/c/Temp/PDF/Айболит.pdf",
    )

    assert rag_core.is_low_signal_pdf_chunk(noisy) is True
    assert rag_core.is_low_signal_pdf_chunk(good) is False


@pytest.mark.parametrize(("text", "filtered"), [
    ("Срок: 05.11.2026", False),
    ("Вылет\n7:05", False),
    ("Катер уходит в 19:45.", False),
    ("Страница: 3", True),
    ("19:45", True),
    ("А Ш / Ш 19:45", True),
    ("Вылет: 29:70", True),
])
def test_is_low_signal_pdf_chunk_preserves_labeled_dates_and_times(text, filtered):
    assert rag_core.is_low_signal_pdf_chunk(FakeDoc(text, "flight.pdf", page=2)) is filtered


def test_is_low_signal_pdf_chunk_keeps_cover_pages():
    cover = FakeDoc(
        "УЧЕБНИК ДЛЯ 10-11 КЛАССА",
        "/hostfs/c/Temp/PDF/Алгебра и начала анализа. 10 -11 класс. (А.Н. Колмогоров. 1990 год).pdf",
        page=0,
    )

    assert rag_core.is_low_signal_pdf_chunk(cover) is False


def test_is_low_signal_pdf_chunk_keeps_synthetic_source_headers():
    header = FakeDoc(
        "Заголовок файла: Математика. 5 класс. Файл: Математика. 5 класс - учебное пособие.",
        "/hostfs/c/Temp/PDF/Математика. 5 класс - учебное пособие. (А.И. Маркушевич. 1971 год).pdf",
        page=0,
    )
    header.metadata["synthetic_source_header"] = True

    assert rag_core.is_low_signal_pdf_chunk(header) is False


def test_build_source_header_text_extracts_filename_metadata():
    text = rag_core.build_source_header_text(
        Path("Математика. 5 класс - учебное пособие. (А.И. Маркушевич. 1971 год).pdf")
    )

    assert "Математика. 5 класс" in text
    assert "1971" in text
    assert "А.И. Маркушевич" in text
    assert "Класс: 5." in text
    assert "Автор или редактор:" not in text and "Год издания:" not in text


def test_load_documents_reads_supported_files_directly(tmp_path, monkeypatch):
    docs_root = tmp_path / "docs"
    docs_root.mkdir()
    (docs_root / "notes.txt").write_text("alpha beta gamma", encoding="utf-8")
    nested = docs_root / "nested"
    nested.mkdir()
    (nested / "readme.md").write_text("delta epsilon", encoding="utf-8")
    (nested / "ignore.bin").write_bytes(b"\x00\x01")

    monkeypatch.setattr(rag_core, "get_docs_path", lambda: docs_root)

    docs = rag_core.load_documents()
    contents = [doc.page_content for doc in docs]
    sources = [str((getattr(doc, "metadata", {}) or {}).get("source", "")) for doc in docs]

    assert any("alpha beta gamma" in value for value in contents)
    assert any("delta epsilon" in value for value in contents)
    assert any("Заголовок файла:" in value for value in contents)
    assert all(not source.endswith("ignore.bin") for source in sources)


def test_only_scanned_pages_or_repeated_watermarks_use_pdf_ocr(tmp_path, monkeypatch):
    file = tmp_path / "Folder with spaces" / "Документ.pdf"
    file.parent.mkdir()
    file.touch()
    plain = "Регистрация пассажиров начинается в восемь утра."
    content = [plain, "", "site.example", "site.example"]
    monkeypatch.setattr(rag_core, "get_docs_path", lambda: file.parent)
    monkeypatch.setattr(rag_core, "PyPDFLoader", lambda name: [
        FakeDoc(text, name, page=n) for n, text in enumerate(content)
    ])
    calls = []

    def recognize(path, page):
        calls.append((path, page))
        return {1: "Выход к причалу 41.", 2: "Билеты выдают в кассе № 52.", 3: ""}[page]

    monkeypatch.setattr(rag_core, "_recognize_pdf_page", recognize)
    monkeypatch.setattr(rag_core, "PDF_OCR", False)
    assert [doc.page_content for doc in rag_core.load_documents()[:-1]] == content
    assert not calls
    monkeypatch.setattr(rag_core, "PDF_OCR", True)
    first, scan, signed, empty, header = rag_core.load_documents()
    assert calls == [(file, 1), (file, 2), (file, 3)]
    assert first.page_content == plain and empty.page_content == "site.example"
    assert "41" in scan.page_content and "52" in signed.page_content
    assert "page 2" in rag_core.format_document_source_label(scan)
    assert header.metadata["synthetic_source_header"]


@pytest.mark.parametrize("server", [True, False])
def test_ocr_failure_preserves_working_index_and_hides_output(tmp_path, monkeypatch, server, caplog):
    (tmp_path / "private.pdf").touch()
    previous = object()
    monkeypatch.setattr(rag_core, "SERVER_MODE", server)
    monkeypatch.setattr(rag_core, "get_docs_path", lambda: tmp_path)
    monkeypatch.setattr(rag_core, "PyPDFLoader", lambda name: [FakeDoc("", name)])
    monkeypatch.setattr(rag_core, "PDF_OCR", True)
    monkeypatch.setattr(rag_core, "vectordb", previous)
    for name in ("needs_reindex", "index_status_code", "index_status_params"):
        monkeypatch.setattr(rag_core, name, getattr(rag_core, name))

    def fail(*args, **kwargs):
        raise FileNotFoundError("sensitive output from private.pdf")

    monkeypatch.setattr(rag_core.subprocess, "run", fail)
    message = rag_core.rebuild_index()
    assert rag_core.vectordb is previous and rag_core.needs_reindex
    assert rag_core.index_status_code == "build_failed"
    assert "private.pdf" not in message + caplog.text


def test_switching_pdf_ocr_invalidates_both_modes(tmp_path, monkeypatch):
    monkeypatch.setattr(rag_core, "INDEX_PATH", tmp_path)
    monkeypatch.setattr(rag_core, "INDEX_METADATA_FILE", tmp_path / "index.meta.json")
    monkeypatch.setattr(rag_core, "SERVER_MODE", False)
    for enabled in (False, True):
        monkeypatch.setattr(rag_core, "PDF_OCR", enabled)
        rag_core.write_embedding_index_metadata()
        assert rag_core.persisted_index_matches_embedding_config()
        monkeypatch.setattr(rag_core, "PDF_OCR", not enabled)
        assert not rag_core.persisted_index_matches_embedding_config()


def test_local_web_keeps_filename_when_an_individual_loader_fails(tmp_path, monkeypatch):
    file = tmp_path / "report.pdf"
    file.touch()
    (tmp_path / "readable.txt").write_text("included", encoding="utf-8")

    def failed(path):
        raise ValueError("fixture PDF failure")

    monkeypatch.setattr(rag_core, "SERVER_MODE", False)
    monkeypatch.setattr(rag_core, "get_docs_path", lambda: tmp_path)
    monkeypatch.setattr(rag_core, "PyPDFLoader", failed)
    docs = rag_core.load_documents()
    assert any(doc.page_content == "included" for doc in docs)
    header, = [doc for doc in docs if doc.metadata["source"] == str(file)]
    assert header.metadata["synthetic_source_header"]


def test_load_documents_prunes_redirected_directory_and_skips_linked_file(tmp_path, monkeypatch):
    import stat
    from types import SimpleNamespace

    ordinary = tmp_path / "report.txt"
    ordinary.write_text("included", encoding="utf-8")
    redirected = tmp_path / "linked"
    redirected.mkdir()
    (redirected / "report.txt").write_text("excluded", encoding="utf-8")
    alias = tmp_path / "alias.txt"
    alias.write_text("excluded", encoding="utf-8")
    original = Path.lstat

    def metadata(path):
        if path == redirected:
            return SimpleNamespace(st_mode=stat.S_IFDIR, st_file_attributes=0x400)
        if path == alias:
            return SimpleNamespace(st_mode=stat.S_IFLNK)
        return original(path)

    monkeypatch.setattr(rag_core, "get_docs_path", lambda: tmp_path)
    monkeypatch.setattr(rag_core, "SERVER_MODE", True)
    monkeypatch.setattr(Path, "lstat", metadata)
    docs = rag_core.load_documents()
    assert {doc.metadata["source"] for doc in docs} == {str(ordinary)}
    assert any(doc.page_content == "included" for doc in docs)


@pytest.mark.parametrize("server_mode", [False, True])
def test_corpus_scan_checks_nested_folders_even_when_their_name_looks_like_a_file(
        tmp_path, monkeypatch, server_mode):
    root = tmp_path / "corpus"
    nested = root / "draft.pdf" / "appendices"
    nested.mkdir(parents=True)
    (nested / "notes.TXT").write_text("Nested section", encoding="utf-8")
    (root / "overview.md").write_text("Summary", encoding="utf-8")
    (root / "unrelated.bin").write_bytes(b"ignored")
    monkeypatch.setattr(rag_core, "get_docs_path", lambda: root)
    monkeypatch.setattr(rag_core, "SERVER_MODE", server_mode)
    docs = rag_core.load_documents()
    assert [doc.page_content for doc in docs if not doc.metadata.get("synthetic_source_header")] == [
        "Nested section", "Summary"]
    assert sum(bool(doc.metadata.get("synthetic_source_header")) for doc in docs) == 2


def test_parenthetical_place_and_scan_year_do_not_invent_publication_details():
    header = rag_core.build_source_header_document(Path("Парус (Архангельск, скан 2021).pdf"))
    assert "Архангельск, скан 2021" in header.page_content
    assert "Автор" not in header.page_content and "Год издания" not in header.page_content
    assert "filename metadata" in rag_core.build_llm_context_from_docs([header])


def test_legacy_names_remain_in_separate_source_blocks():
    page = FakeDoc("Корней Чуковский\nАйболит\nДобрый доктор Айболит!", "Айболит.txt")
    header = FakeDoc("Автор или редактор: О.В. Творогов.", "Сборник.pdf")
    header.metadata["synthetic_source_header"] = True
    context = rag_core.build_llm_context_from_docs([header, page])
    assert "[source: Сборник.pdf | filename metadata]\nАвтор или редактор: О.В. Творогов." in context
    assert "\n---\n[source: Айболит.txt | page 1]\nКорней Чуковский\nАйболит" in context


def test_lexical_scan_distinguishes_rows_after_a_shared_header(monkeypatch):
    header = "Standard terms for all deliveries to regional offices. " * 4
    first = FakeDoc(header + "The morning consignment goes to Lisbon.", "delivery.txt", page=None)
    second = FakeDoc(header + "The evening consignment goes to Tallinn.", "delivery.txt", page=None)
    store = FakeVectorDb({"first": first, "second": second}, [])
    monkeypatch.setattr(rag_core, "_doc_feature_cache", {})
    for query, expected in [("Tallinn", second), ("Lisbon", first), ("Tallinn", second)]:
        docs, rows = rag_core.retrieve_relevant_docs_with_debug(store, query, 1)
        assert docs == [expected]
        assert rows[0]["content_overlap"] == 1


@pytest.mark.parametrize("limit", [0, 2, 10, -1])
def test_lexical_scan_reads_only_the_requested_rows(monkeypatch, limit):
    seen = []

    class ObservedDocuments(dict):
        def items(self):
            for key, doc in super().items():
                seen.append(key)
                yield key, doc

    documents = ObservedDocuments({str(i): FakeDoc(str(i), "notes.txt") for i in range(5)})
    store = FakeVectorDb(documents, [])
    monkeypatch.setattr(rag_core, "DOC_SCAN_LIMIT", limit)
    assert rag_core.iter_store_documents(store) == list(dict.items(documents))[:limit]
    assert seen == (list(documents)[:limit] if limit >= 0 else list(documents))


@pytest.mark.parametrize("limit", [0, 2, 10, -1])
def test_lexical_scan_counts_successful_lookups_only(monkeypatch, limit):
    seen = []
    documents = {key: FakeDoc(key, "notes.txt") for key in ("first", "second", "third")}

    class LookupStore:
        def search(self, key):
            seen.append(key)
            if key == "missing":
                raise KeyError(key)
            return documents.get(key)

    keys = [None, "first", "missing", "empty", "second", "third"]
    store = FakeVectorDb({}, [])
    store.docstore = LookupStore()
    store.index_to_docstore_id = dict(enumerate(keys))
    monkeypatch.setattr(rag_core, "DOC_SCAN_LIMIT", limit)
    assert rag_core.iter_store_documents(store) == list(documents.items())[:limit]
    assert seen == {0: [], 2: keys[1:-1]}.get(limit, keys[1:])


@pytest.mark.parametrize("limit", [0, 1, 12000])
def test_vector_candidate_keeps_matching_features_beyond_lexical_scan(monkeypatch, limit):
    first = FakeDoc("The vault contains supplies for the team.", "inventory.txt")
    filler = FakeDoc("Other equipment is listed separately.", "notes.txt")
    target = FakeDoc("The Cedar vault holds the emergency copies.", "Cedar vault.pdf")
    outside = FakeDoc("Cedar vault emergency copies", "Cedar vault emergency copies.pdf")
    documents = {"first": first, **{str(i): filler for i in range(1, limit)}}
    documents.update(target=target, outside=outside)
    store = FakeVectorDb(documents, [(target, 0.21), (first, 0.31), (target, 0.02)])
    monkeypatch.setattr(rag_core, "_doc_feature_cache", {})
    question = 'Where are the emergency copies in the "Cedar vault"?'
    monkeypatch.setattr(rag_core, "DOC_SCAN_LIMIT", len(documents) - 1)
    expected, debug = rag_core.retrieve_relevant_docs_with_debug(store, question, 2)
    assert expected == [target]
    assert debug[0]["quoted_source_hits"] == debug[0]["quoted_content_hits"] == 1
    assert debug[0]["exact_source_title_match"] and debug[0]["content_overlap"] >= 3
    assert debug[0]["vector_bonus"] == 1.96 and debug[0]["quality"] > 0

    monkeypatch.setattr(rag_core, "_doc_feature_cache", {})
    monkeypatch.setattr(rag_core, "DOC_SCAN_LIMIT", limit)
    docs, rows = rag_core.retrieve_relevant_docs_with_debug(store, question, 2)
    assert docs == expected and rows == debug
    assert rag_core._document_cache_key(outside) not in rag_core._doc_feature_cache


@pytest.mark.parametrize("limit", [0, 1, 12000, -1])
def test_query_retains_only_the_lexical_window_without_reducing_vector_k(tmp_path, monkeypatch, limit):
    source = str(tmp_path / "report.txt")
    filler = FakeDoc("Report about archive deliveries.", source, page=None)
    target = FakeDoc("The courier must deliver the report by Friday.", source, page=None)
    blocked = FakeDoc("PRIVATE Friday", "../outside.txt", page=None)
    documents = {"blocked": blocked, **{str(i): filler for i in range(12000)}, "target": target}
    store = FakeVectorDb(documents, [(blocked, 0.01), (target, 0.05)])
    store._localrag_revision = "idx_fixture"
    views, requests, prompts = [], [], []
    original_view = rag_core.CorpusStore
    search = store.similarity_search_with_score

    def observe(*args, **kwargs):
        view = original_view(*args, **kwargs)
        views.append(view)
        return view

    def query(question, k):
        requests.append(k)
        return search(question, k)

    def answer(context, *args, **kwargs):
        prompts.append(context)
        return "Friday"

    monkeypatch.setattr(rag_core, "DOC_SCAN_LIMIT", limit)
    monkeypatch.setattr(rag_core, "MIN_VECTOR_CANDIDATES", 40)
    monkeypatch.setattr(rag_core, "MAX_VECTOR_CANDIDATES", 120)
    monkeypatch.setattr(rag_core, "_current_docs_path", tmp_path)
    monkeypatch.setattr(rag_core, "_doc_feature_cache", {})
    monkeypatch.setattr(rag_core, "vectordb", store)
    monkeypatch.setattr(rag_core, "needs_reindex", False)
    monkeypatch.setattr(rag_core, "CorpusStore", observe)
    monkeypatch.setattr(store, "similarity_search_with_score", query)
    monkeypatch.setattr(rag_core, "ollama_chat", answer)
    result = rag_core.rag_query_result("Friday", "fixture", 8, capture_evidence=True)
    assert requests == [48] and len(prompts) == 1
    assert "PRIVATE" not in prompts[0] and target.page_content in prompts[0]
    assert result.sources[0].excerpt == target.page_content
    assert result._query_evidence.status == "captured"
    assert result._query_evidence.effective_top_k == 8
    view, = views
    retained = 12001 if limit < 0 else limit
    assert len(view.docstore._dict) == len(view.index_to_docstore_id) == retained
    assert list(view.docstore._dict) == list(documents)[1:1 + retained]


def test_query_releases_corpus_view_before_asking_provider(tmp_path, monkeypatch):
    import gc
    import weakref

    doc = FakeDoc("Report due on Friday.", str(tmp_path / "report.txt"), page=None)
    store = FakeVectorDb({"first": doc}, [(doc, 0.1)])
    original_view = rag_core.CorpusStore
    views = []

    def observe(*args, **kwargs):
        view = original_view(*args, **kwargs)
        views.append(weakref.ref(view))
        return view

    def answer(context, *args, **kwargs):
        gc.collect()
        assert len(views) == 1 and views[0]() is None
        assert doc.page_content in context
        return "Friday"

    monkeypatch.setattr(rag_core, "_current_docs_path", tmp_path)
    monkeypatch.setattr(rag_core, "_doc_feature_cache", {})
    monkeypatch.setattr(rag_core, "vectordb", store)
    monkeypatch.setattr(rag_core, "CorpusStore", observe)
    monkeypatch.setattr(rag_core, "ollama_chat", answer)
    result = rag_core.rag_query_result("Friday", "fixture", 1)
    assert result.sources[0].excerpt == doc.page_content


def test_vector_candidate_quality_filters_noise_without_a_word_match(monkeypatch):
    first = FakeDoc("Emergency procedures include a training session.", "instructions.txt")
    target = FakeDoc("Store duplicate files in the secure cabinet every night.", "schedule.txt")
    noise = FakeDoc("!! 0 ? 1 4 #", "scan.pdf")
    store = FakeVectorDb({"first": first, "target": target, "noise": noise}, [(noise, 0.01), (target, 0.1)])
    monkeypatch.setattr(rag_core, "DOC_SCAN_LIMIT", 1)
    docs, rows = rag_core.retrieve_relevant_docs_with_debug(store, "Emergency backups", 3)
    assert docs == [first, target]
    assert rows[1]["content_overlap"] == rows[1]["source_overlap"] == 0
    assert rows[1]["quality"] == round(rag_core.compute_text_quality_score(target.page_content), 3)
    assert rows[1]["quality"] >= 0.45 > rag_core.compute_text_quality_score(noise.page_content)


def test_vector_candidate_search_failure_keeps_lexical_limit(monkeypatch):
    first = FakeDoc("Emergency procedures include a training session.", "instructions.txt")
    outside = FakeDoc("Emergency backups require a vault.", "Emergency backups.txt")
    store = FakeVectorDb({"first": first, "outside": outside}, [])

    def failed_search(question, k):
        raise RuntimeError("unavailable")

    monkeypatch.setattr(store, "similarity_search_with_score", failed_search)
    monkeypatch.setattr(rag_core, "DOC_SCAN_LIMIT", 1)
    assert rag_core.retrieve_relevant_docs(store, "Emergency backups", 2) == [first]
    monkeypatch.setattr(rag_core, "DOC_SCAN_LIMIT", 0)
    assert rag_core.retrieve_relevant_docs_with_debug(store, "Emergency backups", 2) == ([], [])


def test_query_stopwords_apply_before_russian_endings_are_removed():
    question = "Какая, какие, КОГДА, почему? Когда отправят груз?"
    for extract in (rag_core.extract_query_terms, rag_core.extract_source_match_terms,
                    rag_core.extract_source_focus_terms):
        assert extract(question) == ["отправят", "груз"]
        assert extract("никогда почему почем") == ["никогд", "почем"]
    # Generic book labels still carry information in the text, but cannot select a title.
    labels = "Глава книги, пособие учителя средней школы"
    assert "книг" in rag_core.extract_query_terms(labels)
    for extract in (rag_core.extract_source_match_terms, rag_core.extract_source_focus_terms):
        assert extract(labels) == []
        assert extract("Автору учебника Маяк") == ["маяк"]


def test_query_stopwords_keep_the_original_term_limits_and_order(monkeypatch):
    question = "WHO по US 2 API 10 API Вега 1982 US"
    monkeypatch.setattr(rag_core, "MIN_LEXICAL_TERM_LEN", 2)
    assert rag_core.extract_query_terms(question) == ["us", "api", "10", "вега", "1982"]
    assert rag_core.extract_source_match_terms(question) == ["api", "вега", "1982"]
    assert rag_core.extract_source_focus_terms(question) == ["10", "вега", "1982"]
    monkeypatch.setattr(rag_core, "MIN_LEXICAL_TERM_LEN", 4)
    assert rag_core.extract_query_terms(question) == ["вега", "1982"]
    assert rag_core.extract_source_focus_terms(question) == ["10", "вега", "1982"]


@pytest.mark.parametrize("scan", [0, 12000])
def test_query_stopwords_cannot_select_an_unrelated_title(monkeypatch, scan):
    schedule = FakeDoc("Груз отправят в пятницу утром.", "График.txt", page=None)
    story = FakeDoc("Сады цветут в мае.", "Когда цветут сады.txt", page=None)
    store = FakeVectorDb({"story": story, "schedule": schedule}, [(story, 0.1), (schedule, 0.2)])
    monkeypatch.setattr(rag_core, "DOC_SCAN_LIMIT", scan)
    docs, rows = rag_core.retrieve_relevant_docs_with_debug(store, "Когда отправят груз?", 1)
    assert [doc.metadata["source"] for doc in docs] == ["График.txt"]
    assert rows[0]["content_overlap"] == 2
    assert rows[0]["source_overlap"] == rows[0]["source_focus_overlap"] == 0
    quoted, debug = rag_core.retrieve_relevant_docs_with_debug(store, "Кто автор «Когда цветут сады»?", 1)
    assert quoted == [story] and debug[0]["exact_source_title_match"]


def test_named_source_ranks_its_text_before_filename_metadata():
    source = "Порт Вега.txt"
    header = rag_core.build_source_header_document(Path(source))
    intro = FakeDoc("По рабочим дням порт открыт для посетителей.", source, page=None)
    trip = FakeDoc("Катер уходит в 19:45.", source, page=None)
    other = FakeDoc("Катер уходит в полдень.", "Соседний причал.txt", page=None)
    question = "Когда уходит катер по расписанию «Порт Вега»?"
    store = FakeVectorDb({"header": header, "intro": intro, "trip": trip, "other": other},
                         [(other, 0.01), (header, 0.05)])
    docs, rows = rag_core.retrieve_relevant_docs_with_debug(store, question, 1)
    assert [doc.page_content for doc in docs] == [trip.page_content]
    assert rows[0]["exact_source_title_match"] and rows[0]["content_overlap"] == 2
    assert rows[0]["quoted_content_hits"] == 0
    docs, rows = rag_core.retrieve_relevant_docs_with_debug(store, question, 3)
    assert docs == [trip, intro, header]
    assert rows[-1]["quoted_source_hits"] == 1
    assert rows[-1]["quoted_content_hits"] == rows[-1]["content_overlap"] == 0


@pytest.mark.parametrize("scan", [0, 12000])
@pytest.mark.parametrize(("title", "question", "answer"), [
    ("Порт Вега", "Когда уходит катер по расписанию «Порт Вега»?", "Катер уходит в 19:45."),
    ("East Harbor", 'Delivery in "East Harbor"?', "Delivery by Friday."),
], ids=["ru", "en"])
def test_named_source_prefers_question_words_to_a_repeated_title(monkeypatch, scan, title, question, answer):
    source = title + ".txt"
    opening = FakeDoc(title + "\nContacts and office hours.", source, page=None)
    passage = FakeDoc(answer, source, page=None)
    header = rag_core.build_source_header_document(Path(source))
    documents = [header, opening, passage]
    vectors = [(doc, i / 10) for i, doc in enumerate(documents)] if not scan else []
    store = FakeVectorDb(dict(enumerate(documents)), vectors)
    monkeypatch.setattr(rag_core, "DOC_SCAN_LIMIT", scan)
    best, = rag_core.retrieve_relevant_docs(store, question, 1)
    assert best.page_content == answer
    docs, rows = rag_core.retrieve_relevant_docs_with_debug(store, question, 3)
    assert docs == [passage, opening, header]
    assert [row["quoted_content_hits"] for row in rows] == [0, 1, 0]


def test_quoted_service_name_matches_whole_words_in_passages():
    source = "East Harbor.txt"
    other = FakeDoc("Overnight service departs at 23:10.", source)
    trip = FakeDoc("Night service — 21:30.", source)
    store = FakeVectorDb({"other": other, "trip": trip}, [(other, 0.01), (trip, 0.2)])
    question = 'When does "night service" depart from "East Harbor"?'
    docs, rows = rag_core.retrieve_relevant_docs_with_debug(store, question, 2)
    assert docs == [trip, other]
    assert [row["quoted_content_hits"] for row in rows] == [1, 0]


def test_short_quoted_names_do_not_fill_spare_slots_with_unrelated_passages():
    preface = FakeDoc("General information for passengers at the station.", "Расписание.pdf")
    pier = FakeDoc("Теплоход «Орион» отходит от причала 41.", "Расписание.pdf", page=1)
    club = FakeDoc("Встреча клуба «Маяк» состоится в зале «Клён».", "Объявление.txt", page=None)
    docs = [preface, pier, club]
    store = FakeVectorDb(dict(enumerate(docs)), [(doc, i / 10) for i, doc in enumerate(docs)])
    for question, match in (("В каком зале пройдёт встреча клуба «Маяк»?", club),
                            ("От какого причала отходит теплоход «Орион»?", pier)):
        found, debug = rag_core.retrieve_relevant_docs_with_debug(store, question, 2)
        assert found == [match]
        assert debug[0]["quoted_content_hits"] == 1


def test_partial_filename_cannot_displace_a_quoted_passage():
    other = FakeDoc("Hotel accommodation in town.", "Overnight service.txt")
    trip = FakeDoc("Night service — 21:30.", "Departures.txt")
    store = FakeVectorDb({"other": other, "trip": trip}, [(other, 0.01), (trip, 0.2)])
    assert rag_core.retrieve_relevant_docs(store, 'When does "night service" depart?', 1) == [trip]


@pytest.mark.parametrize("scan", [0, 12000])
def test_quoted_event_beats_incidental_filename_unless_file_is_named(monkeypatch, scan):
    other = FakeDoc("Registration for Polar Star ends May 10.", "Registration.txt")
    intro = FakeDoc("Registration dates for spring events.", "Announcements.txt")
    event = FakeDoc("Registration for Northern Lights ends April 17.", "Announcements.txt")
    documents = [other, intro, event]
    vectors = [(doc, i / 10) for i, doc in enumerate(documents)] if not scan else []
    store = FakeVectorDb(dict(enumerate(documents)), vectors)
    monkeypatch.setattr(rag_core, "DOC_SCAN_LIMIT", scan)
    question = 'When does registration for "Northern Lights" end?'
    assert rag_core.retrieve_relevant_docs(store, question, 2) == [event, intro]
    assert rag_core.retrieve_relevant_docs(store, question + ' Use "Registration.txt".', 1) == [other]


@pytest.mark.parametrize("scan", [0, 12000])
def test_compare_quoted_services_skips_a_repeat_in_the_same_timetable(monkeypatch, scan):
    source = "Departures.txt"
    north = FakeDoc("Northern Lights departure at 09:00.", source)
    repeat = FakeDoc("Northern Lights departure on platform 3.", source)
    south = FakeDoc("Polar Star leaves at 10:30.", source)
    docs = [north, repeat, south]
    vectors = [(doc, i / 10) for i, doc in enumerate(docs)] if not scan else []
    store = FakeVectorDb(dict(enumerate(docs)), vectors)
    monkeypatch.setattr(rag_core, "DOC_SCAN_LIMIT", scan)
    question = 'Compare "Northern Lights" and "Polar Star" departure.'
    assert rag_core.retrieve_relevant_docs(store, question, 2) == [north, south]
    assert rag_core.retrieve_relevant_docs(store, question, 1) == [north]
    assert rag_core.retrieve_relevant_docs(store, 'When is "Northern Lights" departure?', 2) == [north, repeat]


@pytest.mark.parametrize("scan", [0, 12000])
def test_quoted_file_and_event_select_the_right_notice_when_an_archive_has_the_event_title(monkeypatch, scan):
    source = "meetings/News.txt"
    archive = FakeDoc("Registration ended in May last year.", "archive/Northern Lights.txt")
    other = FakeDoc("Registration for Spring Festival ends May 10.", source)
    notice = FakeDoc("Northern Lights — April 17 at 16:40.", source)
    docs = [archive, other, notice]
    vectors = [(doc, i / 10) for i, doc in enumerate(docs)] if not scan else []
    store = FakeVectorDb(dict(enumerate(docs)), vectors)
    monkeypatch.setattr(rag_core, "DOC_SCAN_LIMIT", scan)
    question = 'When does registration for "Northern Lights" end according to "News.txt"?'
    assert rag_core.retrieve_relevant_docs(store, question, 1) == [notice]
    assert rag_core.retrieve_relevant_docs(store, question, 2) == [notice, archive]
    compare = 'Compare "meetings/News.txt" with "archive/Northern Lights.txt" for "Northern Lights".'
    assert set(rag_core.retrieve_relevant_docs(store, compare, 2)) == {notice, archive}


def test_quoted_chinese_phrase_inside_running_text():
    trip = FakeDoc("本站夜间快速列车于晚上九点出发。", "timetable.txt")
    store = FakeVectorDb({"trip": trip}, [])
    docs, rows = rag_core.retrieve_relevant_docs_with_debug(store, '"夜间快速列车"什么时候出发？', 1)
    assert docs == [trip] and rows[0]["quoted_content_hits"] == 1


def test_named_source_keeps_explicit_body_quotes_and_title_only_searches():
    source = "East Harbor.txt"
    intro = FakeDoc("Boarding times and ticket prices.", source, page=None)
    cover = FakeDoc("East Harbor", source, page=None)
    passage = FakeDoc("Night service runs until midnight.", source, page=None)
    store = FakeVectorDb({"intro": intro, "cover": cover, "passage": passage},
                         [(intro, 0.01), (cover, 0.1), (passage, 0.2)])
    assert rag_core.retrieve_relevant_docs(store, '"East Harbor"', 1) == [cover]
    question = 'Boarding times and ticket prices for "night service" at "East Harbor"?'
    assert rag_core.retrieve_relevant_docs(store, question, 1) == [passage]


@pytest.mark.parametrize("second_title", ["Hill Station", "Harbor"])
def test_each_named_source_uses_its_reserved_place_for_a_matching_passage(second_title):
    north = FakeDoc("Delivery by Monday.", "East Harbor.txt", page=None)
    south = FakeDoc("Delivery by Friday.", second_title + ".txt", page=None)
    # Each cover mentions both files in the series.
    cover = "East Harbor / " + second_title
    documents = [FakeDoc(cover, "East Harbor.txt", page=None),
                 FakeDoc(cover, second_title + ".txt", page=None), north, south]
    store = FakeVectorDb(dict(enumerate(documents)), [(doc, i / 10) for i, doc in enumerate(documents)])
    question = f'Compare delivery in "East Harbor" and "{second_title}".'
    docs = rag_core.retrieve_relevant_docs(store, question, 2)
    assert {doc.page_content for doc in docs} == {north.page_content, south.page_content}


@pytest.mark.parametrize("scan", [0, 12000])
def test_named_source_groups_paths_without_merging_equal_filenames(tmp_path, monkeypatch, scan):
    header = rag_core.build_source_header_document(tmp_path / "north" / "report.txt")
    north = FakeDoc("Delivery by Friday.", "north/report.txt", page=None)
    south = FakeDoc("Delivery by Monday.", "south/report.txt", page=None)
    store = FakeVectorDb({"south": south, "header": header, "north": north},
                         [(header, 0.01), (south, 0.75), (north, 1.0)])
    monkeypatch.setattr(rag_core, "DOC_SCAN_LIMIT", scan)
    view = rag_core.CorpusStore(store, tmp_path, lexical_limit=scan)
    small = rag_core.retrieve_relevant_docs(view, 'When is it due per "report"?', 2)
    assert small == [north, south]
    docs = rag_core.retrieve_relevant_docs(view, 'When is it due per "report"?', 3)
    assert docs == [north, header, south]
    assert north.metadata["source"] == "north/report.txt"
    assert header.metadata["source"] == str(tmp_path / "north" / "report.txt")


@pytest.mark.parametrize("scan", [0, 12000])
@pytest.mark.parametrize("second_title", ["Южный склад", "Пристань"])
def test_two_quoted_titles_keep_a_passage_each_before_extra_chunks(monkeypatch, scan, second_title):
    first = "Северный склад.txt"
    second = second_title + ".txt"
    header = rag_core.build_source_header_document(Path(first))
    delivery = FakeDoc("Груз отправят в пятницу.", first, page=None)
    contact = FakeDoc("Диспетчер принимает звонки до обеда.", first, page=None)
    other = FakeDoc("Отправка по понедельникам.", second, page=None)
    documents = [header, delivery, contact, other]
    vectors = [(doc, i / 10) for i, doc in enumerate(documents)] if not scan else []
    store = FakeVectorDb(dict(enumerate(documents)), vectors)
    monkeypatch.setattr(rag_core, "DOC_SCAN_LIMIT", scan)
    question = f"Когда отправят груз по графикам «Северный склад» и «{second_title}»?"
    assert rag_core.retrieve_relevant_docs(store, question, 1) == [delivery]
    docs, rows = rag_core.retrieve_relevant_docs_with_debug(store, question, 2)
    assert docs == [delivery, other]
    assert all(row["exact_source_title_match"] for row in rows)
    assert rag_core.retrieve_relevant_docs(store, question, 3) == [delivery, contact, other]


def test_distinct_quoted_titles_take_priority_over_another_copy_of_one_title():
    current = FakeDoc("Delivery is on Friday.", "current/Mountain depot.txt", page=None)
    other = FakeDoc("Loading starts later.", "archive/Mountain depot.txt", page=None)
    harbor = FakeDoc("Departure on Monday.", "Harbor.txt", page=None)
    store = FakeVectorDb({"current": current, "other": other, "harbor": harbor},
                         [(current, 0.01), (other, 0.1), (harbor, 0.5)])
    question = 'Compare delivery in "Mountain depot" and "Harbor".'
    assert rag_core.retrieve_relevant_docs(store, question, 2) == [current, harbor]
    assert rag_core.retrieve_relevant_docs(store, question, 3) == [current, other, harbor]


def test_quoted_titles_keep_the_requested_edition_and_do_not_mix_similar_words():
    current = FakeDoc("Grain cargo on Monday.", "Mountain depot (2025).txt", page=None)
    extra = FakeDoc("Vehicles on Thursday.", "Mountain depot (2025).txt", page=None)
    old = FakeDoc("Closed for repairs.", "Mountain depot (2024).txt", page=None)
    harbor = FakeDoc("Boarding on Friday.", "Harbor (2025).txt", page=None)
    unrelated = FakeDoc("Other service.", "Harborside (2025).txt", page=None)
    docs = [old, unrelated, current, extra, harbor]
    store = FakeVectorDb(dict(enumerate(docs)), [(old, 0.01), (unrelated, 0.1)])
    question = 'Compare grain cargo in "Mountain depot" and "Harbor" in 2025.'
    assert rag_core.retrieve_relevant_docs(store, question, 2) == [current, harbor]
    assert rag_core.retrieve_relevant_docs(store, question, 5) == [current, extra, harbor]
    assert rag_core.retrieve_relevant_docs(store, 'Grain cargo in "Mountain depot" in 2025?', 5) == [current, extra]


def test_nested_title_matches_do_not_hide_the_shorter_quoted_title():
    east = FakeDoc("Ship from the eastern pier.", "East Harbor.txt", page=None)
    note = FakeDoc("When the port opens.", "East Harbor.txt", page=None)
    west = FakeDoc("Ships leave at dusk.", "Harbor.txt", page=None)
    store = FakeVectorDb({"east": east, "note": note, "west": west}, [(east, 0.01)])
    question = 'Compare shipping in "Harbor" and "East Harbor".'
    assert rag_core.retrieve_relevant_docs(store, question, 2) == [east, west]


def test_named_source_header_does_not_get_a_pdf_page_bonus():
    source = "Порт Вега.pdf"
    header = rag_core.build_source_header_document(Path(source))
    page = FakeDoc("Судно уходит в полдень.", source, page=0)
    assert not rag_core.get_document_features(header)["is_early_pdf_chunk"]
    assert rag_core.get_document_features(page)["is_early_pdf_chunk"]


def test_filename_label_is_not_a_text_hit_on_an_ordinary_question():
    passage = FakeDoc("Копия хранится в архиве.", "Порядок.txt", page=None)
    header = rag_core.build_source_header_document(Path("Контакты.txt"))
    store = FakeVectorDb({"header": header, "body": passage}, [(header, 0.1), (passage, 0.5)])
    docs, rows = rag_core.retrieve_relevant_docs_with_debug(store, "Где хранится файл?", 2)
    assert docs == [passage, header]
    assert [row["content_overlap"] for row in rows] == [1, 0]
    assert rows[0]["score"] > rows[1]["score"]
    # When no vector matched, the label alone must not add another lexical candidate.
    lexical_only = FakeVectorDb(store.docstore._dict, [])
    assert rag_core.retrieve_relevant_docs(lexical_only, "Где хранится файл?", 2) == [passage]


def test_named_source_with_only_metadata_does_not_invent_a_passage(monkeypatch):
    header = rag_core.build_source_header_document(Path("Порт Вега.txt"))
    text = FakeDoc("Катер уходит в 19:45.", "Порт Вега.txt", page=None)
    store = FakeVectorDb({"header": header, "text": text}, [(header, 0.1)])
    monkeypatch.setattr(rag_core, "DOC_SCAN_LIMIT", 0)
    result = rag_core.retrieve_relevant_docs(store, "Расписание «Порт Вега»", 1)
    assert result == [header]
    assert "filename metadata" in rag_core.build_llm_context_from_docs(result)


def test_retrieve_relevant_docs_prefers_source_and_keyword_matches():
    good_doc = FakeDoc(
        "Айболит получил телеграмму: приезжайте, доктор, в Африку скорей.",
        "/hostfs/c/Temp/PDF/Айболит.txt",
    )
    supporting_doc = FakeDoc(
        "Айболит побежал в путь и повторял: Лимпопо, Лимпопо.",
        "/hostfs/c/Temp/PDF/Айболит.txt",
        page=1,
    )
    noisy_doc = FakeDoc(
        "Ах! У Ш Шш Ж sJP jkvJj/ 10",
        "/hostfs/c/Temp/PDF/Букварь.pdf",
        page=3,
    )
    unrelated_doc = FakeDoc(
        "В географии обсуждается Африка, пустыни и климатические пояса.",
        "/hostfs/c/Temp/PDF/География.pdf",
        page=7,
    )
    store = FakeVectorDb(
        {
            "noise": noisy_doc,
            "good": good_doc,
            "support": supporting_doc,
            "geo": unrelated_doc,
        },
        vector_results=[(noisy_doc, 0.20), (unrelated_doc, 0.24)],
    )

    docs = rag_core.retrieve_relevant_docs(store, "Куда поехал Айболит?", 2)
    sources = [doc.metadata["source"] for doc in docs]

    assert sources[0] == "/hostfs/c/Temp/PDF/Айболит.txt"
    assert all(source == "/hostfs/c/Temp/PDF/Айболит.txt" for source in sources)


def test_retrieve_relevant_docs_prefers_quoted_source_titles():
    algebra_doc = FakeDoc(
        "Пределы и производные рассматриваются в старших классах.",
        "/hostfs/c/Temp/PDF/Алгебра и начала анализа. 10 -11 класс. (А.Н. Колмогоров. 1990 год).pdf",
        page=3,
    )
    russian_doc = FakeDoc(
        "УЧЕБНИК ДЛЯ 1-го КЛАССА",
        "/hostfs/c/Temp/PDF/Русский язык. Учебник для первого класса. Цветной. (М.Л. Закожурникова. 1965 год).pdf",
        page=0,
    )
    store = FakeVectorDb(
        {"ru": russian_doc, "alg": algebra_doc},
        vector_results=[(russian_doc, 0.20)],
    )

    docs = rag_core.retrieve_relevant_docs(
        store,
        "Для какого класса предназначен учебник «Алгебра и начала анализа»?",
        1,
    )

    assert docs[0].metadata["source"].endswith("Алгебра и начала анализа. 10 -11 класс. (А.Н. Колмогоров. 1990 год).pdf")


def test_retrieve_relevant_docs_prefers_exact_named_source_over_content_mentions():
    drawing_doc = FakeDoc(
        "Textbook for universities. Author: Tikhonov.",
        "/hostfs/c/Temp/PDF/Drawing. Textbook for universities (Tikhonov 1983).pdf",
        page=0,
    )
    literature_doc = FakeDoc(
        "The author discusses the drawing of a phrase and the rhythm of speech.",
        "/hostfs/c/Temp/PDF/Literature. Teacher guide (Tvorogov 1981).pdf",
        page=4,
    )
    store = FakeVectorDb(
        {"lit": literature_doc, "draw": drawing_doc},
        vector_results=[(literature_doc, 0.12)],
    )

    docs = rag_core.retrieve_relevant_docs(
        store,
        'Who is the audience of the manual "Drawing" by Tikhonov?',
        2,
    )

    assert docs[0].metadata["source"].endswith("Drawing. Textbook for universities (Tikhonov 1983).pdf")
    assert all("Drawing." in doc.metadata["source"] for doc in docs)


def test_retrieve_relevant_docs_prefers_year_specific_source():
    bukvar_1987 = FakeDoc(
        "БУКВАРЬ\n1 КЛАСС\n1987",
        "/hostfs/c/Temp/PDF/Букварь. 1 класс. (1987 год).pdf",
        page=0,
    )
    bukvar_1959 = FakeDoc(
        "БУКВАРЬ\n1959",
        "/hostfs/c/Temp/PDF/Букварь. 1 класс. (1959 год).pdf",
        page=0,
    )
    arithmetic_1959 = FakeDoc(
        "АРИФМЕТИКА\n1959",
        "/hostfs/c/Temp/PDF/Арифметика. Учебник для первого класса начальной школы. Цветной (А.С. Пчёлко. 1959 год).pdf",
        page=0,
    )
    store = FakeVectorDb(
        {"arith": arithmetic_1959, "b59": bukvar_1959, "b87": bukvar_1987},
        vector_results=[(arithmetic_1959, 0.08), (bukvar_1959, 0.12)],
    )

    docs = rag_core.retrieve_relevant_docs(store, "Для какого класса букварь 1987 года?", 1)

    assert docs[0].metadata["source"].endswith("Букварь. 1 класс. (1987 год).pdf")


def test_retrieve_relevant_docs_prefers_part_specific_source():
    part_one = FakeDoc(
        "Русский язык в картинках. Часть I.",
        "/hostfs/c/Temp/PDF/Русский язык в картинках. Часть I. (И.В. Баранников. 1982 год).pdf",
        page=0,
    )
    plain_russian = FakeDoc(
        "Русский язык. Учебник для первого класса.",
        "/hostfs/c/Temp/PDF/Русский язык. Учебник для первого класса. Цветной. (М.Л. Закожурникова. 1965 год).pdf",
        page=0,
    )
    history_part = FakeDoc(
        "История СССР. Часть 3.",
        "/hostfs/c/Temp/PDF/История СССР. Часть 3. 10 класс. (А.М. Пенкратова. 1952 год).pdf",
        page=0,
    )
    store = FakeVectorDb(
        {"ru": plain_russian, "part1": part_one, "history": history_part},
        vector_results=[(plain_russian, 0.10), (history_part, 0.14)],
    )

    docs = rag_core.retrieve_relevant_docs(
        store,
        "Какая часть указана у книги «Русский язык в картинках»?",
        1,
    )

    assert docs[0].metadata["source"].endswith(
        "Русский язык в картинках. Часть I. (И.В. Баранников. 1982 год).pdf"
    )


def test_retrieve_relevant_docs_prefers_class_specific_materials():
    didactic = FakeDoc(
        "Дидактические материалы по математике для 5 класса средней школы.",
        "/hostfs/c/Temp/PDF/Дидактические материалы по математике для 5 класса средней школы. (А.С. Чесноков. 1990 год).pdf",
        page=0,
    )
    geography = FakeDoc(
        "География. 8 класс.",
        "/hostfs/c/Temp/PDF/География. 8 класс. ( Н.Н. Баранский. 1933 год).pdf",
        page=0,
    )
    history = FakeDoc(
        "История СССР. Часть 3. 10 класс.",
        "/hostfs/c/Temp/PDF/История СССР. Часть 3. 10 класс. (А.М. Пенкратова. 1952 год).pdf",
        page=0,
    )
    store = FakeVectorDb(
        {"geo": geography, "hist": history, "did": didactic},
        vector_results=[(geography, 0.09), (history, 0.11)],
    )

    docs = rag_core.retrieve_relevant_docs(
        store,
        "Кто автор дидактических материалов по математике для 5 класса?",
        1,
    )

    assert docs[0].metadata["source"].endswith(
        "Дидактические материалы по математике для 5 класса средней школы. (А.С. Чесноков. 1990 год).pdf"
    )


def test_rag_query_uses_hybrid_retrieval_context(monkeypatch):
    good_doc = FakeDoc(
        "Айболит получил телеграмму: приезжайте, доктор, в Африку скорей.",
        "/hostfs/c/Temp/PDF/Айболит.txt",
    )
    noisy_doc = FakeDoc(
        "Ах! У Ш Шш Ж sJP jkvJj/ 10",
        "/hostfs/c/Temp/PDF/Букварь.pdf",
    )
    store = FakeVectorDb(
        {"noise": noisy_doc, "good": good_doc},
        vector_results=[(noisy_doc, 0.20)],
    )

    monkeypatch.setattr(rag_core, "vectordb", store)
    monkeypatch.setattr(rag_core, "needs_reindex", False)

    def fake_ollama_chat(context, question, model_name, role_prompt=None):
        assert "в Африку скорей" in context
        assert "sJP jkvJj" not in context
        assert "[source: Айболит.txt" in context
        return "Айболит поехал в Африку."

    monkeypatch.setattr(rag_core, "ollama_chat", fake_ollama_chat)

    answer, context = rag_core.rag_query(
        "Куда поехал Айболит?",
        "qwen3:8b",
        2,
        role_prompt="Отвечай только на русском языке.",
    )

    assert answer == "Айболит поехал в Африку."
    assert "Африку" in context
    assert "sJP jkvJj" not in context
    assert "Айболит.txt" in context


def test_retrieve_relevant_docs_keeps_strong_source_focus():
    doc_a = FakeDoc(
        "Айболит получил телеграмму от зверей: приезжайте, доктор, в Африку скорей.",
        "/hostfs/c/Temp/PDF/Айболит.txt",
    )
    doc_b = FakeDoc(
        "Айболит побежал помогать детям и зверям.",
        "/hostfs/c/Temp/PDF/Айболит.txt",
        page=1,
    )
    unrelated = FakeDoc(
        "В 1914 году министр Вандервельде прислал телеграмму армии.",
        "/hostfs/c/Temp/PDF/История СССР.pdf",
        page=8,
    )
    store = FakeVectorDb(
        {"a": doc_a, "b": doc_b, "u": unrelated},
        vector_results=[(unrelated, 0.18)],
    )

    docs = rag_core.retrieve_relevant_docs(store, "Кто прислал телеграмму Айболиту?", 5)

    assert len(docs) >= 1
    assert all(doc.metadata["source"] == "/hostfs/c/Temp/PDF/Айболит.txt" for doc in docs)


@pytest.mark.parametrize("question, text, answer", [
    ("Для какого класса книга «Родная речь»?", "КНИГА ДЛЯ ЧТЕНИЯ В I КЛАССЕ НАЧАЛЬНОЙ ШКОЛЫ",
     "Книга предназначена для первого класса. В тексте указано «В I КЛАССЕ»."),
    ("Где, согласно учебнику логики, необходимо правильное мышление?",
     "В труде и в быту, в учебной и общественной работе, в научном трактате и в школьном сочинении "
     "— везде и всегда необходимо правильное мышление.",
     "В труде и в быту, в учебной и общественной работе, в научном трактате и в школьном сочинении."),
    ("О чем глава I в учебнике логики?", "ГЛАВА I\nПРЕДМЕТ И ЗАДАЧИ НАУКИ ЛОГИКИ\nЛогика мышления и наука логики.",
     "Глава I называется «Предмет и задачи науки логики». В ней рассматривается логика мышления."),
    ("Кто автор учебника?", "А.М. Пенкратова\nИстория СССР\nЧасть 3",
     "Написание фамилии на обложке — «А.М. Пенкратова». Авторство не уточнено."),
    ("Кто автор дидактических материалов по математике для 5 класса?",
     "Класс: 5.\nАвтор или редактор: А.С. Чесноков.",
     "Неясно, был ли А.С. Чесноков автором или редактором."),
], ids=["grade-designation", "list", "chapter", "ambiguous-attribution", "role-before-grade"])
def test_query_keeps_complete_answer_without_inventing_context_claims(monkeypatch, question, text, answer):
    doc = FakeDoc(text, "книга.txt")
    store = FakeVectorDb({"one": doc}, [(doc, 0.1)])
    monkeypatch.setattr(rag_core, "vectordb", store)
    monkeypatch.setattr(rag_core, "needs_reindex", False)
    prompts = []

    def generate(model, prompt, **kwargs):
        prompts.append(prompt)
        return answer

    monkeypatch.setattr(rag_core.model_backend, "generate", generate)
    result, _ = rag_core.rag_query(question, "fixture", 1, role_prompt="Отвечай только на русском языке.")
    assert len(prompts) == 1 and text in prompts[0] and question in prompts[0]
    assert result == answer


def test_filename_metadata_does_not_replace_first_pdf_page_for_line_numbers(tmp_path):
    pdf = tmp_path / "Report.pdf"
    first_page = FakeDoc("Heading\nTable\nOffice\nTallinn\nLisbon", str(pdf), page=0)
    header = rag_core.build_source_header_document(pdf)
    split = FakeDoc("Tallinn\nLisbon", str(pdf), page=0)
    split.metadata["start_index"] = first_page.page_content.index("Tallinn")
    rag_core.annotate_document_line_ranges([first_page, header], [split])
    assert (split.metadata["line_start"], split.metadata["line_end"]) == (4, 5)
    assert "[source: Report.pdf | page 1 | lines 4-5]" in rag_core.build_llm_context_from_docs([split])


def test_old_filename_headers_are_distinct_from_real_passages_without_fake_coordinates(tmp_path):
    source = str(tmp_path / "Guideline Report.pdf")
    passage = FakeDoc("Report title", source, page=0)
    header = FakeDoc("Report title", source, page=0)
    header.metadata.update(synthetic_source_header=True, line_start=1, line_end=2)
    store = FakeVectorDb({"passage": passage, "header": header}, [(header, 0.1), (passage, 0.2)])
    docs = rag_core.retrieve_relevant_docs(store, "Report title", 2)
    assert set(docs) == {passage, header}
    for render in (rag_core.build_llm_context_from_docs, rag_core.build_context_preview_from_docs):
        label = render([header]).splitlines()[0]
        assert label.endswith("Guideline Report.pdf | filename metadata]")
        assert render([passage]).splitlines()[0].endswith("Guideline Report.pdf | page 1]")


def test_annotate_document_line_ranges_and_context_preview(tmp_path, monkeypatch):
    mount = tmp_path / "host-root"
    monkeypatch.setattr(rag_core, "HOST_FS_MOUNT", mount)
    monkeypatch.setattr(rag_core, "HOST_FS_ROOT", "C:/")
    source = str(mount / "Temp" / "PDF" / "notes.txt")
    source_doc = FakeDoc(
        "первая строка\nвторая строка\nтретья строка\nчетвертая строка",
        source,
    )
    split_doc = FakeDoc(
        "вторая строка\nтретья строка",
        source,
    )
    split_doc.metadata["start_index"] = len("первая строка\n")

    rag_core.annotate_document_line_ranges([source_doc], [split_doc])
    preview = rag_core.build_context_preview_from_docs([split_doc])

    assert split_doc.metadata["line_start"] == 2
    assert split_doc.metadata["line_end"] == 3
    assert "C:\\Temp\\PDF\\notes.txt" in preview
    assert "lines 2-3" in preview


@pytest.mark.parametrize("endings", [("\n",) * 3, ("\r\n",) * 3, ("\r",) * 3, ("\r\n", "\r", "\n")])
def test_source_lines_follow_text_offsets_across_line_endings(endings):
    first, second, third = endings
    pair = "Первый рейс" + third + "Второй рейс"
    body = "Heading" + first + second + pair + "\nEnd"
    source = FakeDoc(body, "routes.txt", page=None)
    splits = []
    for passage in ("Второй рейс", pair, "Heading"):
        chunk = FakeDoc(passage, "routes.txt", page=None)
        chunk.metadata["start_index"] = body.index(passage)
        splits.append(chunk)
    rag_core.annotate_document_line_ranges([source], splits)
    assert [(s.metadata["line_start"], s.metadata["line_end"]) for s in splits] == [
        (4, 4), (3, 4), (1, 1)]
    assert splits[1].page_content == pair


def test_source_lines_do_not_guess_a_location_for_unmatched_offsets():
    source = FakeDoc("Report\nOffice\nOffice\nEnd", "notes.txt", page=None)
    chunks = []
    for offset in (None, -1, 0, True, 50, source.page_content.rindex("Office")):
        chunk = FakeDoc("Office", "notes.txt", page=None)
        chunk.metadata.update(start_index=offset, line_start=99, line_end=100)
        chunks.append(chunk)
    rag_core.annotate_document_line_ranges([source], chunks)
    assert all(c.metadata.get("line_start") is None and c.metadata.get("line_end") is None
               for c in chunks[:-1])
    assert (chunks[-1].metadata["line_start"], chunks[-1].metadata["line_end"]) == (3, 3)


def test_source_lines_reset_per_page_and_ignore_filename_headers(tmp_path):
    path = tmp_path / "guide.pdf"
    first = FakeDoc("Contents\r\nTallinn", str(path), page=0)
    second = FakeDoc("Trips\r\r\rTallinn", str(path), page=1)
    header = rag_core.build_source_header_document(path)
    chunks = [FakeDoc("Tallinn", str(path), page=i) for i in (0, 1)]
    for chunk, page in zip(chunks, (first, second)):
        chunk.metadata["start_index"] = page.page_content.index("Tallinn")
    rag_core.annotate_document_line_ranges([first, second, header], chunks)
    assert [rag_core._source_location_parts(c.metadata) for c in chunks] == [
        ["page 1", "line 2"], ["page 2", "line 4"]]


def test_retrieve_relevant_docs_with_debug_returns_scores():
    logic_doc = FakeDoc(
        "ГЛАВА I\nПРЕДМЕТ И ЗАДАЧИ НАУКИ ЛОГИКИ",
        "/hostfs/c/Temp/PDF/Логика С.Н. Виноградов. 1954 год) - crop.pdf",
        page=0,
    )
    unrelated_doc = FakeDoc(
        "В учебнике русского языка перечислены предметы в классе.",
        "/hostfs/c/Temp/PDF/Русский язык. Учебник для первого класса.pdf",
        page=10,
    )
    store = FakeVectorDb(
        {"logic": logic_doc, "ru": unrelated_doc},
        vector_results=[(unrelated_doc, 0.12)],
    )

    docs, debug_rows = rag_core.retrieve_relevant_docs_with_debug(
        store,
        "О чем глава I в учебнике логики Виноградова?",
        2,
    )

    assert docs[0].metadata["source"].endswith("Логика С.Н. Виноградов. 1954 год) - crop.pdf")
    assert debug_rows[0]["rank"] == 1
    assert "page 1" in debug_rows[0]["source_label"]
    assert debug_rows[0]["score"] > 0


def test_retrieve_relevant_docs_prefers_matching_edition_year():
    edition_1959 = FakeDoc(
        "Букварь для первого класса. Издание 1959 года.",
        "/hostfs/c/Temp/PDF/Букварь. 1 класс. (1959 год).pdf",
        page=0,
    )
    edition_1987 = FakeDoc(
        "Букварь для первого класса. Издание 1987 года.",
        "/hostfs/c/Temp/PDF/Букварь. 1 класс. (1987 год).pdf",
        page=0,
    )
    store = FakeVectorDb(
        {"old": edition_1959, "new": edition_1987},
        vector_results=[(edition_1959, 0.11)],
    )

    docs = rag_core.retrieve_relevant_docs(
        store,
        "Для какого класса букварь 1987 года?",
        1,
    )

    assert docs[0].metadata["source"].endswith("Букварь. 1 класс. (1987 год).pdf")


def test_retrieve_relevant_docs_prefers_full_materials_title():
    materials_doc = FakeDoc(
        "Дидактические материалы по математике для 5 класса средней школы.",
        "/hostfs/c/Temp/PDF/Дидактические материалы по математике для 5 класса средней школы. (А.С. Чесноков. 1990 год).pdf",
        page=0,
    )
    geography_doc = FakeDoc(
        "Учебник географии для средней школы. 8 класс.",
        "/hostfs/c/Temp/PDF/География. 8 класс. ( Н.Н. Баранский. 1933 год).pdf",
        page=0,
    )
    store = FakeVectorDb(
        {"geo": geography_doc, "math": materials_doc},
        vector_results=[(geography_doc, 0.09)],
    )

    docs = rag_core.retrieve_relevant_docs(
        store,
        "Кто автор дидактических материалов по математике для 5 класса?",
        1,
    )

    assert docs[0].metadata["source"].endswith(
        "Дидактические материалы по математике для 5 класса средней школы. (А.С. Чесноков. 1990 год).pdf"
    )
