"""Validate Web JSON and read the fields emitted by /api/ask without importing the app."""
from __future__ import annotations

import json
import math
import re
from html import unescape
from html.parser import HTMLParser
from pathlib import PureWindowsPath
from typing import Any


class WebResponseError(ValueError):
    """Only fixed messages may enter a collection report."""


def normalize_host_path(value: str) -> str:
    path = value.strip().replace("\\", "/")
    # Drive and UNC paths come from the Windows host, including on Docker Desktop.
    if PureWindowsPath(path).is_absolute():
        return PureWindowsPath(path).as_posix().casefold()
    return path.rstrip("/") or "/"


def web_app_identity(app: object) -> dict[str, str]:
    """Compare the stable fields exposed by health.app and meta, including their presence."""
    if not isinstance(app, dict):
        raise WebResponseError("Invalid Web application metadata")
    # embedding_runtime can change as the same model finishes loading.
    fields = ("service_name", "app_env", "app_instance_id", "app_release", "version",
              "build_date_utc", "embedding_model", "default_model", "docs_path")
    identity = {key: app[key] for key in fields if key in app}
    if any(not isinstance(value, str) or not value.strip() for value in identity.values()):
        raise WebResponseError("Invalid Web application identity")
    if "model_apis" in app:
        hosts = app["model_apis"]
        if not isinstance(hosts, dict) or set(hosts) != {"answer", "embedding"}:
            raise WebResponseError("Invalid Web application model API settings")
        for role, host in hosts.items():
            # An empty host is an explicit local choice. Older versions omit the object.
            if not isinstance(host, str) or any(c.isspace() or not c.isprintable() for c in host):
                raise WebResponseError("Invalid Web application model API host")
            identity[f"{role}_api_host"] = host
    if "docs_path" in identity:
        identity["docs_path"] = normalize_host_path(identity["docs_path"])
    return identity


def decode_web_json(raw: bytes) -> Any:
    def pairs(items):
        result = {}
        for key, value in items:
            if key in result:
                raise WebResponseError("duplicate JSON key")
            result[key] = value
        return result

    def finite(token: str) -> float:
        value = float(token)
        if not math.isfinite(value):
            raise WebResponseError("nonfinite JSON number")
        return value

    try:
        return json.loads(raw.decode("utf-8"), object_pairs_hook=pairs, parse_float=finite, parse_constant=finite)
    except WebResponseError:
        raise
    except (ValueError, RecursionError):
        raise WebResponseError("Invalid Web JSON") from None


def valid_web_model_name(value: object) -> bool:
    # Match main.normalize_model_name without importing the application. The
    # exact tag in a binding must survive the form's whitespace trim unchanged.
    return isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9._:/-]+", value) is not None


def require_installed_model(raw: bytes, requested: str, *, require_default: bool = False) -> None:
    """Reject inventories that would let the Web form silently select a fallback."""
    catalog = decode_web_json(raw)
    if not isinstance(catalog, dict) or catalog.get("ok") is not True:
        raise WebResponseError("Web model inventory unavailable")
    installed = catalog.get("installed")
    if not isinstance(installed, list):
        raise WebResponseError("Invalid Web model inventory")
    names = set()
    for item in installed:
        name = item.get("name") if isinstance(item, dict) else None
        if not isinstance(name, str) or not name or name != name.strip() or name in names:
            raise WebResponseError("Invalid Web model inventory")
        names.add(name)
    if not valid_web_model_name(requested):
        raise WebResponseError("Invalid Web model name")
    if requested not in names:
        raise WebResponseError("Expected model is not installed")
    if require_default and catalog.get("default_model") != requested:
        raise WebResponseError("Installed default model mismatch")


def parse_web_health(raw: bytes, min_documents: int = 1) -> tuple[dict[str, Any], bool]:
    """Distinguish a valid index still loading from an invalid health response."""
    payload = decode_web_json(raw)
    if not isinstance(payload, dict) or payload.get("ok") is not True:
        raise WebResponseError("Invalid or unsuccessful Web health response")
    index = payload.get("index")
    if (not isinstance(index, dict) or type(index.get("ready")) is not bool
            or not isinstance(index.get("status"), str) or type(index.get("documents")) is not int
            or index["documents"] < 0):
        raise WebResponseError("Invalid Web index readiness response")
    ready = (index["ready"] and index["status"] in {"ready_ask", "ready_loaded"}
             and index["documents"] >= max(1, min_documents))
    return payload, ready


class _FormParser(HTMLParser):
    # The form HTML-escapes both fields. Keep their contents raw until the end
    # tag so Python versions with different TEXTAREA handling decode them once.
    CDATA_CONTENT_ELEMENTS = (*HTMLParser.CDATA_CONTENT_ELEMENTS, "title", "textarea", "pre")

    def __init__(self):
        super().__init__()
        self.answer: str | None = None
        self.contexts: list[str] = []
        self.field: str | None = None
        self.parts: list[str] = []

    def handle_starttag(self, tag, attrs):
        if tag not in ("textarea", "pre"):
            return
        fields = dict(attrs)
        if len(fields) != len(attrs):
            raise WebResponseError("duplicate Web field attribute")
        if tag == "textarea":
            if fields.get("id") != "answer":
                return
            if self.answer is not None:
                raise WebResponseError("duplicate Web answer")
            if "error" in (fields.get("class") or "").split():
                raise WebResponseError("Web form reported an error")
        elif any(name.startswith("data-localrag-") for name in fields):
            # Private typed records need their own binding and cannot serve
            # as legacy first-line source declarations.
            raise WebResponseError("unsupported structured Web source")
        self.field = tag

    def handle_startendtag(self, tag, attrs):
        if tag in ("textarea", "pre"):
            raise WebResponseError("self-closing Web field")

    def handle_data(self, data):
        if self.field is not None:
            self.parts.append(data)

    def handle_endtag(self, tag):
        if self.field is None:
            return
        raw = "".join(self.parts)
        if tag != self.field or "<" in raw:
            raise WebResponseError("unexpected markup in Web field")
        value = unescape(raw)
        if tag == "textarea":
            self.answer = value.strip()
        elif value.strip():
            # The first physical line identifies the source. Never discard a
            # blank line or indentation before the v2 consumer checks it.
            self.contexts.append(value)
        self.field = None
        self.parts.clear()


def parse_web_response(fragment: str) -> tuple[str, list[str]]:
    parser = _FormParser()
    try:
        parser.feed(fragment)
        parser.close()
    except AssertionError:
        # Older HTMLParser versions raise on invalid declarations.
        raise WebResponseError("invalid Web markup") from None
    if parser.field is not None:
        raise WebResponseError("incomplete Web field")
    if not parser.answer:
        raise WebResponseError("missing or empty Web answer")
    return parser.answer, parser.contexts
