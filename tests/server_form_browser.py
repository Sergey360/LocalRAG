"""Opt-in browser regression. Run explicitly with pytest and a local Playwright Chromium.

All browser requests terminate at the in-process ASGI fixture. This does not
exercise credential delivery through a real proxy or start the application.
"""
import json
import re
from dataclasses import replace
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi.testclient import TestClient
from playwright.sync_api import expect, sync_playwright

import main
from localrag.runtime.settings import ModelAPI
from test_server_api_v1 import ADMIN, MODEL, core, server, server_ui  # noqa: F401


@pytest.fixture
def server_page(server_ui, monkeypatch):
    """Keep the form on the restricted Server routes with a non-default limit."""
    monkeypatch.setattr(main, "server_settings", replace(main.server_settings, max_top_k=12))
    server_ui.cookies.set("lang", "ru", domain="testserver.local")
    asks, errors = [], []

    def intercept(route):
        request = route.request
        url = urlsplit(request.url)
        if (url.scheme, url.netloc) != ("http", "localrag.test") or not (
            url.path in {"/", "/api/ask", "/api/lang_switch"} or url.path.startswith("/static/")
        ):
            errors.append((request.method, url.path))
            return route.abort()
        if url.path == "/api/ask":
            asks.append(parse_qs(request.post_data))
        headers = {**ADMIN, "Content-Type": request.headers.get("content-type", "")}
        response = server_ui.request(request.method, url.path, headers=headers, content=request.post_data_buffer)
        if response.status_code != 200:
            errors.append((url.path, response.status_code))
        route.fulfill(status=response.status_code, content_type=response.headers["content-type"], body=response.content)

    with sync_playwright() as driver:
        browser = driver.chromium.launch(headless=True)
        try:
            page = browser.new_page(service_workers="block", viewport={"width": 390, "height": 844})
            page.set_default_timeout(4000)
            page.on("pageerror", lambda error: errors.append(str(error)))
            page.route("**/*", intercept)
            page.goto("http://localrag.test/")
            yield page, asks
            assert not errors
        finally:
            browser.close()


def test_server_opens_invalid_limit_before_sending(server_page):
    page, asks = server_page
    question, ask = page.locator("#question"), page.locator("#ask-btn")
    limit = page.locator("#topk")
    question.fill("Когда сдать отчёт?")
    page.locator("#query-options summary").click()
    for lang, value in zip(("ru", "en", "nl", "he", "zh"), ("", "0", "13", "1.5", "1e1")):
        if lang != "ru":
            page.locator("#language-switch").select_option(lang)
            page.locator(f"html[lang={lang}] #query-options[open]").wait_for()
        limit.fill(value)
        page.locator("#query-options summary").click()
        expect(limit).to_be_hidden()
        ask.click()
        expect(limit).to_be_focused()
        expect(limit).to_have_attribute("aria-invalid", "true")
        expect(limit).to_have_accessible_description(main.translate("server_topk_error", lang).format(max=12))
        expect(page.locator("#topk-error")).to_be_visible()
        expect(question).to_have_value("Когда сдать отчёт?")
        assert not asks
    limit.fill("12")
    expect(page.locator("#topk-error")).to_be_hidden()
    expect(limit).not_to_have_attribute("aria-invalid", "true")
    ask.click()
    page.locator("#answer").wait_for()
    assert [entry["topk"] for entry in asks] == [["12"]]


def test_server_failures_are_not_answers_and_allow_manual_retry(server_page, monkeypatch):
    page, asks = server_page
    question, ask = page.locator("#question"), page.locator("#ask-btn")
    question.fill("Когда сдать отчёт?")

    def offline():
        raise RuntimeError("PRIVATE_PROVIDER_DETAIL")

    with monkeypatch.context() as scoped:
        scoped.setattr(main, "get_ollama_models", offline)
        ask.click()
        expect(page.locator("#response [role=alert]")).to_have_text(main.translate("server_model_error", "ru"))
        expect(page.locator("#answer, #context-panel")).to_have_count(0)
        assert "PRIVATE_PROVIDER_DETAIL" not in page.content()
    assert len(asks) == 1
    page.route("**/api/ask", lambda route: route.abort(), times=1)
    ask.click()
    expect(page.locator("#request-status.failed")).to_have_text(main.translate("server_request_failed", "ru"))
    expect(page.locator(".ask-time")).to_be_empty()
    expect(question).to_have_value("Когда сдать отчёт?")
    expect(ask).to_be_enabled()
    expect(page.locator("#response")).to_be_empty()
    ask.click()
    expect(page.locator("#answer")).to_have_value("Отчёт нужно сдать к пятнице.")
    expect(page.locator("#request-status")).to_be_empty()
    assert len(asks) == 2  # The aborted request never reached the application.


@pytest.mark.parametrize("mode", ["web", "server"])
def test_query_layout_in_both_themes(mode, request):
    page, _ = request.getfixturevalue("web_settings" if mode == "web" else "server_page")
    response = page.locator("#ask-response" if mode == "web" else "#response")
    expect(response).to_be_hidden()
    language = page.locator("#language-switch")
    question, ask = page.locator("#question"), page.locator("#ask-btn")
    page.evaluate("document.fonts.ready")
    question.fill("До какого числа принимают отчёты?")
    for lang in ("ru", "he", "nl", "zh", "en"):
        if language.input_value() != lang:
            language.select_option(lang)
            selector = f'#app[data-lang="{lang}"]' if mode == "web" else f'#app[lang="{lang}"]'
            page.locator(selector).wait_for()
        expect(ask).to_be_enabled()
        expect(question).to_have_value("До какого числа принимают отчёты?")
        expect(page.locator("html")).to_have_attribute("dir", "rtl" if lang == "he" else "ltr")
        for theme in ("light", "dark"):
            page.emulate_media(color_scheme=theme, reduced_motion="reduce")
            for width, height in ((320, 660), (390, 844), (768, 900), (1024, 768), (1366, 768)):
                page.set_viewport_size({"width": width, "height": height})
                metrics = page.evaluate("""() => {
                    const options = document.querySelector('#query-options');
                    const fits = () => document.documentElement.scrollWidth <= innerWidth &&
                        [...document.querySelectorAll('.app-header :is(button,select), #question, #ask-btn')]
                          .every(el => {
                              const box = el.getBoundingClientRect();
                              return box.width > 0 && box.left >= 0 && box.right <= innerWidth + 0.5;
                          });
                    scrollTo(0, 0);
                    const closed = fits();
                    const top = document.querySelector('#question').getBoundingClientRect().top;
                    const bottom = document.querySelector('#ask-btn').getBoundingClientRect().bottom;
                    options.open = true;
                    const open = fits();
                    options.open = false;
                    return {closed, open, top, bottom};
                }""")
                case = (mode, lang, theme, width, metrics)
                assert metrics["closed"] and metrics["open"], case
                if width in (390, 1366):
                    assert 0 < metrics["top"] < metrics["bottom"] <= height, case


@pytest.mark.parametrize("web_settings", ["ru"], indirect=True)
def test_web_keyboard_role_choice_help_and_limit(web_settings):
    page, posts = web_settings
    page.set_viewport_size({"width": 390, "height": 844})
    help_button = page.locator("#help-open-btn")
    help_button.press("Enter")
    expect(page.locator("#workspace-help")).to_be_visible()
    transcript = page.locator("#workspace-help a[href*='-transcript.ru.md']")
    expect(transcript).to_be_visible()
    assert urlsplit(transcript.get_attribute("href")).path.endswith("-transcript.ru.md")
    page.keyboard.press("Escape")
    expect(help_button).to_be_focused()
    page.locator("#question").focus()
    page.keyboard.press("Tab")
    picker = page.locator("#role-strip-card summary")
    expect(picker).to_be_focused()
    page.keyboard.press("Enter")
    page.keyboard.press("Tab")
    expect(page.locator("#role-analyst")).to_be_focused()
    page.keyboard.press("ArrowDown")
    expect(page.locator("#role-engineer")).to_be_focused()
    assert page.locator(".role-card:has(:focus-visible)").evaluate("e => getComputedStyle(e).outlineStyle != 'none'")
    page.keyboard.press("Escape")
    expect(picker).to_be_focused()
    expect(page.locator("#role-selector")).to_be_hidden()
    expect(page.locator("#role-hidden")).to_have_value("engineer")
    expect(page.locator("#role-name")).to_have_text(main.translate("role_engineer", "ru"))
    page.locator("#query-options summary").press("Enter")
    page.locator("#topk-slider").press("Home")
    expect(page.locator("#query-limit")).to_have_text("1")
    assert not posts


@pytest.mark.parametrize("mode", ["web", "server"])
def test_result_matches_the_submission_and_reflows(mode, request, monkeypatch):
    page, _ = request.getfixturevalue("web_settings" if mode == "web" else "server_page")
    if page.locator("#language-switch").input_value() != "ru":
        page.locator("#language-switch").select_option("ru")
        page.locator("html[lang=ru] #ask-btn").wait_for()
    text = ("Отчёт сдаётся в пятницу. Фрагмент договора. " * 7 + "\n") * 8 + "Последняя строка."
    monkeypatch.setattr(core, "ollama_chat", lambda *args, **kwargs: text)
    page.set_viewport_size({"width": 1366, "height": 768})
    draft = "Срок сдачи отчёта?\nТег <img src=x> оставьте как текст."
    question = page.locator("#question")
    question.fill(draft)
    if mode == "web":
        page.locator("#role-strip-card summary").click()
        page.locator('label[for="role-engineer"]').click()
    else:
        page.locator("#role").select_option("engineer")
    page.locator("#ask-btn").click()
    panel, answer = page.locator(".response-panel"), page.locator("#answer")
    expect(panel.locator(".submitted-question")).to_have_text(draft)
    assert panel.locator(".submitted-question").text_content() == draft
    expect(panel.locator(".submitted-role")).to_have_text(main.translate("role_engineer", "ru"))
    expect(panel.locator(".submitted-question img")).to_have_count(0)
    expect(answer).to_have_value(text)
    heights = []
    for width in (1366, 320, 768):
        page.set_viewport_size({"width": width, "height": 768})
        page.wait_for_function("""() => {
            const el = document.getElementById('answer');
            return el.scrollHeight <= el.clientHeight + 1 && el.scrollWidth <= el.clientWidth + 1;
        }""")
        heights.append(answer.bounding_box()["height"])
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    assert heights[1] > heights[2] > heights[0]
    question.fill("Кто подписывает акт?")
    expect(panel.locator(".submitted-query, #answer, .answer-summary, #context-panel, .debug-card")).to_have_count(0)


@pytest.mark.parametrize("mode", ["web", "server"])
def test_copy_preserves_only_visible_citations_and_supports_manual_selection(mode, request, monkeypatch):
    page, _ = request.getfixturevalue("web_settings" if mode == "web" else "server_page")
    if page.locator("#language-switch").input_value() != "ru":
        page.locator("#language-switch").select_option("ru")
        page.locator("html[lang=ru] #ask-btn").wait_for()
    page.set_viewport_size({"width": 320, "height": 740})
    provider = main.rag_query
    calls = []
    hint = ("[outline.txt | filename metadata]", "FILENAME_HINT\n[other.txt | filename metadata]")
    blocks = (("[signed.pdf | page 2]", "Срок <пятница> & условия.\n---\n[another.txt | page 5]"),
              hint, ("[notice.txt | lines 2-4]", "Сдача отчёта."))

    def preview(*args, **kwargs):
        calls.append(True)
        result = provider(*args, **kwargs)
        result._display_context = main.ContextPreview(blocks if len(calls) == 1 else (hint,), truncated=True)
        return result

    monkeypatch.setattr(main, "rag_query", preview)
    page.locator("#question").fill("К какому сроку сдать отчёт?")
    page.locator("#ask-btn").click()
    expect(page.locator(".citation-count")).to_have_text("Фрагментов 2")
    expect(page.locator(".source-hint")).to_contain_text("FILENAME_HINT")
    expect(page.locator(".source-hint pre")).to_have_text("[outline.txt]\n" + hint[1])
    expect(page.locator(".source-hint button")).to_have_count(0)
    passages = ["[signed.pdf | страница 2]\n" + blocks[0][1], "[notice.txt | строки 2-4]\nСдача отчёта."]
    assert page.locator(".source-passage pre").all_inner_texts() == passages
    assert page.locator(".source-label").all_text_contents() == [text.split("\n")[0] for text in passages]
    answer = page.locator("#answer").input_value()
    combined = "\n\n".join([answer, *passages, main.translate("context_truncated", "ru")])
    page.evaluate("""() => Object.defineProperty(navigator, 'clipboard', {
        value: {writeText: async value => { window.copied = value; }}
    })""")
    page.locator(".copy-answer").click()
    assert page.evaluate("window.copied") == answer
    page.locator(".copy-source").first.click()
    assert page.evaluate("window.copied") == passages[0]
    page.locator("#context-panel summary").click()
    all_sources = page.locator(".copy-with-sources")
    all_sources.click()
    assert page.evaluate("window.copied") == combined
    page.evaluate("() => { navigator.clipboard.writeText = async () => { throw Error('denied'); }; }")
    page.locator(".copy-answer").click()
    assert page.evaluate("getSelection().toString()") == answer
    all_sources.click()
    expect(page.locator(".manual-copy")).to_be_focused()
    assert page.evaluate("getSelection().toString()") == combined
    assert len(calls) == 1 and page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    page.locator("#ask-btn").click()
    expect(page.locator(".source-hint")).to_contain_text("FILENAME_HINT")
    expect(page.locator(".copy-answer")).to_be_visible()
    expect(page.locator(".manual-copy, .copy-source, .copy-with-sources, .citation-count")).to_have_count(0)
    assert len(calls) == 2


def test_query_form_in_chromium(server, server_ui):
    seen = []
    errors = []
    held = []
    replies = iter(["hold", "fail", "ok", "ok"])
    other = WEB_ROLE["default_model"]
    main.set_server_custom_roles([WEB_ROLE])
    assert server.client.patch("/api/v1/admin/config", headers=ADMIN,
                               json={"allowed_models": [MODEL, other]}).status_code == 200

    def intercept(route):
        request = route.request
        url = urlsplit(request.url)
        if (url.scheme, url.netloc) != ("http", "localrag.test") or not (
            url.path in {"/", "/api/ask", "/api/lang_switch"} or url.path.startswith("/static/")
        ):
            errors.append("Unexpected browser request")
            return route.abort()
        seen.append((request.method, url.path))
        if url.path == "/api/lang_switch":
            assert set(parse_qs(request.post_data, keep_blank_values=True)) == {"lang"}
        if url.path == "/api/ask":
            action = next(replies)
            if action == "hold":
                held.append(route)
                return
            if action == "fail":
                return route.fulfill(status=503, content_type="text/plain", body="PRIVATE_FAILURE")
        respond(route)

    def respond(route):
        request = route.request
        url = urlsplit(request.url)
        headers = dict(ADMIN)
        if "content-type" in request.headers:
            headers["Content-Type"] = request.headers["content-type"]
        response = server_ui.request(request.method, url.path, headers=headers, content=request.post_data_buffer)
        assert response.status_code == 200
        route.fulfill(status=200, content_type=response.headers["content-type"], body=response.content)

    with sync_playwright() as driver:
        browser = driver.chromium.launch(headless=True)
        try:
            page = browser.new_page(service_workers="block", viewport={"width": 390, "height": 844})
            page.on("pageerror", lambda error: errors.append(str(error)))
            page.route("**/*", intercept)
            page.goto("http://localrag.test/")
            ask = page.locator("#ask-btn")
            question = page.locator("#question")
            language = page.locator("#language-switch")
            answer = page.locator("#answer")
            question.fill("   ")
            assert ask.is_disabled()
            question.fill("When is the report due?")
            assert ask.is_enabled() and page.locator("#model").input_value() == ""
            page.locator("#query-options summary").click()
            page.locator("#topk").fill("3")
            page.locator("#answer_language").select_option("en")
            for lang in ("he", "ru", "nl", "zh", "en"):
                language.select_option(lang)
                page.wait_for_selector(f"html[lang={lang}] #app[lang={lang}]")
                assert page.locator("html").get_attribute("dir") == ("rtl" if lang == "he" else "ltr")
                assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
                assert page.locator("#topk").input_value() == "3"
                assert question.input_value() == "When is the report due?"
            ask.click()
            page.wait_for_function("document.querySelector('#language-switch').disabled")
            assert ask.is_disabled() and question.is_disabled()
            assert len(held) == 1
            clock = page.locator(".ask-time")
            expect(clock).to_have_text(re.compile(r"^0:0[1-9]$"))
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
            respond(held.pop())
            answer.wait_for()
            expect(clock).to_be_empty()
            assert answer.input_value() == "The report is due Friday."
            assert server.prompts[0]["model"] == MODEL
            summary = page.locator("#response .answer-summary")
            expect(summary).to_contain_text(MODEL)
            expect(summary).to_contain_text("Server time")
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
            citation = ("[contracts/agreement.pdf | page 3 | lines 8-12]\n"
                        "The contractor must deliver the report by Friday.")
            requests = list(seen)
            page.evaluate("""() => {
                Object.defineProperty(navigator, 'clipboard', {
                    value: {writeText: async text => { window.copied = text; }}
                });
            }""")
            copy = page.get_by_role("button", name="Copy with source")
            status = page.locator("#context-content [role=status]")
            copy.click()
            expect(status).to_have_text("Copied")
            assert page.evaluate("window.copied") == citation
            page.evaluate("() => { navigator.clipboard.writeText = async () => { throw Error('denied'); }; }")
            copy.click()
            expect(status).to_have_text("Text selected. Copy it manually.")
            assert page.evaluate("getSelection().toString()") == citation
            assert seen == requests
            question.fill("Check the report date")
            assert not answer.count()
            assert not summary.count()
            ask.click()
            page.wait_for_selector("#request-status.failed")
            assert "PRIVATE_FAILURE" not in page.content() and ask.is_enabled()
            ask.click()
            answer.wait_for()
            assert answer.input_value() == "The report is due Friday."
            assert seen.count(("POST", "/api/ask")) == 3
            assert server.store.retrieval_calls == len(server.prompts) == 2

            model, role = page.locator("#model"), page.locator("#role")
            original_role = role.input_value()
            model.select_option(other)
            role.select_option(WEB_ROLE["id"])
            language.select_option("nl")
            page.wait_for_selector("html[lang=nl] #app[lang=nl]")
            assert model.input_value() == other and role.input_value() == WEB_ROLE["id"]

            # An administrator changes the choices while a draft is open.
            assert server.client.patch("/api/v1/admin/config", headers=ADMIN,
                                       json={"allowed_models": [MODEL]}).status_code == 200
            main.set_server_custom_roles([])
            for lang in ("ru", "en"):
                language.select_option(lang)
                page.wait_for_selector(f"html[lang={lang}] #app[lang={lang}]")
                assert ask.is_disabled(), (model.input_value(), role.input_value())
                for picker in (model, role):
                    expect(picker.locator("option:checked")).to_have_text(main.translate("server_reselect", lang))
                assert question.input_value() == "Check the report date"
                assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
            role.select_option(original_role)
            assert ask.is_disabled()
            assert seen.count(("POST", "/api/ask")) == 3
            model.select_option("")  # Automatic is still a valid explicit choice.
            ask.click()
            answer.wait_for()
            assert server.prompts[-1]["model"] == MODEL
            assert server.store.retrieval_calls == len(server.prompts) == 3
            assert not errors
        finally:
            browser.close()


WEB_ROLE = {"id": "custom-editor", "name": "Редактор", "prompt": "Fixture prompt",
            "answer_language": "ru", "default_model": "registry/team/model:small",
            "default_style": "detailed", "image": "strategist"}
PROFILE = "/api/profile/custom-roles"


@pytest.fixture
def web_settings(server, monkeypatch, request):
    """Use a disposable Web profile, a synthetic inventory and no runtime changes."""
    monkeypatch.setattr(main, "fetch_ollama_model_inventory", lambda: [
        {"name": name} for name in main.get_ollama_models()
    ])
    monkeypatch.setattr(main, "list_available_embedding_models", lambda: [{"name": "fixture/ready"}])
    monkeypatch.setattr(main, "is_embedding_model_available_locally", lambda name: False)
    monkeypatch.setattr(main, "get_embedding_runtime_info", lambda: {
        "device": "cpu", "cuda_device_name": "", "model_loaded": False, "model_device": "",
    })
    monkeypatch.setattr(main, "_history_store", {})
    main.set_server_custom_roles([WEB_ROLE])
    client = TestClient(main.app)
    if hasattr(request, "param"):
        client.cookies.set("lang", request.param, domain="testserver.local")
    posts, errors = [], []

    def intercept(route):
        req = route.request
        url = urlsplit(req.url)
        path = url.path
        if (url.scheme, url.netloc) != ("http", "localrag.test"):
            errors.append("Unexpected origin")
            return route.abort()
        if req.method == "POST" and path == "/api/lang_switch":
            assert set(parse_qs(req.post_data, keep_blank_values=True)) == {"lang"}
        elif req.method == "POST" and path in {PROFILE, "/api/runtime-config"}:
            posts.append((path, req.post_data_json))
            if path == "/api/runtime-config":
                return route.fulfill(json={"ok": True, "changed": False, **req.post_data_json})
        elif req.method == "POST" and path == "/api/ask":
            # 'server' provides local documents and a deterministic answer.
            pass
        elif req.method != "GET" or not (
            path in {"/", "/api/status", "/api/history", "/api/models", "/api/models/data",
                     "/api/embedding-models/data", PROFILE, PROFILE + "/export"}
            or path.startswith(("/static/", "/app-static/"))
        ):
            errors.append((req.method, path))
            return route.abort()
        response = client.request(req.method, path, content=req.post_data_buffer,
                                  headers={"Content-Type": req.headers.get("content-type", "")})
        if response.status_code != 200 and not (path == PROFILE and req.method == "POST"):
            errors.append((path, response.status_code))
        route.fulfill(status=response.status_code, content_type=response.headers["content-type"],
                      body=response.content)

    with sync_playwright() as driver:
        browser = driver.chromium.launch(headless=True)
        try:
            page = browser.new_page(service_workers="block")
            page.set_default_timeout(4000)
            page.on("pageerror", lambda error: errors.append(str(error)))
            page.route("**/*", intercept)
            page.goto("http://localrag.test/", wait_until="networkidle")
            assert not errors
            yield page, posts
            assert not errors
        finally:
            browser.close()
            client.close()


@pytest.mark.parametrize("web_settings", ["HE"], indirect=True)
def test_web_language_and_direction_survive_initialization_and_switches(web_settings):
    page, posts = web_settings

    def check(lang):
        direction = "rtl" if lang == "he" else "ltr"
        tag = "zh-CN" if lang == "zh" else lang
        page.locator(f'#app[data-lang="{lang}"][data-dir="{direction}"]').wait_for()
        expect(page.locator("html")).to_have_attribute("lang", tag)
        expect(page.locator("html")).to_have_attribute("dir", direction)
        expect(page.locator("body")).to_have_attribute("data-current-lang", lang)
        expect(page.locator("body")).to_have_attribute("data-dir", direction)
        expect(page.locator("#language-switch")).to_have_value(lang)

    check("he")
    for lang in ("ru", "nl", "zh", "en", "he"):
        page.locator("#language-switch").select_option(lang)
        check(lang)
    assert not posts


@pytest.mark.parametrize("web_settings", ["ru"], indirect=True)
def test_web_language_change_preserves_the_question_until_reload(web_settings):
    page, posts = web_settings
    draft = "К какому сроку сдавать отчёт?\nУкажите время по Москве."
    question = page.locator("#question")
    question.fill(draft)
    page.locator("#language-switch").select_option("he")
    page.locator('#app[data-lang="he"]').wait_for()
    expect(question).to_have_value(draft, timeout=1000)
    expect(page.locator("#ask-btn")).to_be_enabled()
    assert not posts
    assert page.evaluate("() => [localStorage, sessionStorage].every(s => !JSON.stringify(s).includes('сдавать отчёт'))")
    page.reload(wait_until="networkidle")
    expect(question).to_have_value("")


@pytest.mark.parametrize("web_settings", ["ru"], indirect=True)
def test_web_switch_uses_the_selected_model_role_and_passage_limit(web_settings, server):
    page, posts = web_settings
    model = WEB_ROLE["default_model"]
    page.locator("#model").select_option(model)
    page.locator("#role-strip-card summary").click()
    page.locator('label[for="role-archivist"]').click()
    page.locator("#query-options summary").click()
    page.locator("#topk-slider").press("Home")
    page.locator("#question").fill("When is the report due?")
    with page.expect_response("**/api/history*"):
        page.locator("#language-switch").select_option("en")
    page.locator('#app[data-lang="en"]').wait_for()
    expect(page.locator("#ask-btn")).to_be_enabled()
    with page.expect_request("**/api/ask") as sent:
        page.locator("#ask-btn").click()
    data = parse_qs(sent.value.post_data)
    assert [data[key][0] for key in ("model", "role", "topk", "answer_language")] == [
        model, "archivist", "1", "en"]
    expect(page.locator("#answer")).to_have_value("The report is due Friday.")
    expect(page.locator("#history-card .history-answer")).to_have_text("The report is due Friday.")
    assert len(server.prompts) == server.store.retrieval_calls == 1
    assert server.prompts[0]["model"] == model
    assert not posts


@pytest.mark.parametrize("web_settings", ["en"], indirect=True)
def test_web_asks_for_a_new_model_if_the_selected_one_disappears(web_settings, server, monkeypatch):
    page, posts = web_settings
    model = page.locator("#model")
    model.select_option(WEB_ROLE["default_model"])
    page.locator("#question").fill("Когда сдать отчёт?")
    monkeypatch.setattr(main, "get_ollama_models", lambda: [MODEL])
    with page.expect_response("**/api/models"):
        page.locator("#language-switch").select_option("ru")
    expect(model.locator("option:checked")).to_have_text(main.translate("server_no_model", "ru"))
    expect(page.locator("#model-hidden")).to_have_value("")
    expect(page.locator("#ask-btn")).to_be_disabled()
    with page.expect_response("**/api/models"):
        page.locator("#language-switch").select_option("en")
    expect(model.locator("option:checked")).to_have_text(main.translate("server_no_model", "en"))
    expect(page.locator("#ask-btn")).to_be_disabled()
    assert not server.prompts
    model.select_option(MODEL)
    with page.expect_response("**/api/models"):
        page.locator("#language-switch").select_option("ru")
    expect(model).to_have_value(MODEL)
    page.locator("#ask-btn").click()
    expect(page.locator("#answer")).to_have_value("Отчёт нужно сдать к пятнице.")
    assert len(server.prompts) == 1 and not posts


@pytest.mark.parametrize("web_settings", ["ru"], indirect=True)
def test_web_does_not_send_a_question_to_a_replacement_model(web_settings, server, monkeypatch):
    page, posts = web_settings
    model = page.locator("#model")
    selected = WEB_ROLE["default_model"]
    model.select_option(selected)
    question = page.locator("#question")
    question.fill("Когда сдать отчёт?")
    # Inventory changes after page load. The old default is still available.
    monkeypatch.setattr(main, "get_ollama_models", lambda: [MODEL])
    with page.expect_response("**/api/ask"):
        page.locator("#ask-btn").click()
    assert server.store.retrieval_calls == len(server.prompts) == 0
    expect(page.locator("#ask-response [role=alert]")).to_have_text(main.translate("server_no_model", "ru"))
    expect(page.locator("#answer")).to_have_count(0)
    expect(question).to_have_value("Когда сдать отчёт?")
    expect(page.locator("#model-hidden")).to_have_value("")
    expect(page.locator("#ask-btn")).to_be_disabled()
    expect(model.locator('option[value=""]')).to_have_count(1)
    expect(model.locator(f'option[value="{selected}"]')).to_have_count(0)
    model.select_option(MODEL)
    page.locator("#ask-btn").click()
    expect(page.locator("#answer")).to_have_value("Отчёт нужно сдать к пятнице.")
    assert server.store.retrieval_calls == len(server.prompts) == 1
    assert server.prompts[0]["model"] == MODEL and not posts


@pytest.mark.parametrize("web_settings", ["ru"], indirect=True)
def test_web_language_switch_waits_for_question_to_finish(web_settings):
    page, posts = web_settings
    held = []
    page.route("**/api/ask", lambda route: held.append(route))
    question = page.locator("#question")
    question.fill("До какого числа принимают заявки?")
    page.locator("#ask-btn").click()
    switch = page.locator("#language-switch")
    try:
        expect(switch).to_be_disabled(timeout=1000)
    finally:
        if held:
            held.pop().abort()
    expect(switch).to_be_enabled()
    switch.select_option("en")
    page.locator('#app[data-lang="en"]').wait_for()
    expect(question).to_have_value("До какого числа принимают заявки?")
    open_settings(page, "models")
    page.locator("[data-model-section=search]").click()
    page.locator('[data-embedding-model-action=use][data-embedding-model-name="fixture/ready"]').click()
    expect(page.locator("#alert-block [role=status]")).to_contain_text("fixture/ready", timeout=1000)
    assert not held and not posts


@pytest.mark.parametrize("web_settings", ["ru"], indirect=True)
def test_web_finished_answer_keeps_model_time_and_source_together(web_settings, server):
    page, posts = web_settings
    page.set_viewport_size({"width": 360, "height": 780})
    question = page.locator("#question")
    question.fill("Когда сдать отчёт?")
    page.locator("#ask-btn").click()
    panel = page.locator("#ask-response")
    expect(panel.locator("#answer")).to_have_value("Отчёт нужно сдать к пятнице.")
    summary = panel.locator(".answer-summary")
    expect(summary).to_contain_text(server.prompts[0]["model"])
    expect(summary).to_contain_text(re.compile(r"Время на сервере \d+,\d{3} с"))
    citation = ("[contracts/agreement.pdf | страница 3 | строки 8-12]\n"
                "The contractor must deliver the report by Friday.")
    assert panel.locator("#context-content pre").inner_text() == citation
    page.evaluate("""() => {
        Object.defineProperty(navigator, 'clipboard', {
            value: {writeText: async text => { window.copied = text; }}
        });
    }""")
    panel.get_by_role("button", name="Скопировать с источником").click()
    assert page.evaluate("window.copied") == citation
    assert summary.evaluate("el => el.scrollWidth <= el.clientWidth")
    question.fill("Кто принимает отчёт?")
    expect(summary).to_have_count(0)
    expect(panel.locator("#context-content, #answer")).to_have_count(0)
    assert not posts and len(server.prompts) == server.store.retrieval_calls == 1


@pytest.mark.parametrize("web_settings", ["ru"], indirect=True)
@pytest.mark.parametrize("outcome", ["http", "disconnect", "edited", "role", "success"])
def test_web_pending_question(web_settings, outcome):
    page, posts = web_settings
    held = []
    page.route("**/api/ask", lambda route: held.append(route))
    question = page.locator("#question")
    answer = page.locator("#answer")
    ask = page.locator("#ask-btn")
    question.fill("Когда придёт поезд?")
    ask.click()
    expect(ask).to_be_disabled()
    expect(page.locator("#ask-progress")).to_be_visible()
    clock = page.locator(".ask-time")
    expect(clock).to_have_text(re.compile(r"^[0-9]+:[0-5][0-9]$"))
    assert len(held) == 1
    route = held.pop()
    if outcome == "success":
        # Indexing can refresh the status card independently of a long question.
        with page.expect_response("**/api/status"):
            page.evaluate("""() => {
                const card = document.querySelector('#status-card');
                card.dataset.beforeRefresh = 'true';
                htmx.trigger(card, 'refreshStatus');
            }""")
        page.locator("#status-card:not([data-before-refresh]):not(.htmx-settling)").wait_for()
        expect(ask).to_be_disabled()
        expect(page.locator("#ask-progress")).to_be_visible()
    reply = "Поезд придёт в 12:00."
    if outcome == "http":
        route.fulfill(status=503, content_type="text/plain", body="PRIVATE_FAILURE")
    elif outcome == "disconnect":
        route.abort()
    else:
        if outcome == "edited":
            question.fill("С какого пути отправляется автобус?")
        elif outcome == "role":
            page.locator("#role-strip-card summary").click()
            page.locator("label[for=role-engineer]").click()
            expect(page.locator("#role-hidden")).to_have_value("engineer")
            expect(ask).to_be_disabled()
        route.fulfill(status=200, content_type="text/html; charset=utf-8",
                      body=f'<textarea id="answer" readonly>{reply}</textarea>'
                           '<details id="context-panel" open><div id="context-content">OLD_SOURCE</div></details>')
    expect(page.locator("#ask-progress")).to_be_hidden()
    expect(clock).to_be_empty()
    expect(ask).to_be_enabled()
    assert not held and not posts
    if outcome == "success":
        assert answer.input_value() == reply
        expect(page.locator(".submitted-question")).to_have_text("Когда придёт поезд?")
        return
    changed = outcome in ("edited", "role")
    key = "response_stale" if changed else "server_request_failed"
    notice = "[role=status]" if changed else "[role=alert]"
    expect(page.locator("#ask-response " + notice)).to_have_text(main.translate(key, "ru"))
    expect(answer).to_have_count(0)
    assert "PRIVATE_FAILURE" not in page.content() and "OLD_SOURCE" not in page.content()
    if changed:
        expect(question).to_have_value("С какого пути отправляется автобус?" if outcome == "edited" else "Когда придёт поезд?")
        expect(page.locator(".submitted-query")).to_have_count(0)
    else:
        expect(question).to_have_value("Когда придёт поезд?")
        expect(page.locator("#alert-block")).to_be_empty()
        ask.click()
        expect(ask).to_be_disabled()
        assert len(held) == 1
        held.pop().fulfill(status=200, content_type="text/html; charset=utf-8",
                           body=f'<textarea id="answer" readonly>{reply}</textarea>')
        expect(answer).to_have_value(reply)
        expect(ask).to_be_enabled()
        expect(clock).to_be_empty()


@pytest.mark.parametrize("web_settings", ["ru"], indirect=True)
def test_web_withdrawn_api_source_offers_an_index_update(web_settings, server, monkeypatch):
    page, posts = web_settings
    monkeypatch.setattr(core, "answer_api", ModelAPI("http://fixture.invalid/v1"))
    monkeypatch.setattr(core, "index_status_params", {})
    monkeypatch.setattr(core, "pending_changes", [])
    page.set_viewport_size({"width": 390, "height": 844})
    refresh = page.locator("#reindex-btn")
    expect(refresh).to_have_count(0)
    # The file vanishes after the ready card was rendered.
    (server.root / "contracts" / "agreement.pdf").unlink()
    question = page.locator("#question")
    question.fill("Когда сдать отчёт?")
    page.locator("#ask-btn").click()
    alert = page.locator("#ask-response [role=alert]")
    expect(alert).to_have_text(main.translate("status_changes_detected", "ru"))
    expect(refresh).to_be_visible()
    assert refresh.inner_text() in alert.inner_text()
    expect(question).to_have_value("Когда сдать отчёт?")
    expect(page.locator("#status-card")).to_have_attribute("data-status-code", "changes_detected")
    assert not server.prompts and not posts
    held = []
    page.route("**/api/reindex", lambda route: held.append(route))
    with page.expect_request("**/api/reindex"):
        refresh.click()
    assert len(held) == 1
    monkeypatch.setattr(main, "get_index_status_meta", lambda: ("no_documents", {}))
    held.pop().fulfill(json={"status": "reindex started"})
    expect(page.locator("#status-card")).to_have_attribute("data-status-code", "no_documents")
    expect(question).to_have_value("Когда сдать отчёт?")
    assert not server.prompts


@pytest.mark.parametrize("web_settings", ["ru"], indirect=True)
def test_web_index_state_is_not_a_command(web_settings, monkeypatch):
    page, posts = web_settings
    question = page.locator("#question")
    question.fill("Когда сдать отчёт?")
    held = []
    page.route("**/api/reindex", lambda route: held.append(route))
    path = r"C:\Reports & <data>"
    monkeypatch.setattr(main, "get_docs_path_display", lambda: path)
    card, action = page.locator("#status-card"), page.locator("#reindex-btn")

    def refresh(code, **values):
        monkeypatch.setattr(main, "get_index_status_meta", lambda: (code, values))
        page.locator("#status-retry").click()
        expect(card).to_have_attribute("data-status-code", code)
        expect(page.locator(".docs-path")).to_have_text(path)

    for code in ("ready_ask", "ready_loaded", "loading", "indexing"):
        refresh(code, progress=42)
        card.locator(".index-state").click()
        card.locator(".docs-path").click()
        expect(action).to_have_count(0)
    expect(card.locator(".status-progress-value")).to_have_text("42%")
    expect(page.locator("#ask-btn")).to_be_disabled()
    assert not held
    refresh("changes_detected", preview="reports.pdf")
    expect(page.locator("#ask-btn")).to_be_enabled()
    expect(card).to_contain_text("reports.pdf")
    action.click()
    expect(action).to_be_disabled()
    action.evaluate("button => button.click()")
    assert len(held) == 1
    held.pop().fulfill(status=503, body="PRIVATE_FAILURE")
    expect(page.locator("#index-error")).to_be_visible()
    expect(action).to_be_enabled()
    expect(page.locator("#alert-block")).to_be_empty()
    assert "PRIVATE_FAILURE" not in page.content()
    action.click()
    expect(action).to_be_disabled()
    assert len(held) == 1
    monkeypatch.setattr(main, "get_index_status_meta", lambda: ("indexing", {"progress": 0}))
    held.pop().fulfill(json={"status": "reindex started"})
    expect(page.locator("#alert-block")).to_have_text(main.translate("reindex_started", "ru"))
    expect(card.locator(".status-progress-value")).to_have_text("0%")
    expect(action).to_have_count(0)
    expect(page.locator("#index-error")).to_be_hidden()
    page.route("**/api/status", lambda route: route.fulfill(status=503, body="PRIVATE_FAILURE"), times=1)
    page.locator("#status-retry").click()
    expect(page.locator("#index-error [role=alert]")).to_have_text(main.translate("index_unavailable", "ru"))
    assert "PRIVATE_FAILURE" not in page.content()
    refresh("no_documents")
    expect(page.locator("#index-error")).to_be_hidden()
    expect(page.locator("#ask-btn")).to_be_disabled()
    page.locator("#folder-settings").click()
    expect(page.locator("#settings-docs-path")).to_be_focused()
    expect(question).to_have_value("Когда сдать отчёт?")
    assert not posts and not held


def open_settings(page, tab):
    with page.expect_response("**" + PROFILE):
        page.locator("#settings-open-btn").click()
    page.locator(f"[data-settings-tab={tab}]").click()


@pytest.mark.parametrize("mode", ["web", "server"])
@pytest.mark.parametrize("answer,search", [(True, False), (False, True), (True, True)])
def test_model_api_disclosure_and_selection(mode, answer, search, server, request, monkeypatch):
    """Render the public host contract and exercise the real forms with an in-process catalogue."""
    model = "team/Chat-v2"
    chat = ModelAPI("https://chat.example.test:8080/private-route/v1", "PRIVATE_ANSWER_TOKEN") if answer else None
    index = ModelAPI("https://search.example.test/private-route/v1", "PRIVATE_SEARCH_TOKEN") if search else None
    hosts = {"answer": chat.host if chat else "", "embedding": index.host if index else ""}
    monkeypatch.setattr(main, "model_apis", hosts)
    monkeypatch.setattr(main, "get_ollama_models", lambda: [MODEL, model])
    monkeypatch.setattr(main, "server_settings", replace(main.server_settings, answer_api=chat, embedding_api=index))
    if mode == "server":
        server.runtime.settings = replace(server.runtime.settings, answer_api=chat, embedding_api=index)
        server.runtime.allowed_models = [MODEL, model]
    elif answer:
        catalogue = {"ok": True, "default_model": MODEL, "recommended": [],
                     "installed": [{"name": name, "source": "api"} for name in (MODEL, model)]}
        monkeypatch.setattr(main, "build_model_manager_payload", lambda t: catalogue)
    if search:
        monkeypatch.setattr(main, "get_embedding_model_name", lambda: "team/search-v2")

    page, posted = request.getfixturevalue("web_settings" if mode == "web" else "server_page")
    page.set_viewport_size({"width": 390, "height": 844})
    notice = page.locator("#query-api-notice")
    expect(notice).to_be_visible()
    expect(page.locator("#ask-btn")).to_have_attribute("aria-describedby", "query-api-notice")
    assert notice.evaluate("el => el.getBoundingClientRect().bottom <= document.querySelector('#ask-btn').getBoundingClientRect().top")
    assert not page.locator("input[type=password], input[type=url], [name*=api_key], [name*=base_url]").count()
    page.locator("#model").select_option(model)
    page.locator("#question").fill("Когда сдавать отчёт?")
    for lang in (("ru", "he", "nl", "zh", "en") if answer and search else ("ru",)):
        if page.locator("#language-switch").input_value() != lang:
            page.locator("#language-switch").select_option(lang)
            page.locator(f'#app[lang^="{lang}"]').wait_for()
        expect(page.locator("#model")).to_have_value(model)
        expect(notice.locator("bdi")).to_have_text([value for value in hosts.values() if value])
        for role, active in (("answer", answer), ("search", search)):
            label = main.translate(f"model_api_{role}_data", lang)
            assert label and not label.startswith("model_api_")
            assert (label in notice.inner_text()) is active
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        assert not re.search("PRIVATE_ANSWER_TOKEN|PRIVATE_SEARCH_TOKEN|private-route", page.content())
        assert "Ollama" not in main.translate("server_model_api_error", lang)

    if mode == "web":
        open_settings(page, "models")
        expect(page.locator("#active-answer-model")).to_have_text(model)
        expect(page.locator("#installed-models-list article")).to_have_count(2)
        if answer:
            expect(page.locator("#settings-models-card bdi")).to_have_text(hosts["answer"])
            expect(page.locator("#answer-catalog, #manual-model-name, [data-model-action=delete-model], "
                                "[data-model-action=pull-model]")).to_have_count(0)
            page.locator(f'[data-model-action="set-default-model"][data-model-name="{model}"]').click()
            expect(page.locator('[data-model-action="set-default-model"][aria-pressed=true]')).to_have_count(1)
        else:
            expect(page.locator("#answer-catalog")).to_be_visible()
            expect(page.locator("[data-model-action=delete-model]").first).to_be_visible()
        page.locator("[data-model-section=search]").click()
        if search:
            expect(page.locator("#active-search-model")).to_have_text("team/search-v2")
            expect(page.locator("#settings-embedding-card bdi")).to_have_text(hosts["embedding"])
            expect(page.locator("#settings-embedding-model-select, #settings-embedding-model-custom, "
                                "#embedding-model-prepare-btn, #embedding-catalog, [data-embedding-model-action], "
                                ".settings-runtime-line")).to_have_count(0)
            expect(page.locator(".app-footer-runtime")).to_contain_text(hosts["embedding"])
            assert not re.search("CPU|GPU|CUDA", page.locator(".app-footer-runtime").inner_text())
        else:
            expect(page.locator("#embedding-model-prepare-btn")).to_be_visible()
            expect(page.locator("#settings-embedding-model-select")).to_be_enabled()
        page.locator("[data-settings-tab=general]").click()
        page.locator("#settings-role-style").select_option("concise")
        page.locator("#settings-docs-path").fill("/fixture/new-folder")
        page.locator("#settings-save-btn").click()
        expect(page.locator("#settings-modal")).to_be_hidden()
        assert posted == [("/api/runtime-config", {"docs_path": "/fixture/new-folder"})]

    with page.expect_request("**/api/ask") as sent:
        page.locator("#ask-btn").click()
    data = parse_qs(sent.value.post_data)
    assert data["model"] == [model] and data["question"] == ["Когда сдавать отчёт?"]
    assert not any("api" in key or "url" in key for key in data)
    assert not re.search("PRIVATE_ANSWER_TOKEN|PRIVATE_SEARCH_TOKEN|private-route", sent.value.post_data)
    if mode == "web":
        assert data["role_style"] == ["concise"]
    expect(page.locator("#answer")).to_be_visible()


def test_server_model_api_error_does_not_recommend_ollama(server, request, monkeypatch):
    async def offline(*args, **kwargs):
        raise main.ServiceError("dependency_unavailable", "PRIVATE_SEARCH_DETAIL", 503)

    monkeypatch.setattr(main, "model_apis", {"answer": "", "embedding": "search.example.test"})
    monkeypatch.setattr(server.runtime, "query", offline)
    page, asks = request.getfixturevalue("server_page")
    page.locator("#question").fill("Когда сдавать отчёт?")
    page.locator("#ask-btn").click()
    alert = page.locator("#response [role=alert]")
    expect(alert).to_have_text(main.translate("server_model_api_error", "ru"))
    assert "Ollama" not in alert.inner_text() and "PRIVATE_SEARCH_DETAIL" not in page.content()
    assert len(asks) == 1


@pytest.mark.parametrize("web_settings", ["ru"], indirect=True)
def test_web_unavailable_folder_keeps_selection_and_focuses_input(web_settings):
    page, posts = web_settings
    open_settings(page, "general")
    folder = page.locator("#settings-docs-path")
    original = page.locator("#active-folder").text_content()
    page.route("**/api/runtime-config", lambda route: route.fulfill(status=400, json={
        "ok": False, "code": "invalid_docs_path", "message": "PRIVATE_DIAGNOSTIC",
    }))
    folder.fill(r"D:\Not shared")
    page.locator("#settings-save-btn").click()
    expect(page.locator("#settings-error")).to_have_text(main.translate("folder_unavailable", "ru"))
    expect(folder).to_be_focused()
    expect(folder).to_have_value(r"D:\Not shared")
    expect(page.locator("#active-folder")).to_have_text(original)
    assert "PRIVATE_DIAGNOSTIC" not in page.content() and not posts


def test_web_model_api_instructions_in_local_mode(web_settings):
    page, posted = web_settings
    expect(page.locator("#query-api-notice")).to_have_count(0)
    page.set_viewport_size({"width": 320, "height": 660})
    for lang in ("ru", "he", "zh", "en", "nl"):
        if page.locator("#language-switch").input_value() != lang:
            page.locator("#language-switch").select_option(lang)
            page.locator(f'#app[data-lang="{lang}"]').wait_for()
        open_settings(page, "models")
        guide = page.locator(".model-api-guide")
        guide.locator("summary").press("Enter")
        expect(guide.locator("dl")).to_be_visible()
        for setting in ("HOST_DOCS_PATH", "LLM_MODEL", "EMBED_MODEL", "LOCALRAG_ALLOWED_MODELS", "LOCALRAG_ANSWER_API_BASE_URL",
                        "LOCALRAG_EMBEDDING_API_BASE_URL", "LOCALRAG_ANSWER_API_KEY", "LOCALRAG_EMBEDDING_API_KEY"):
            expect(guide).to_contain_text(setting)
        assert ".env.server" in guide.inner_text() and "model_api_" not in guide.inner_text()
        assert page.locator(".settings-body").evaluate("el => el.scrollWidth <= el.clientWidth + 1")
        page.keyboard.press("Escape")
    assert not posted


@pytest.mark.parametrize("web_settings", ["ru"], indirect=True)
def test_web_model_api_unavailable_and_refresh(monkeypatch, web_settings):
    page, posted = web_settings
    monkeypatch.setattr(main, "model_apis", {"answer": "chat.example.test", "embedding": ""})
    catalogue = {"ok": False, "installed": [], "recommended": []}
    monkeypatch.setattr(main, "build_model_manager_payload", lambda t: catalogue)
    page.reload(wait_until="networkidle")
    expect(page.locator("#model-status")).to_have_text(main.translate("models_unavailable", "ru"))
    expect(page.locator("#ask-btn")).to_have_attribute("aria-describedby", "model-status query-api-notice")
    assert "Ollama" not in page.locator("#model-status").inner_text()
    page.route("**/api/models/data", lambda route: route.fulfill(status=503, body="PRIVATE_ERROR"), times=1)
    open_settings(page, "models")
    expect(page.locator("#installed-models-list .models-empty")).to_have_text(main.translate("models_unavailable", "ru"))
    catalogue.update(ok=True, installed=[{"name": MODEL, "source": "api"}])
    page.locator("#models-refresh-btn").click()
    expect(page.locator("#installed-models-list article")).to_have_count(1)
    expect(page.locator("[data-model-action=delete-model], #answer-catalog")).to_have_count(0)
    page.locator("#settings-close-btn").click()
    expect(page.locator("#model")).to_have_value(MODEL)
    assert not posted and "PRIVATE_ERROR" not in page.content()

    def offline():
        raise main.ServiceError("dependency_unavailable", "PRIVATE_ERROR", 503)

    monkeypatch.setattr(main, "get_ollama_models", offline)
    page.locator("#question").fill("Когда сдавать отчёт?")
    page.locator("#ask-btn").click()
    expect(page.locator("#ask-response [role=alert]")).to_have_text(main.translate("server_model_api_error", "ru"))
    assert "PRIVATE_ERROR" not in page.content()


@pytest.mark.parametrize("web_settings", ["ru"], indirect=True)
def test_web_gemma_defaults_and_optional_qwen4(web_settings, monkeypatch):
    page, _ = web_settings
    light, workstation = "gemma4:e4b-it-qat", "qwen4:35b-a3b"
    monkeypatch.setattr(main, "get_ollama_models", lambda: [workstation, light, "qwen3.5:9b", MODEL])
    page.reload(wait_until="networkidle")
    expect(page.locator("#model")).to_have_value("gemma4:12b-it-qat")
    for selected in (light, workstation):
        open_settings(page, "models")
        page.locator("[data-model-section=answer]").click()
        if selected == light:
            page.locator("#answer-catalog summary").click()
            cards = page.locator("#recommended-models-list .model-card")
            expect(cards.nth(0).locator("code")).to_have_text("gemma4:12b-it-qat")
            expect(cards.nth(1).locator("code")).to_have_text(light)
            expect(cards.filter(has_text=workstation)).to_have_count(1)
        page.locator(f'[data-model-action="set-default-model"][data-model-name="{selected}"]').click()
        page.reload(wait_until="networkidle")
        expect(page.locator("#model")).to_have_value(selected)


@pytest.mark.parametrize("web_settings", ["ru"], indirect=True)
def test_web_settings_focus_and_catalog_navigation(web_settings):
    page, posts = web_settings
    page.set_viewport_size({"width": 390, "height": 844})
    opener, picker = page.locator("#settings-open-btn"), page.locator("#settings-docs-picker-btn")
    held = []
    page.route("**/api/fs/dirs*", lambda route: held.append(route))
    with page.expect_response("**" + PROFILE):
        opener.press("Enter")
    expect(page.locator("[data-settings-tab=general]")).to_be_focused()
    page.locator("#settings-close-btn").press("Shift+Tab")
    expect(page.locator("#settings-save-btn")).to_be_focused()
    page.keyboard.press("Tab")
    expect(page.locator("#settings-close-btn")).to_be_focused()
    search, use = page.locator("#docs-browser-search"), page.locator("#docs-browser-use-btn")
    picker.click()
    expect(search).to_be_focused()
    expect(use).to_be_disabled()
    page.keyboard.press("Escape")
    expect(picker).to_be_focused()
    expect(page.locator("#settings-modal")).to_be_visible()
    picker.click()
    expect(search).to_be_focused()
    assert len(held) == 2
    held.pop().fulfill(json={"ok": True, "path": "/documents", "directories": []})
    expect(use).to_be_enabled()
    held.pop().fulfill(json={"ok": True, "path": "/old", "directories": []})
    use.press("Tab")
    expect(page.locator("#docs-browser-close-btn")).to_be_focused()
    page.keyboard.press("Shift+Tab")
    expect(use).to_be_focused()
    use.press("Enter")
    expect(picker).to_be_focused()
    expect(page.locator("#settings-docs-path")).to_have_value("/documents")
    page.keyboard.press("Escape")
    expect(opener).to_be_focused()
    open_settings(page, "models")
    expect(page.locator("#settings-docs-path")).not_to_have_value("/documents")
    expect(page.locator("#active-answer-model")).to_have_text(page.locator("#model").input_value())
    for kind, catalog, items in (
        ("answer", "answer-catalog", "recommended-models-list"),
        ("search", "embedding-catalog", "recommended-embedding-models-list"),
    ):
        page.locator(f"[data-model-section={kind}]").click()
        expect(page.locator(f"#{items}")).to_be_hidden()
        page.locator(f"#{catalog} summary").click()
        expect(page.locator(f"#{items}")).to_be_visible()
        page.locator(".settings-body").evaluate("el => el.scrollTop = el.scrollHeight")
        for action in ("save", "cancel"):
            expect(page.locator(f"#settings-{action}-btn")).to_be_in_viewport(ratio=1)
        assert page.locator(".settings-body").evaluate("el => el.scrollWidth <= el.clientWidth")
    page.locator("#settings-cancel-btn").click()
    expect(opener).to_be_focused()
    assert not posts


@pytest.mark.parametrize("web_settings", ["ru"], indirect=True)
def test_web_model_refresh_restores_the_first_question(web_settings, server, monkeypatch):
    page, posts = web_settings
    page.set_viewport_size({"width": 360, "height": 780})
    available = []
    monkeypatch.setattr(main, "get_ollama_models", lambda: available)
    page.reload(wait_until="networkidle")
    question = page.locator("#question")
    question.fill("Когда сдать отчёт?")
    ask = page.locator("#ask-btn")
    assert page.locator("#model").is_disabled() and ask.is_disabled()
    expect(page.locator("#model-status")).to_have_text(main.translate("models_no_installed", "ru"))

    def unavailable():
        raise OSError("PRIVATE catalogue error")

    with monkeypatch.context() as offline:
        offline.setattr(main, "fetch_ollama_model_inventory", unavailable)
        with page.expect_response("**" + PROFILE):
            page.locator("#model-manager-open").click()
        expect(page.locator("#models-refresh-btn")).to_be_in_viewport()
        expect(page.locator("#installed-models-list .models-empty")).to_have_text(
            main.translate("models_unavailable", "ru")
        )
        expect(page.locator('#recommended-models-list [data-model-action="pull-model"]')).to_have_count(0)
        assert "PRIVATE catalogue error" not in page.content()
    available.append(WEB_ROLE["default_model"])
    with page.expect_response("**/api/models/data"):
        page.locator("#models-refresh-btn").click()
    expect(page.locator("#installed-models-list")).to_contain_text(available[0])
    page.locator("#settings-close-btn").click()
    expect(page.locator("#model")).to_have_value(available[0], timeout=1500)
    expect(page.locator("#model-hidden")).to_have_value(available[0])
    expect(question).to_have_value("Когда сдать отчёт?")
    assert ask.is_enabled() and not posts and not server.prompts
    ask.click()
    expect(page.locator("#answer")).to_have_value("Отчёт нужно сдать к пятнице.")
    assert len(server.prompts) == 1 and server.prompts[0]["model"] == available[0]


@pytest.mark.parametrize("web_settings", ["ru"], indirect=True)
def test_web_retry_model_list_without_reloading_or_submitting(web_settings, server):
    page, posts = web_settings
    page.set_viewport_size({"width": 360, "height": 780})
    page.route("**/api/models", lambda route: route.abort(), times=1)
    page.reload(wait_until="networkidle")
    question = page.locator("#question")
    question.fill("Когда сдать отчёт?")
    ask = page.locator("#ask-btn")
    assert ask.is_disabled()
    expect(page.locator("#model-status")).to_have_text(main.translate("models_unavailable", "ru"))
    retry = page.locator("#settings-card").get_by_role("button", name=main.translate("models_refresh", "ru"))
    expect(retry).to_be_visible()
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    page.route("**/api/models", lambda route: route.fulfill(status=503, body="PRIVATE_FAILURE"), times=1)
    with page.expect_response("**/api/models"):
        retry.click()
    expect(retry).to_be_enabled()
    assert "PRIVATE_FAILURE" not in page.content() and not page.locator("#alert-block .alert").count()
    with page.expect_response("**/api/models"):
        retry.click()
    expect(retry).to_be_hidden()
    expect(ask).to_be_enabled()
    expect(question).to_have_value("Когда сдать отчёт?")
    assert not server.prompts and not posts


@pytest.mark.parametrize("web_settings", ["en"], indirect=True)
def test_web_answer_language_selects_the_right_concise_prompt(web_settings, server):
    page, posts = web_settings
    open_settings(page, "general")
    page.locator("#settings-answer-language").select_option("ru")
    page.locator("#settings-role-style").select_option("concise")
    page.locator("#settings-save-btn").click()
    page.locator("#settings-modal").wait_for(state="hidden")
    page.locator("#question").fill("Когда сдать отчёт?")
    page.locator("#ask-btn").click()
    expect(page.locator("#answer")).to_have_value("Отчёт нужно сдать к пятнице.")
    assert len(server.prompts) == 1 and not posts
    assert server.prompts[0]["role_prompt"] == main.build_role_prompt("ru", "analyst", "concise")


@pytest.mark.parametrize("web_settings", ["en"], indirect=True)
def test_web_keeps_separate_instructions_when_switching_answer_languages(web_settings):
    page, posts = web_settings
    open_settings(page, "roles")
    prompt = page.locator("#settings-role-prompt-analyst")
    prompts = {"en": "Give the exact deadline.", "ru": "Начни с даты и времени."}
    for lang in ("en", "ru"):
        expect(prompt).to_have_value(main.get_role_prompt_defaults(lang)["analyst"], timeout=1000)
        prompt.fill(prompts[lang])
        page.locator("[data-settings-tab=general]").click()
        page.locator("#settings-answer-language").select_option("ru" if lang == "en" else "en")
        page.locator("[data-settings-tab=roles]").click()
    expect(prompt).to_have_value(prompts["en"])
    page.locator("#settings-save-btn").click()
    page.locator("#settings-modal").wait_for(state="hidden")
    page.reload(wait_until="networkidle")
    expect(page.locator("#custom-role-prompt-hidden")).to_have_value(prompts["en"])
    open_settings(page, "general")
    page.locator("#settings-answer-language").select_option("ru")
    page.locator("#settings-save-btn").click()
    expect(page.locator("#custom-role-prompt-hidden")).to_have_value(prompts["ru"])
    assert not posts


@pytest.mark.parametrize("web_settings", ["ru"], indirect=True)
def test_web_close_settings_keeps_the_chosen_model_and_language(web_settings, server):
    page, posts = web_settings
    open_settings(page, "models")
    page.locator(f'[data-model-action="set-default-model"][data-model-name="{MODEL}"]').click()
    page.locator("#settings-close-btn").click()
    page.locator("#model").select_option(WEB_ROLE["default_model"])
    question = page.locator("#question")
    question.fill("Когда сдать отчёт?")
    open_settings(page, "general")
    page.locator("#settings-answer-language").select_option("en")
    page.keyboard.press("Escape")
    page.locator("#settings-modal").wait_for(state="hidden")
    with page.expect_request("**/api/ask") as sent:
        page.locator("#ask-btn").click()
    data = parse_qs(sent.value.post_data)
    assert (data["model"][0], data["answer_language"][0]) == (WEB_ROLE["default_model"], "ru")
    expect(page.locator("#answer")).to_have_value("Отчёт нужно сдать к пятнице.")
    assert len(server.prompts) == 1 and not posts


@pytest.mark.parametrize("web_settings", ["ru"], indirect=True)
def test_browser_default_reports_storage_failure_and_keeps_matching_answer(web_settings):
    page, posts = web_settings
    page.locator("#question").fill("Когда сдать отчёт?")
    page.locator("#ask-btn").click()
    answer = page.locator("#answer")
    expect(answer).to_have_value("Отчёт нужно сдать к пятнице.")
    open_settings(page, "models")
    button = page.locator(f'[data-model-action="set-default-model"][data-model-name="{MODEL}"]')
    expect(button).to_have_text(main.translate("models_use_default", "ru"))
    expect(page.locator("#installed-models-list .model-badge")).to_have_text("По умолчанию в LocalRAG")
    page.evaluate("""() => {
        const save = Storage.prototype.setItem;
        Storage.prototype.setItem = () => { throw new DOMException('Full', 'QuotaExceededError'); };
        window.enableSave = () => { Storage.prototype.setItem = save; };
    }""")
    button.click()
    expect(button).to_be_focused()
    expect(button).to_have_text(main.translate("models_default_active", "ru"))
    error = page.locator("#settings-error")
    expect(error).to_have_text(main.translate("settings_browser_unavailable", "ru"))
    expect(error).to_be_visible()
    expect(answer).to_have_value("Отчёт нужно сдать к пятнице.")
    page.evaluate("window.enableSave()")
    button.click()
    expect(error).to_be_hidden()
    assert page.evaluate("JSON.parse(localStorage['localrag.settings.v1']).preferredModel") == MODEL
    page.locator('[data-model-action="set-default-model"]').last.click()
    expect(page.locator("#active-answer-model")).to_have_text(WEB_ROLE["default_model"])
    expect(answer).to_have_count(0)
    assert not posts


def test_web_role_round_trip(web_settings):
    page, posts = web_settings
    page.locator("#role-strip-card summary").click()
    page.locator("label[for=role-custom-editor]").click()
    assert page.locator("#answer-language-hidden").input_value() == "ru"
    assert page.locator("#model-hidden").input_value() == WEB_ROLE["default_model"]
    assert page.locator("#role-style-hidden").input_value() == "detailed"
    assert page.locator("#custom-role-prompt-hidden").input_value() == WEB_ROLE["prompt"]
    open_settings(page, "roles")
    page.locator("[data-custom-role-action=edit][data-custom-role-id=custom-editor]").click()
    assert page.locator("#custom-role-answer-language").input_value() == "ru"
    assert page.locator("#custom-role-default-model").input_value() == WEB_ROLE["default_model"]
    assert page.locator("#custom-role-default-style").input_value() == "detailed"
    page.locator("#custom-role-description").fill("After edit")
    page.locator("#custom-role-save-btn").click()
    page.locator("#settings-save-btn").click()
    page.locator("#settings-modal").wait_for(state="hidden")
    assert [path for path, _ in posts] == [PROFILE]
    assert main.get_server_custom_roles() == [{**WEB_ROLE, "description": "After edit"}]
    page.reload(wait_until="networkidle")
    open_settings(page, "roles")
    with page.expect_download() as download:
        page.locator("#custom-roles-export-btn").click()
    data = download.value.path().read_bytes()
    role, = json.loads(data)["custom_roles"]
    assert (role["answerLanguage"], role["defaultModel"], role["defaultStyle"]) == (
        "ru", WEB_ROLE["default_model"], "detailed",
    )
    page.once("dialog", lambda dialog: dialog.accept())
    page.locator("#custom-roles-reset-btn").click()
    page.locator("[data-custom-role-action=edit]").wait_for(state="detached")
    assert main.get_server_custom_roles() == []
    page.locator("#custom-roles-import-file").set_input_files({
        "name": "profile.json", "mimeType": "application/json", "buffer": data,
    })
    page.locator("[data-custom-role-action=edit]").wait_for()
    assert main.get_server_custom_roles() == [{**WEB_ROLE, "description": "After edit"}]


def test_web_apply_keeps_concurrent_role_update(web_settings):
    page, posts = web_settings
    open_settings(page, "models")
    page.locator("[data-model-section=search]").click()
    main.set_server_custom_roles([{**WEB_ROLE, "prompt": "Later update"}])
    page.locator("#settings-embedding-model-select").select_option("custom")
    page.locator("#settings-embedding-model-custom").fill("fixture/new")
    page.locator("#settings-save-btn").click()
    page.locator("#settings-modal").wait_for(state="hidden")
    assert posts == [("/api/runtime-config", {"embedding_model": "fixture/new"})]
    assert main.get_server_custom_roles()[0]["prompt"] == "Later update"


def test_web_status_refresh_keeps_the_open_role_editor(web_settings):
    page, posts = web_settings
    open_settings(page, "roles")
    page.locator("[data-custom-role-action=edit][data-custom-role-id=custom-editor]").click()
    editor = page.locator("#custom-role-prompt")
    editor.fill("Используй даты из документов и не пересказывай оглавление.")
    with page.expect_response("**/api/status"):
        page.evaluate("""() => {
            const card = document.querySelector('#status-card');
            card.dataset.beforeRefresh = 'true';
            htmx.trigger(card, 'refreshStatus');
        }""")
    page.locator("#status-card:not([data-before-refresh]):not(.htmx-settling)").wait_for()
    expect(editor).to_have_value("Используй даты из документов и не пересказывай оглавление.", timeout=1000)
    expect(page.locator("#custom-role-name")).to_have_value(WEB_ROLE["name"])
    assert not posts


def test_web_preserves_pending_model_while_editing_settings(web_settings):
    page, posts = web_settings
    open_settings(page, "models")
    page.locator("[data-model-section=search]").click()
    page.locator('[data-embedding-model-action=use][data-embedding-model-name="fixture/ready"]').click()
    page.locator("[data-settings-tab=general]").click()
    page.locator("#settings-answer-language").select_option("nl")
    assert page.locator("#settings-embedding-model-custom").input_value() == "fixture/ready"
    page.locator("[data-settings-tab=roles]").click()
    page.locator("#custom-roles-import-file").set_input_files({
        "name": "roles.json", "mimeType": "application/json",
        "buffer": json.dumps({"custom_roles": [{"name": "Обзор", "prompt": "One"}, WEB_ROLE]}).encode(),
    })
    page.locator("[data-custom-role-id=custom-role]").first.wait_for()
    assert main.get_server_custom_roles()[1]["answer_language"] == "ru"
    page.locator("#settings-save-btn").click()
    page.locator("#settings-modal").wait_for(state="hidden")
    assert [path for path, _ in posts] == [PROFILE, "/api/runtime-config"]
    assert posts[-1][1] == {"embedding_model": "fixture/ready"}


@pytest.mark.parametrize("web_settings", ["ru"], indirect=True)
@pytest.mark.parametrize("partial", [False, True])
def test_web_applies_one_confirmed_folder_and_model_change(web_settings, monkeypatch, partial):
    page, posts = web_settings
    active = page.locator(".docs-path").text_content()
    draft = r"C:\Reports & minutes"
    expected = {"docs_path": draft, "embedding_model": "fixture/search"}
    held, changes, operations = [], [], []

    def intercept(route):
        changes.append(route.request.post_data_json)
        held.append(route)

    page.route("**/api/runtime-config", intercept)
    page.locator("#question").fill("Когда сдать отчёт?")
    with page.expect_response("**" + PROFILE):
        page.locator("#folder-settings").click()
    folder = page.locator("#settings-docs-path")
    save = page.locator("#settings-save-btn")
    folder.fill(" ")
    save.click()
    expect(folder).to_be_focused()
    expect(page.locator("#settings-error")).to_have_text(main.translate("folder_required", "ru"))
    assert not posts and not changes
    folder.fill(draft)
    page.locator("#settings-answer-language").select_option("nl")
    page.locator("[data-settings-tab=models]").click()
    page.locator("[data-model-section=search]").click()
    page.locator("#settings-embedding-model-select").select_option("custom")
    page.locator("#settings-embedding-model-custom").fill("fixture/search")
    if partial:
        page.locator("[data-settings-tab=roles]").click()
        page.locator("[data-custom-role-action=edit]").click()
        page.locator("#custom-role-description").fill("Shared change")
        page.locator("#custom-role-save-btn").click()
    with page.expect_request("**/api/runtime-config"):
        save.click()
    expect(save).to_be_disabled()
    save.evaluate("el => el.click()")
    page.keyboard.press("Escape")
    expect(page.locator("#settings-modal")).to_be_visible()
    expect(page.locator("#active-folder")).to_have_text(active)
    expect(page.locator(".docs-path")).to_have_text(active)
    expect(page.locator("#answer-language-hidden")).to_have_value("ru")
    assert changes == [expected] and len(held) == 1
    if partial:
        held.pop().fulfill(status=503, content_type="text/plain", body="PRIVATE_FAILURE")
        expect(page.locator("#settings-error")).to_contain_text(main.translate("settings_roles_applied", "ru"))
        assert main.get_server_custom_roles()[0]["description"] == "Shared change"
        assert "PRIVATE_FAILURE" not in page.content()
        expect(folder).to_have_value(draft)
        expect(page.locator("#settings-embedding-model-custom")).to_have_value("fixture/search")
        expect(page.locator("#active-folder")).to_have_text(active)
        expect(page.locator("#answer-language-hidden")).to_have_value("ru")
        expect(page.locator("#settings-answer-language")).to_have_value("nl")
        with page.expect_request("**/api/runtime-config"):
            save.click()
        assert changes == [expected, expected] and len(held) == 1
    assert [path for path, _ in posts] == ([PROFILE] if partial else [])

    # Route the accepted attempt through the actual endpoint, with all
    # filesystem and index mutations replaced by in-memory counters.
    def apply(name, value):
        operations.append((name, value))
        return value

    monkeypatch.setattr(main, "set_docs_path", lambda name: apply("folder", name))
    monkeypatch.setattr(main, "set_embedding_model", lambda name: apply("model", name))
    monkeypatch.setattr(main, "run_reindex_job", lambda **kw: apply("reindex", kw["trigger"]))
    client = TestClient(main.app)
    try:
        result = client.post("/api/runtime-config", json=changes[-1])
    finally:
        client.close()
    assert result.status_code == 200 and result.json()["changed"]
    assert operations == [("folder", draft), ("model", "fixture/search"), ("reindex", "runtime_config_change")]
    monkeypatch.setattr(main, "get_docs_path_display", lambda: draft)
    monkeypatch.setattr(main, "get_index_status_meta", lambda: ("indexing", {"progress": 10}))
    held.pop().fulfill(json=result.json())
    expect(page.locator("#settings-modal")).to_be_hidden()
    expect(page.locator("#folder-settings")).to_be_focused()
    expect(page.locator(".docs-path")).to_have_text(draft)
    expect(page.locator(".status-progress-value")).to_have_text("10%")
    expect(page.locator("#answer-language-hidden")).to_have_value("nl")
    expect(page.locator("#question")).to_have_value("Когда сдать отчёт?")
    assert page.evaluate("JSON.parse(localStorage['localrag.settings.v1']).answerLanguage") == "nl"
    assert not held


def test_confirmed_folder_ignores_outdated_status(web_settings, monkeypatch):
    page, posts = web_settings
    path = r"C:\shared\New folder"
    status, question = page.locator("#status-card"), page.locator("#question")
    question.fill("When is the report due?")
    old = status.evaluate("card => card.outerHTML")
    pending = []
    page.route("**/api/status", lambda route: pending.append(route), times=1)
    with page.expect_request("**/api/status"):
        page.locator("#status-retry").click()
    assert len(pending) == 1

    # A slow reading of the old folder must not undo the newer, confirmed path.
    open_settings(page, "general")
    page.locator("#settings-docs-path").fill(path)
    monkeypatch.setattr(main, "get_docs_path_display", lambda: path)
    monkeypatch.setattr(main, "get_index_status_meta", lambda: ("indexing", {"progress": 30}))
    page.route("**/api/runtime-config", lambda route: route.fulfill(json={
        "ok": True, "changed": True, "docs_path": path,
    }), times=1)
    page.locator("#settings-save-btn").click()
    expect(page.locator("#settings-modal")).to_be_hidden()
    expect(page.locator(".docs-path")).to_have_text(path)
    pending.pop().fulfill(content_type="text/html; charset=utf-8", body=old)
    expect(status.locator(".status-progress-value")).to_have_text("30%", timeout=2200)
    expect(page.locator("#active-folder")).to_have_text(path)
    expect(page.locator(".docs-path")).to_have_text(path)
    expect(page.locator("#ask-btn")).to_be_disabled()
    expect(question).to_have_value("When is the report due?")
    expect(page.locator("#index-error")).to_be_hidden()
    assert not posts


def test_web_settings_fit_a_narrow_window_in_all_languages(web_settings):
    page, posts = web_settings
    page.set_viewport_size({"width": 320, "height": 660})
    for lang in ("ru", "nl", "he", "zh", "en"):
        page.locator("#language-switch").select_option(lang)
        page.locator(f'#app[data-lang="{lang}"]').wait_for()
        with page.expect_response("**" + PROFILE):
            page.locator("#settings-open-btn").click()
        page.locator("#installed-models-list article").first.wait_for(state="attached")
        for pane in ("general", "roles", "answer", "search"):
            tab = pane if pane in ("general", "roles") else "models"
            page.locator(f"[data-settings-tab={tab}]").click()
            if tab == "models":
                page.locator(f"[data-model-section={pane}]").click()
                page.locator(".settings-models-card:not([hidden]) .model-catalog summary").click()
            dimensions = page.locator(".settings-body").evaluate("""el => {
                el.scrollTop = el.scrollHeight;
                const footer = document.querySelector('.settings-footer').getBoundingClientRect();
                return [el.clientWidth, el.scrollWidth, el.clientHeight, footer.bottom, footer.right, footer.left];
            }""")
            client, scroll, height, bottom, right, left = dimensions
            assert scroll <= client + 1 and height >= 200, (lang, pane, dimensions)
            assert bottom <= 660 and 0 <= left < right <= 320, (lang, pane, dimensions)
        page.locator("#settings-cancel-btn").click()
    assert not posts


def test_web_profile_unchanged_on_invalid_apply(web_settings):
    page, posts = web_settings
    open_settings(page, "roles")
    original = main.SERVER_PROFILE_FILE.read_bytes()
    page.locator("[data-custom-role-action=edit]").click()
    page.locator("#custom-role-description").fill("Unsaved")
    page.locator("#custom-role-save-btn").click()
    page.locator("[data-settings-tab=models]").click()
    page.locator("[data-model-section=search]").click()
    page.locator("#settings-embedding-model-select").select_option("custom")
    page.locator("#settings-embedding-model-custom").fill(" ")
    page.locator("#settings-save-btn").click()
    expect(page.locator("#settings-error")).to_be_visible()
    expect(page.locator("#settings-embedding-model-custom")).to_be_focused()
    assert not posts and main.SERVER_PROFILE_FILE.read_bytes() == original
    assert page.locator("#settings-modal").is_visible()


def test_web_retry_after_failed_save_preserves_the_draft(web_settings, monkeypatch):
    page, posts = web_settings
    open_settings(page, "roles")
    original = main.SERVER_PROFILE_FILE.read_bytes()
    page.locator("[data-custom-role-action=edit]").click()
    page.locator("#custom-role-description").fill("Retry")
    page.locator("#custom-role-save-btn").click()
    page.locator("[data-settings-tab=models]").click()
    page.locator("[data-model-section=search]").click()
    page.locator("#settings-embedding-model-select").select_option("custom")
    page.locator("#settings-embedding-model-custom").fill("fixture/retry")

    def fail(_):
        raise OSError("PRIVATE_STORAGE_PATH")

    with monkeypatch.context() as patch:
        patch.setattr(main, "save_server_profile", fail)
        with page.expect_response("**" + PROFILE) as response:
            page.locator("#settings-save-btn").click()
        assert response.value.status == 500
        expect(page.locator("#settings-error")).to_be_visible()
    assert [path for path, _ in posts] == [PROFILE] and main.SERVER_PROFILE_FILE.read_bytes() == original
    assert "PRIVATE_STORAGE_PATH" not in page.content()
    assert page.locator("#settings-modal").is_visible()
    page.locator("#settings-save-btn").click()
    page.locator("#settings-modal").wait_for(state="hidden")
    assert main.get_server_custom_roles()[0]["description"] == "Retry"
    assert [path for path, _ in posts] == [PROFILE, PROFILE, "/api/runtime-config"]
    assert posts[0] == posts[1]
    assert posts[-1][1] == {"embedding_model": "fixture/retry"}


def test_web_rejects_partial_import(web_settings):
    page, posts = web_settings
    open_settings(page, "roles")
    original = main.SERVER_PROFILE_FILE.read_bytes()
    page.locator("#custom-roles-import-file").set_input_files({
        "name": "partial.json", "mimeType": "application/json",
        "buffer": json.dumps({"custom_roles": [{**WEB_ROLE, "name": "New"}, None]}).encode(),
    })
    page.locator("#alert-block .alert").wait_for()
    assert main.SERVER_PROFILE_FILE.read_bytes() == original
    assert not posts and page.locator("#alert-block .alert-error").count() == 1


def test_web_empty_import_requires_reset_confirmation(web_settings):
    page, posts = web_settings
    open_settings(page, "roles")
    original = main.SERVER_PROFILE_FILE.read_bytes()
    empty = {"name": "roles.json", "mimeType": "application/json", "buffer": b"[]"}
    field = page.locator("#custom-roles-import-file")
    page.once("dialog", lambda dialog: dialog.dismiss())
    with page.expect_event("dialog"):
        field.set_input_files(empty)
    page.wait_for_function("!document.querySelector('#custom-roles-import-file').value")
    assert not posts and main.SERVER_PROFILE_FILE.read_bytes() == original
    page.once("dialog", lambda dialog: dialog.accept())
    with page.expect_response("**" + PROFILE):
        field.set_input_files(empty)
    assert posts == [(PROFILE, {"custom_roles": []})]
    assert main.get_server_custom_roles() == []


def test_web_distinct_names_with_same_slug(web_settings):
    page, posts = web_settings
    open_settings(page, "roles")
    names = ["Бухгалтер", "Инженер", "A" * 70, "A" * 69 + "B"]
    for name in names:
        page.locator("#custom-role-clear-btn").click()
        page.locator("#custom-role-name").fill(name)
        page.locator("#custom-role-prompt").fill("Prompt for " + name)
        page.locator("#custom-role-save-btn").click()
    assert page.locator("[data-custom-role-action=edit]").count() == 1 + len(names)
    page.locator("#settings-save-btn").click()
    page.locator("#settings-modal").wait_for(state="hidden")
    roles = main.get_server_custom_roles()
    assert [role["name"] for role in roles] == [WEB_ROLE["name"], *names]
    assert len({role["id"] for role in roles}) == len(roles)
