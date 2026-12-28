from pathlib import Path
import importlib.util
import json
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


def test_get_default_model_prefers_qwen_14b_when_available():
    model = rag_core.get_default_model(
        ["qwen2.5:7b-instruct", "qwen2.5:14b", "phi3:mini"]
    )
    assert model == "qwen2.5:14b"


def test_get_default_model_prefers_gemma_qat_then_light_gemma():
    models = ["qwen4:35b-a3b", "qwen3.5:9b", "gemma4:12b", "gemma4:e4b-it-qat", "gemma4:12b-it-qat"]
    assert rag_core.get_default_model([]) == "gemma4:12b-it-qat"
    assert rag_core.get_default_model(models) == "gemma4:12b-it-qat"
    assert rag_core.get_default_model(models[:-1]) == "gemma4:e4b-it-qat"
    assert rag_core.get_default_model(models[:1]) == "qwen4:35b-a3b"


def test_get_default_model_keeps_previous_models_available_without_gemma_qat():
    model = rag_core.get_default_model(
        ["qwen4:35b-a3b", "qwen3.8:27b", "phi3:mini", "qwen2.5:14b", "qwen3:8b", "qwen3.5:9b"]
    )
    assert model == "qwen3.5:9b"


def test_build_ollama_generate_payload_disables_thinking_for_qwen3():
    payload = rag_core.build_ollama_generate_payload("qwen3:8b", "Prompt")
    assert payload["model"] == "qwen3:8b"
    assert payload["stream"] is False
    assert payload["think"] is False


def test_build_ollama_generate_payload_disables_thinking_for_new_rag_models():
    for model_name in ("gemma4:12b-it-qat", "gemma4:e4b-it-qat",
                       "qwen4:35b-a3b", "qwen3.8:27b", "qwen3.6:27b", "gemma4:12b",
                       "granite4.2:8b", "registry.ollama.ai/library/Qwen3:8b"):
        payload = rag_core.build_ollama_generate_payload(model_name, "Prompt")
        assert payload["think"] is False


def test_build_ollama_generate_payload_uses_greedy_decoding_without_legacy_think_flag():
    payload = rag_core.build_ollama_generate_payload("phi3:mini", "Prompt")
    assert payload["model"] == "phi3:mini"
    assert payload["stream"] is False
    assert "think" not in payload
    assert payload["options"]["temperature"] == 0


def test_embedding_client_options_apply_retrieval_specific_prompts():
    e5 = rag_core.get_embedding_client_options(
        "intfloat/multilingual-e5-large", "cpu"
    )
    assert e5["encode_kwargs"] == {
        "normalize_embeddings": True,
        "prompt": "passage: ",
    }
    assert e5["query_encode_kwargs"] == {
        "normalize_embeddings": True,
        "prompt": "query: ",
    }

    qwen = rag_core.get_embedding_client_options(
        "Qwen/Qwen3-Embedding-0.6B", "cuda"
    )
    assert qwen["query_encode_kwargs"]["prompt_name"] == "query"
    assert qwen["model_kwargs"]["device"] == "cuda"

    gemma = rag_core.get_embedding_client_options(
        "google/embeddinggemma-300m", "cpu"
    )
    assert gemma["encode_kwargs"]["prompt"] == "title: none | text: "
    assert gemma["query_encode_kwargs"]["prompt"] == "task: search result | query: "


def test_embedding_client_options_enable_gte_remote_code():
    options = rag_core.get_embedding_client_options(
        "Alibaba-NLP/gte-multilingual-base", "cpu"
    )

    assert options["model_kwargs"]["trust_remote_code"] is True
    assert options["encode_kwargs"]["normalize_embeddings"] is True
    assert options["query_encode_kwargs"]["normalize_embeddings"] is True


def test_persisted_index_metadata_tracks_model_and_adapter(monkeypatch, tmp_path):
    monkeypatch.setattr(rag_core, "INDEX_PATH", tmp_path)
    monkeypatch.setattr(rag_core, "INDEX_METADATA_FILE", tmp_path / "index.meta.json")
    monkeypatch.setattr(rag_core, "_current_embed_model_name", "BAAI/bge-m3")

    assert rag_core.persisted_index_matches_embedding_config() is False
    rag_core.write_embedding_index_metadata()
    assert rag_core.persisted_index_matches_embedding_config() is True

    monkeypatch.setattr(
        rag_core, "_current_embed_model_name", "Qwen/Qwen3-Embedding-0.6B"
    )
    assert rag_core.persisted_index_matches_embedding_config() is False


def test_load_persisted_index_rejects_legacy_index_without_metadata(
    monkeypatch, tmp_path
):
    (tmp_path / "index.faiss").write_bytes(b"legacy")
    monkeypatch.setattr(rag_core, "INDEX_PATH", tmp_path)
    monkeypatch.setattr(rag_core, "INDEX_METADATA_FILE", tmp_path / "index.meta.json")
    monkeypatch.setattr(rag_core, "needs_reindex", False)
    monkeypatch.setattr(
        rag_core,
        "get_embeddings",
        lambda: (_ for _ in ()).throw(AssertionError("must not load embeddings")),
    )

    assert rag_core.load_persisted_index() is False
    assert rag_core.needs_reindex is True


@pytest.mark.parametrize("change", ["missing_root", "other_root", "adapter", "array", "null"])
def test_incompatible_index_is_rejected_before_loading_any_backend(tmp_path, monkeypatch, change):
    index = tmp_path / "index"
    index.mkdir()
    (index / "index.faiss").write_bytes(b"fixture only")
    (index / "index.pkl").write_bytes(b"never deserialize")
    meta = index / "index.meta.json"
    monkeypatch.setattr(rag_core, "INDEX_PATH", index)
    monkeypatch.setattr(rag_core, "INDEX_METADATA_FILE", meta)
    monkeypatch.setattr(rag_core, "_current_docs_path", tmp_path / "books")
    monkeypatch.setattr(rag_core, "needs_reindex", False)
    metadata = rag_core.get_embedding_index_metadata()
    if change == "missing_root":
        metadata.pop("docs_root")
    elif change == "other_root":
        metadata["docs_root"] = str(tmp_path / "other")
    elif change == "adapter":
        metadata["embedding_adapter_version"] = "different"
    else:
        metadata = [] if change == "array" else None
    meta.write_text(json.dumps(metadata), encoding="utf-8")
    monkeypatch.setattr(rag_core, "get_embeddings", lambda: pytest.fail("unexpected backend access"))
    assert rag_core.load_persisted_index() is False
    assert rag_core.needs_reindex is True


def test_missing_corpus_does_not_invalidate_previous_snapshot(tmp_path, monkeypatch):
    monkeypatch.setattr(rag_core, "INDEX_PATH", tmp_path)
    meta = tmp_path / "index.meta.json"
    monkeypatch.setattr(rag_core, "INDEX_METADATA_FILE", meta)
    monkeypatch.setattr(rag_core, "_current_docs_path", tmp_path / "offline")
    monkeypatch.setattr(rag_core, "set_index_status", lambda *args, **kwargs: None)
    rag_core.write_embedding_index_metadata("idx_previous")
    before = meta.read_bytes()
    with pytest.raises(FileNotFoundError):
        rag_core.build_vectorstore()
    assert meta.read_bytes() == before


def test_build_answer_prompt_prioritizes_direct_answer_and_language():
    prompt = rag_core.build_answer_prompt(
        context="Айболит поехал в Африку лечить зверей.",
        question="Куда поехал Айболит?",
        answer_lang="ru",
        role_prompt="Отвечай только на русском языке.",
    )

    assert "If the context contains a direct answer, state that answer in the first sentence." in prompt
    assert "Keep the first sentence short and direct." in prompt
    assert "Keep digits and Roman numerals" in prompt
    assert "both numerical and worded labels" in prompt
    assert "copy the short label from the context verbatim when possible" in prompt
    assert "preserve the main items and repeated markers from the context" in prompt
    assert "Use only the provided context" in prompt
    assert "say which detail is missing without guessing" in prompt
    assert "prefer the main destination unless the question explicitly asks for the narrower place." in prompt
    assert "Return the answer only in Russian." in prompt
    assert "Role instructions:\nОтвечай только на русском языке." in prompt
    assert "Question:\nКуда поехал Айболит?" in prompt


@pytest.mark.parametrize("language", ["ru", "en", "nl", "zh", "he"])
def test_missing_detail_is_not_an_invitation_to_guess(language):
    args = dict(context="Departures at noon.", question="How much does a ticket cost?",
                answer_lang=language, role_prompt=rag_core.PROMPT_LANGUAGE_RULES[language])
    for prompt in (rag_core.build_answer_prompt(**args),
                   rag_core.build_repair_prompt(**args, draft_answer="Unknown.")):
        assert "even if the answer is partial" in prompt
        assert "answer no part of the question" in prompt
        assert prompt.index(args["context"]) < prompt.index(rag_core._MISSING_ANSWER[language])


def test_repair_answer_language_uses_non_thinking_payload_for_qwen3(monkeypatch):
    captured = {}

    class FakeResponse:
        status_code = 200
        content = '{"response":"Исправленный ответ","model":"qwen3:8b","done":true}'.encode()

        def raise_for_status(self):
            return None

    def fake_post(url, json, timeout, *, allow_redirects):
        assert allow_redirects is False
        captured["url"] = url
        captured["json"] = json
        captured["timeout"] = timeout
        return FakeResponse()

    monkeypatch.setattr(rag_core.requests, "post", fake_post)

    repaired = rag_core.repair_answer_language(
        context="Контекст",
        question="Вопрос",
        draft_answer="Черновой ответ",
        model_name="qwen3:8b",
        answer_lang="ru",
        role_prompt="Отвечай только на русском языке.",
    )

    assert repaired == "Исправленный ответ"
    assert captured["timeout"] == 300
    assert captured["json"]["model"] == "qwen3:8b"
    assert captured["json"]["stream"] is False
    assert captured["json"]["think"] is False


def test_incomplete_language_repair_preserves_draft(monkeypatch):
    class Incomplete:
        status_code = 200
        content = b'{"response":"Partial text","model":"qwen3:8b","done":false}'

        def raise_for_status(self):
            pass

    monkeypatch.setattr(rag_core.requests, "post", lambda *args, **kwargs: Incomplete())
    assert rag_core.repair_answer_language("context", "question", "draft", "qwen3:8b", "ru") == "draft"


def test_answer_needs_language_repair_flags_mixed_russian_output():
    mixed_answer = (
        "Айболит поехал в Африку. 多次阅读提供的故事文本后，可以明确得出结论。 "
        "Answer: Айболит направлялся к Лимпопо."
    )
    assert rag_core.answer_needs_language_repair(mixed_answer, "ru") is True


@pytest.mark.parametrize("language", ["ru", "zh", "he"])
def test_latin_draft_distinguishes_prose_from_names_and_quotes(language):
    for text in (
        "ISO 9001", "International Business Machines", "Qwen/Qwen3-Embedding-0.6B",
        "https://rag.example.test/status", "2026-12-24", "A. B. Smith",
        "«The report is due Friday.»", '"The report is due Friday."',
        "“The report is due Friday.”", "`the report is due Friday`",
        'See "The report is due Friday."',
    ):
        assert not rag_core.answer_needs_language_repair(text, language), text
    assert rag_core.answer_needs_language_repair("The report is due Friday.", language)
    assert rag_core.answer_needs_language_repair('The author mentioned "Friday".', language)


def test_latin_draft_does_not_force_repair_for_latin_languages():
    assert not rag_core.answer_needs_language_repair("The report is due Friday.", "en")
    assert not rag_core.answer_needs_language_repair("Het verslag moet vrijdag klaar zijn.", "nl")


@pytest.fixture
def language_store(monkeypatch):
    class FakeDoc:
        def __init__(self, page_content):
            self.page_content = page_content

    class FakeVectorDb:
        index_to_docstore_id = {0: "doc-1"}

        def similarity_search(self, question, k):
            return [FakeDoc("Айболит отправился в Африку лечить зверей.")]

    monkeypatch.setattr(rag_core, "vectordb", FakeVectorDb())
    monkeypatch.setattr(rag_core, "needs_reindex", False)


def test_legacy_generation_failure_does_not_start_repair(language_store, monkeypatch):
    prompts = []

    def fail(model, prompt, **kwargs):
        prompts.append(prompt)
        raise RuntimeError("unavailable")

    monkeypatch.setattr(rag_core.model_backend, "generate", fail)
    answer, _ = rag_core.rag_query("Куда поехал Айболит?", "fixture", 1,
                                   role_prompt="Отвечай только на русском языке.")
    assert answer == "[Ollama request error]"
    assert len(prompts) == 1


def test_rag_query_repairs_invalid_russian_answer(language_store, monkeypatch):
    calls = {"repair": 0}

    def fake_ollama_chat(context, question, model_name, role_prompt=None):
        return (
            "Айболит поехал в Африку. 多次阅读提供的故事文本后，可以明确得出结论。 "
            "Answer: Айболит направлялся к Лимпопо."
        )

    def fake_repair(context, question, draft_answer, model_name, answer_lang, role_prompt=None):
        calls["repair"] += 1
        assert answer_lang == "ru"
        assert "多次阅读" in draft_answer
        return "Айболит поехал в Африку и направлялся к Лимпопо."

    monkeypatch.setattr(rag_core, "ollama_chat", fake_ollama_chat)
    monkeypatch.setattr(rag_core, "repair_answer_language", fake_repair)

    answer, context = rag_core.rag_query(
        "Куда поехал Айболит?",
        "qwen2.5:14b",
        8,
        role_prompt="Отвечай только на русском языке.",
    )

    assert calls["repair"] == 1
    assert answer == "Айболит поехал в Африку и направлялся к Лимпопо."
    assert "Айболит отправился в Африку лечить зверей." in context
