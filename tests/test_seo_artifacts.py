import json
import re
import xml.etree.ElementTree as ET
from contextlib import closing

import pytest
from fastapi.testclient import TestClient

import main


@pytest.fixture
def client():
    with closing(TestClient(main.app)) as session:
        yield session


def extract_json_ld(html_text: str) -> dict:
    match = re.search(
        r'<script type="application/ld\+json">(?P<payload>.*?)</script>',
        html_text,
        flags=re.DOTALL,
    )
    assert match, "JSON-LD script tag is missing"
    return json.loads(match.group("payload"))


def test_index_page_renders_localized_seo_metadata_and_schema(client):
    client.cookies.set("lang", "ru")
    resp = client.get("/")

    assert resp.status_code == 200
    assert resp.headers["X-Robots-Tag"] == "noindex,follow"
    assert '<html lang="ru" dir="ltr">' in resp.text
    assert "<title>Локальный ИИ-поиск по документам - LocalRAG</title>" in resp.text
    assert '<meta name="robots" content="noindex,follow">' in resp.text
    assert '<link rel="canonical" href="https://localrag.dev/">' in resp.text
    assert '<meta property="og:locale" content="ru_RU">' in resp.text
    assert "Проверяйте ответы по найденным фрагментам источников" in resp.text

    schema = extract_json_ld(resp.text)
    assert schema["@type"] == "SoftwareApplication"
    assert schema["name"] == "LocalRAG"
    assert schema["url"] == "https://localrag.dev/"
    assert schema["softwareVersion"] == main.APP_VERSION
    assert schema["inLanguage"] == "ru"
    assert "aggregateRating" not in schema
    assert "offers" not in schema
    assert any("FAISS retrieval" in item for item in schema["featureList"])


def test_index_page_sets_hebrew_lang_and_direction(client):
    client.cookies.set("lang", "he")
    resp = client.get("/")

    assert resp.status_code == 200
    assert '<html lang="he" dir="rtl">' in resp.text
    assert '<meta property="og:locale" content="he_IL">' in resp.text


@pytest.mark.parametrize(("cookie", "lang", "html_lang", "direction"), [
    ("HE", "he", "he", "rtl"),
    ("RU", "ru", "ru", "ltr"),
    ("zh", "zh", "zh-CN", "ltr"),
    ("nl", "nl", "nl", "ltr"),
    ("unknown", "en", "en", "ltr"),
])
def test_language_cookie_agrees_with_page_and_controls(client, cookie, lang, html_lang, direction):
    resp = client.get("/", headers={"Cookie": f"lang={cookie}"})
    assert resp.status_code == 200
    assert f'<html lang="{html_lang}" dir="{direction}">' in resp.text
    assert extract_json_ld(resp.text)["inLanguage"] == html_lang
    assert re.search(rf'<div id="app"\s+lang="{html_lang}"', resp.text)
    assert f'data-current-lang="{lang}" data-dir="{direction}"' in resp.text
    assert f'data-lang="{lang}"' in resp.text
    assert main.load_translations(lang)["loading_generic"] in resp.text
    assert resp.cookies["lang"] == lang


def test_language_switch_distinguishes_chinese_page_tag_and_cookie(client):
    resp = client.post("/api/lang_switch", data={"lang": "zh"})
    assert resp.status_code == 200
    assert re.search(r'<div id="app"\s+lang="zh-CN"', resp.text)
    assert 'data-lang="zh"' in resp.text
    assert resp.cookies["lang"] == "zh"


@pytest.mark.parametrize(("method", "path", "key"), [
    ("POST", "/api/ask", "empty_question"),
    ("GET", "/api/history", "history_empty"),
    ("POST", "/api/history/clear", "history_empty"),
])
def test_web_fragments_use_the_same_language_as_the_page(client, method, path, key):
    resp = client.request(method, path, headers={"Cookie": "lang=RU"})
    assert resp.status_code == 200
    assert resp.cookies["lang"] == "ru"
    assert main.load_translations("ru")[key] in resp.text


def test_status_uses_default_language_for_an_unknown_cookie(client, monkeypatch):
    monkeypatch.setattr(main, "get_indexed_file_count", lambda: 1)
    resp = client.get("/api/status", headers={"Cookie": "lang=unknown"})
    assert resp.status_code == 200
    assert "Current documents folder contains 1 file:" in resp.text


def test_unsupported_language_uses_default_even_if_an_extra_catalog_exists(tmp_path, monkeypatch):
    monkeypatch.setattr(main, "LOCALES_DIR", tmp_path)
    (tmp_path / "en.json").write_text('{"label": "default"}', encoding="utf-8")
    (tmp_path / "other.json").write_text('{"label": "extra"}', encoding="utf-8")
    (tmp_path / "ru.json").write_text('{"label": "translation"}', encoding="utf-8")
    assert main.load_translations("other") == {"label": "default"}
    assert main.load_translations("RU") == {"label": "translation"}


def test_robots_and_sitemap_default_to_non_indexed_app_surface(client):
    robots = client.get("/robots.txt")
    sitemap = client.get("/sitemap.xml")

    assert robots.status_code == 200
    assert robots.headers["content-type"].startswith("text/plain")
    assert "User-agent: *" in robots.text
    assert "Disallow: /" in robots.text
    assert "Sitemap:" not in robots.text

    assert sitemap.status_code == 200
    root = ET.fromstring(sitemap.text)
    namespace = {"sm": "http://www.sitemaps.org/schemas/sitemap/0.9"}
    assert root.findall("sm:url", namespace) == []


def test_indexed_seo_mode_exposes_root_in_robots_and_sitemap(client, monkeypatch):
    monkeypatch.setattr(main, "SEO_INDEX_APP", True)

    index = client.get("/")
    robots = client.get("/robots.txt")
    sitemap = client.get("/sitemap.xml")

    assert '<meta name="robots" content="index,follow">' in index.text
    assert '<html lang="en" dir="ltr">' in index.text
    assert index.headers["X-Robots-Tag"] == "index,follow"
    assert "Allow: /" in robots.text
    assert "Disallow: /api/" in robots.text
    assert "Disallow: /docs" in robots.text
    assert "Sitemap: https://localrag.dev/sitemap.xml" in robots.text

    root = ET.fromstring(sitemap.text)
    namespace = {"sm": "http://www.sitemaps.org/schemas/sitemap/0.9"}
    urls = root.findall("sm:url", namespace)
    assert len(urls) == 1
    assert urls[0].find("sm:loc", namespace).text == "https://localrag.dev/"
