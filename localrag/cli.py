"""LocalRAG HTTP client. Importing this module never imports the server or ML stack."""
from __future__ import annotations

import argparse
import hashlib
from http.client import HTTPException
import importlib.util
import json
import math
import os
import re
import secrets
from pathlib import Path, PureWindowsPath
import socket
import stat
import sys
from typing import Any
from urllib import error, parse, request


class CLIError(Exception):
    def __init__(self, code: str, message: str, exit_code: int = 2,
                 request_id: str | None = None, retryable: bool = False):
        super().__init__(message)
        self.exit_code = exit_code
        self.payload = {"error": {"code": code, "message": message,
                                  "request_id": request_id, "retryable": retryable}}


class NoRedirect(request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        # A redirect must never forward a Bearer key to another origin.
        return None


def positive_timeout(value: str | int | float) -> float:
    if isinstance(value, bool) or not isinstance(value, (str, int, float)):
        raise CLIError("invalid_config", "Timeout must be a string or number.")
    try:
        number = float(value)
    except (ValueError, OverflowError):
        raise CLIError("invalid_config", "Timeout must be a positive finite number.") from None
    if not math.isfinite(number) or number <= 0:
        raise CLIError("invalid_config", "Timeout must be a positive finite number.")
    return number


def protected_read(path: Path) -> str:
    try:
        if os.name != "nt" and stat.S_IMODE(path.stat().st_mode) & 0o077:
            raise CLIError("unsafe_permissions", "Secret/config file must have mode 0600 or stricter.")
        return path.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeError):
        raise CLIError("invalid_config", "Cannot read the configured secret/config file.") from None


def default_config_path() -> Path:
    configured = os.environ.get("LOCALRAG_CLIENT_CONFIG")
    if configured:
        return Path(configured)
    return Path.home() / ".config/localrag/client.json"


def _unique_fields(pairs):
    # Reject ambiguity before config precedence or response validation.
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("Repeated JSON field")
    return fields


def client_config_path(args) -> Path:
    selected = getattr(args, "config", None)
    return (Path(selected) if selected is not None else default_config_path()).expanduser()


def command_key_path(path: Path) -> Path:
    # CLI paths start at the caller's directory, even with a separate --config.
    try:
        return path.expanduser().absolute()
    except (OSError, RuntimeError):
        raise CLIError("invalid_config", "Cannot determine the key file path.") from None


def load_config(args) -> dict[str, Any]:
    path = client_config_path(args)
    config: dict[str, Any] = {}
    if path.exists():
        try:
            config = json.loads(protected_read(path), object_pairs_hook=_unique_fields)
            if not isinstance(config, dict) or set(config) - {"server", "timeout", "api_key", "api_key_file"}:
                raise ValueError()
        except (ValueError, TypeError, RecursionError):
            raise CLIError("invalid_config", "Client config must be a JSON object with supported fields.") from None
    elif args.config is not None and not (args.command == "init" and args.output is None):
        # An explicit input must exist even when its path happens to match
        # the default. Only init without --output creates the selected profile.
        raise CLIError("invalid_config", "Client config file does not exist.")
    # Validate the file schema before precedence can hide malformed field types.
    # Strings/finite numeric values retain their existing effective-value rules.
    for field in ("server", "api_key", "api_key_file"):
        if field in config and not isinstance(config[field], str):
            raise CLIError("invalid_config", f"Client config field '{field}' must be a string.")
    if "timeout" in config and (isinstance(config["timeout"], bool)
                                or not isinstance(config["timeout"], (str, int, float))):
        raise CLIError("invalid_config", "Client config field 'timeout' must be a string or number.")
    server = args.server or os.environ.get("LOCALRAG_SERVER") or config.get("server") or "http://127.0.0.1:7860"
    try:
        url = parse.urlsplit(server)
        valid = (url.scheme in {"http", "https"} and url.hostname and not url.username
                 and not url.password and not url.query and not url.fragment)
        url.port  # Validate port without echoing a potentially secret URL.
    except (TypeError, ValueError):
        valid = False
    if not valid or any(c.isspace() for c in server):
        raise CLIError("invalid_config", "Server must be an HTTP(S) URL without credentials, query or fragment.")
    timeout = positive_timeout(args.timeout if args.timeout is not None else
                               os.environ.get("LOCALRAG_TIMEOUT", config.get("timeout", 360)))
    # Neither profile creation nor a public readiness check needs a key file.
    # Retain inline tokens only for redaction and request ID checks.
    key = os.environ.get("LOCALRAG_API_KEY")
    if args.command in ("status", "init"):
        key = key or config.get("api_key")
    else:
        if args.key_file is not None:
            key = protected_read(command_key_path(args.key_file))
        elif key is None:
            key_file = os.environ.get("LOCALRAG_API_KEY_FILE") or config.get("api_key_file")
            key = protected_read(path.parent / Path(key_file).expanduser()) if key_file else config.get("api_key")
        if key is not None and (not key or any(not 33 <= ord(c) <= 126 for c in key)):
            raise CLIError("invalid_config", "API key must be a non-empty printable ASCII token without whitespace.")
    request_id = args.request_id
    if request_id is not None and not safe_token(request_id, key, 128, "-_."):
        raise CLIError("invalid_request_id", "Use a non-sensitive request ID with 1–128 ASCII letters, digits, '-', '_' or '.'.")
    return {"server": server.rstrip("/"), "timeout": timeout, "api_key": key, "request_id": request_id}


def _safe_display(value, key, limit):
    if not isinstance(value, str) or not 0 < len(value) <= limit or not value.isprintable():
        return False
    if key:
        if key in value:
            return False
        if len(value) >= 64 and key.isascii() and hashlib.sha256(key.encode()).hexdigest() in value.lower():
            return False
    return True


def safe_token(value, key, limit, punctuation):
    return _safe_display(value, key, limit) and all(c.isascii() and (c.isalnum() or c in punctuation) for c in value)


# Only use local text for known combinations. Proxies may send unrelated error bodies.
QUERY_ERRORS = {
    (403, "model_forbidden"): "This model is not allowed. Check 'localrag models list' for permitted names.",
    (503, "index_not_ready"): ("The document index is not ready. Check 'localrag index status'. "
                                "If it reports ready, check access to the documents folder on the server."),
    (503, "model_unavailable"): "No matching model is available. Check 'localrag models list'.",
    (503, "dependency_unavailable"): "The model service could not complete the request. Check 'localrag models list'.",
    (504, "query_timeout"): "The answer timed out. The server may still be processing your question.",
}

INDEX_HINTS = {
    "loading": "The server is preparing the document index. Wait for startup to finish.",
    "indexing": "The server is indexing documents. Wait for indexing to finish.",
    "no_documents": "No documents found. Check the documents folder and its mount before rebuilding.",
    "changes_detected": "A document has changed. Ask an administrator to run 'localrag index rebuild'.",
    "build_failed": "Index build failed. Check document access and the embedding model.",
    "saved_failed": "Saving the index failed. Check free space and write permissions on the index volume.",
}


ANSWER_LANGUAGES = "en, ru, nl, zh or he"
ROLE_STYLES = "concise, balanced or detailed"


def _query_validation_hint(query):
    """Suggest fixes from submitted options without echoing the question or server error."""
    question = query.get("question")
    if not isinstance(question, str) or not question.strip() or len(question) > 8000:
        return "Ask a non-empty question of at most 8000 characters. The server may set a lower limit."
    hints = []
    if "answer_language" in query:
        hints.append(f"Use --language {ANSWER_LANGUAGES}.")
    if "role_style" in query:
        hints.append(f"Use --role-style {ROLE_STYLES}.")
    if "role" in query:
        hints.append("Choose a --role ID from 'localrag roles list'.")
    if "model" in query:
        hints.append("Check --model against 'localrag models list'.")
    if "top_k" in query:
        hints.append("Use --top-k 1-50 or omit it for the server default.")
    return "Question rejected. " + (" ".join(hints) or "Try a shorter question. See 'localrag ask --help'.")


class HTTPClient:
    def __init__(self, config, opener=None):
        self.config = config
        self.opener = opener

    def call(self, method: str, path: str, payload=None, *, auth=True, expected_status=200):
        key = self.config["api_key"]
        if auth and not key:
            raise CLIError("missing_api_key", "Set LOCALRAG_API_KEY or use a protected API-key file.", 3)
        headers = {"Accept": "application/json"}
        if auth:
            headers["Authorization"] = "Bearer " + key
        request_id = self.config["request_id"]
        if method == "GET":
            headers["Cache-Control"] = "no-cache, no-store"
            if request_id is None:
                request_id = secrets.token_urlsafe(24)
                while key and key in request_id:
                    request_id = secrets.token_urlsafe(24)
        if request_id:
            headers["X-Request-ID"] = request_id
        body = None
        if payload is not None:
            headers["Content-Type"] = "application/json"
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        req = request.Request(self.config["server"] + path, data=body, headers=headers, method=method)
        try:
            opener = self.opener or request.build_opener(NoRedirect())
            try:
                response = opener.open(req, timeout=self.config["timeout"])
            except OverflowError:
                raise CLIError("invalid_config", "HTTP timeout exceeds this platform's supported range.", 2,
                               request_id) from None
            with response:
                # Injected byte streams used by offline clients may have no HTTP status.
                if getattr(response, "status", expected_status) != expected_status:
                    raise CLIError("invalid_response", "Unexpected HTTP success status; check server state before retrying.",
                                   4, request_id)
                # The poll header identifies this read. The job body keeps the
                # original submission ID, even when the job has changed state.
                reply_headers = getattr(response, "headers", None)
                if (method == "GET" and reply_headers is not None
                        and self.header_values(reply_headers, "X-Request-ID") != [request_id]):
                    raise CLIError("invalid_response", "Server did not confirm the current request.", 4, request_id)
                receipt = expected_status == 202
                data = self.decode(response.read(), request_id=request_id, receipt=receipt)
                if receipt or path == "/api/v1/query":
                    self.check_response_id(reply_headers, data, receipt=receipt)
                return data
        except error.HTTPError as exc:
            retryable = exc.code in {429, 503, 504}
            exit_code = 3 if exc.code in {401, 403} else 5 if retryable else 4
            code = {401: "unauthorized", 403: "forbidden", 429: "queue_full", 503: "not_ready", 504: "timeout"}.get(exc.code, "http_error")
            # Only use stable fields. Do not echo arbitrary proxy HTML, URLs or exception strings.
            messages = {401: "API key was rejected.", 403: "Key permissions or server policy reject this operation.",
                        404: "Resource was not found.", 409: "Operation conflicts with active work or protected server settings.",
                        413: "Request exceeds the server body limit.", 422: "Request does not match the server schema; check command options.",
                        429: "Server queue is full.", 503: "Server dependencies are not ready.",
                        504: "Server operation timed out.", 500: "Server encountered an internal error; check operator logs using the request ID."}
            header_id = exc.headers.get("X-Request-ID") if exc.headers is not None else None
            if safe_token(header_id, key, 128, "-_."):
                request_id = header_id
            try:
                data = self.decode(exc.read())
                err = data.get("error", {}) if isinstance(data, dict) else {}
                if not isinstance(err, dict):
                    err = {}
                candidate = err.get("code")
                if safe_token(candidate, key, 64, "_"):
                    code = candidate
                candidate_id = err.get("request_id")
                if safe_token(candidate_id, key, 128, "-_."):
                    request_id = candidate_id
                # Only a transient v1 conflict can add a retry hint. A protected
                # model uses the same HTTP status and code. Never replay a request.
                if err.get("retryable") is False:
                    retryable = False
                elif exc.code == 409 and code == "operation_conflict" and err.get("retryable") is True:
                    retryable = True
                    messages[409] = "Another operation is active. Wait for it to finish before resubmitting."
                    if path in {"/api/v1/admin/models/pull", "/api/v1/index/rebuild"}:
                        messages[409] += " On first startup, check 'localrag index status' for loading or indexing."
            except (CLIError, HTTPException, OSError, OverflowError):
                # The status and headers are still useful when a proxy's error
                # body is malformed or interrupted. Do not retry an uncertain POST.
                pass
            finally:
                exc.close()
            message = messages.get(exc.code, f"Server returned HTTP {exc.code}.")
            if path == "/api/v1/query":
                message = QUERY_ERRORS.get((exc.code, code), message)
                if exc.code == 422 and code == "validation_error" and isinstance(payload, dict):
                    message = _query_validation_hint(payload)
                if exc.code == 503 and code == "index_not_ready":
                    states = self.header_values(exc.headers, "X-LocalRAG-Index-Status")
                    if len(states) == 1 and states[0] in INDEX_HINTS:
                        message = INDEX_HINTS[states[0]] + " Check 'localrag index status'."
            elif path == "/health/ready" and exc.code == 503 and code == "not_ready":
                message = "Server not ready. With a query key, check 'localrag index status' and 'localrag models list'."
            elif path == "/api/v1/models" and exc.code == 503 and code == "dependency_unavailable":
                message = "The server could not read the model list. Check the server's connection to Ollama or the configured model API."
            elif path.startswith("/api/v1/admin/models/") and exc.code == 403 and code == "model_changes_disabled":
                message = "Model changes are disabled on this server. Check 'localrag models list' for available models."
            elif path.startswith("/api/v1/jobs/"):
                if exc.code == 403 and code == "forbidden":
                    message = ("Job status requires an admin key. Use --key-file with 'localrag jobs get' "
                               "and check that administrative access is enabled.")
                elif exc.code == 404 and code == "not_found":
                    message = ("Job not found. Check the server and job ID. A restart clears job history. "
                               "Check 'localrag index status' or 'localrag models list' before resubmitting.")
            raise CLIError(code, message, exit_code, request_id, retryable) from None
        except (TimeoutError, socket.timeout):
            message = "HTTP request timed out. Check job status before retrying an admin action."
            if path == "/api/v1/query":
                message = ("The client timed out. The server may still be processing your question. "
                           "Use a longer --timeout for a future request.")
            raise CLIError("timeout", message, 5, request_id, True) from None
        except (HTTPException, OverflowError):
            message = "HTTP exchange did not complete. Check job status before retrying an admin action."
            if path == "/api/v1/query":
                message = "Could not read the full reply. The server may still be processing your question."
            raise CLIError("connection_error", message, 5, request_id, True) from None
        except (error.URLError, OSError):
            raise CLIError("connection_error", "Cannot reach LocalRAG Server; check address and connectivity.", 5,
                           request_id, True) from None

    @staticmethod
    def header_values(headers, name):
        if headers is None:
            return []
        if hasattr(headers, "get_all"):
            return headers.get_all(name, [])
        return [value for key, value in headers.items() if key.lower() == name.lower()]

    def check_response_id(self, headers, data, *, receipt):
        # A raw stream supplied by an embedded caller has no HTTP metadata.
        # Without a client or server ID, older replies can omit both fields.
        request_id = self.config["request_id"]
        expected = request_id if headers is not None else None
        ids = self.header_values(headers, "X-Request-ID")
        if not isinstance(data, dict) or (not expected and not ids and "request_id" not in data):
            return
        returned = data.get("request_id")
        if (not safe_token(returned, self.config["api_key"], 128, "-_.:/=")
                or (ids and ids != [returned])
                or (expected and expected != returned)):
            message = ("Invalid job receipt; check server state before retrying." if receipt
                       else "Server returned an invalid query response.")
            raise CLIError("invalid_response", message, 4, request_id)

    @staticmethod
    def decode(body, *, request_id=None, receipt=False):
        def finite_float(raw):
            value = float(raw)
            if not math.isfinite(value):
                raise ValueError()
            return value

        def invalid_constant(_raw):
            raise ValueError()

        try:
            # Reject non-JSON constants and float overflow before either renderer
            # can expose an answer or emit NaN/Infinity as machine JSON.
            return json.loads(body, object_pairs_hook=_unique_fields,
                              parse_float=finite_float, parse_constant=invalid_constant)
        except (ValueError, UnicodeError, RecursionError):
            message = "Server returned an invalid JSON response."
            if receipt:
                message = "Invalid job receipt; check server state before retrying."
            raise CLIError("invalid_response", message, 4, request_id) from None


def _port(value: str) -> int:
    port = int(value)
    if not 1 <= port <= 65535:
        raise CLIError("usage_error", "Port must be between 1 and 65535.")
    return port


class Parser(argparse.ArgumentParser):
    def error(self, message):
        # argparse's default includes raw arguments (including accidental secrets).
        raise CLIError("usage_error", f"Invalid command arguments. Run '{self.prog} --help'.")


def parser() -> Parser:
    common = Parser(add_help=False)
    common.add_argument("--server", default=argparse.SUPPRESS, help="Override the server URL for this command")
    common.add_argument("--json", action="store_true", default=argparse.SUPPRESS,
                        help="Print one JSON document, including on error")
    common.add_argument("--timeout", type=str, default=argparse.SUPPRESS)
    common.add_argument("--request-id", default=argparse.SUPPRESS)
    common.add_argument("--config", default=argparse.SUPPRESS,
                        help="Client config file (created by init unless --output is given)")
    common.add_argument("--key-file", type=Path, default=argparse.SUPPRESS, metavar="PATH",
                        help="Use this key for one command. Select the destination with --server. "
                             "init saves the path. status ignores it.")
    root = Parser(prog="localrag", description=__doc__, parents=[common])
    commands = root.add_subparsers(dest="command", required=True)
    ask = commands.add_parser("ask", parents=[common], help="Ask the server about its document corpus")
    ask.add_argument("question", help="Question about your documents. Quote it if it contains spaces.")
    ask.add_argument("--model", help="Exact name from 'localrag models list'")
    ask.add_argument("--role", help="Role ID from 'localrag roles list' (defaults to analyst)")
    ask.add_argument("--role-style", help=f"Answer style ({ROLE_STYLES})")
    ask.add_argument("--language", dest="answer_language", metavar="CODE", help=f"Answer language ({ANSWER_LANGUAGES})")
    ask.add_argument("--top-k", type=int, metavar="N", help="Passage limit (1-50, subject to the server limit)")
    ask.add_argument("--no-sources", action="store_true", help="Hide citations while keeping the same search")
    commands.add_parser("status", parents=[common], help="Check public readiness without a key")
    help_text = {"index": "Check the document index or request a rebuild",
                 "jobs": "Check one admin job by ID",
                 "models": "List allowed models or request a model change",
                 "roles": "List roles, styles and languages",
                 "config": "Check client settings or read the server configuration"}
    for name, actions in {"index": ["status", "rebuild"], "jobs": ["get"],
                          "models": ["list", "pull", "delete"], "roles": ["list"],
                          "config": ["show", "validate"]}.items():
        group = commands.add_parser(name, parents=[common], help=help_text[name])
        sub = group.add_subparsers(dest="action", required=True)
        for action in actions:
            cmd = sub.add_parser(action, parents=[common])
            if name == "jobs":
                cmd.add_argument("job_id")
            if name == "models" and action in {"pull", "delete"}:
                cmd.add_argument("model")
    init = commands.add_parser("init", parents=[common], help="Create a protected client configuration")
    init.add_argument("--output", type=Path,
                      help="Create a separate config using the selected server and timeout")
    serve = commands.add_parser("serve", parents=[common], help="Launch server from a source checkout/container")
    serve.add_argument("--mode", choices=["web", "server", "api-only"], default="server")
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=_port, default=7860)
    server = commands.add_parser("server", parents=[common], help="Server initialization and launch")
    server_actions = server.add_subparsers(dest="action", required=True)
    server_init = server_actions.add_parser("init", parents=[common], help="Create keys and optionally configure Docker Desktop")
    server_init.add_argument("--directory", type=Path, default=Path("secrets"))
    pc = server_init.add_argument_group("New Docker Desktop installation (run from the project root)")
    pc.add_argument("--pc", type=Path, metavar="DOCUMENTS", help="Create .env.server for this document folder")
    pc.add_argument("--model", help="Answer model ID (Gemma 4 12B QAT for Ollama by default, required with --answer-api)")
    pc.add_argument("--answer-api", metavar="URL", help="Send questions and passages to this API instead of Ollama")
    pc.add_argument("--embedding-api", metavar="URL", help="Send document text and queries to this API for search")
    pc.add_argument("--embedding-model", metavar="ID", help="Exact search model ID for --embedding-api")
    pc.add_argument("--port", type=_port, help="Local port for the API (default 7860, use 7861 alongside Web)")
    pc.add_argument("--ollama-models", type=Path, metavar="DIR", help="Use existing blobs and manifests read-only")
    pc.add_argument("--e5-cache", type=Path, metavar="DIR",
                    help="Reuse multilingual E5 large offline from Web's hf_cache, a Hub folder or the E5 repository")
    pc.add_argument("--subnet", help="Optional unused Docker network, e.g. 10.252.0.0/28")
    server_launch = server_actions.add_parser("launch", parents=[common])
    server_launch.add_argument("--mode", choices=["web", "server", "api-only"], default="server")
    server_launch.add_argument("--host", default="127.0.0.1")
    server_launch.add_argument("--port", type=_port, default=7860)
    return root


def initialize(args, config):
    path = args.output.expanduser() if args.output is not None else client_config_path(args)
    key_file = "api-key"
    message = "Store the client key in the adjacent api-key file with private permissions."
    if args.key_file is not None:
        key_file = str(command_key_path(args.key_file))
        message = "Key file linked. Run localrag config validate with this profile to check it."
    try:
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump({"server": config["server"], "timeout": config["timeout"],
                       "api_key_file": key_file}, stream, indent=2)
            stream.write("\n")
    except FileExistsError:
        raise CLIError("config_exists", "Config already exists; init never overwrites it.") from None
    except OSError:
        raise CLIError("invalid_config", "Cannot create client config.") from None
    return {"created": str(path), "message": message}


def launch(args):
    if args.json:
        raise CLIError("usage_error", "serve does not support --json; runtime logs use standard streams.")
    # Console scripts use their Scripts/bin directory on sys.path; inspect the
    # checkout directly instead of assuming that main.py is importable here.
    if importlib.util.find_spec("uvicorn") is None or not (Path.cwd() / "main.py").is_file():
        raise CLIError("server_unavailable", "serve requires the LocalRAG source checkout and app/requirements.txt; use the Server Compose guide.")
    env = os.environ.copy()
    env["LOCALRAG_MODE"] = args.mode
    if sys.platform == "win32":
        # Windows cannot provide POSIX exec/PID semantics. Run the single-worker
        # server in this process so stopping the launcher cannot orphan a child.
        os.environ["LOCALRAG_MODE"] = args.mode
        import uvicorn
        uvicorn.run("main:app", host=args.host, port=args.port, workers=1, app_dir=str(Path.cwd()))
        return 0
    try:
        os.execvpe(sys.executable, [sys.executable, "-m", "uvicorn", "main:app", "--host", args.host,
                                  "--port", str(args.port), "--workers", "1"], env)
    except OSError:
        raise CLIError("server_unavailable", "Cannot start Uvicorn; check the server environment.") from None
    return 0  # Reached only by a mocked exec in client-only tests.


def _windows_directory_acl(path: str) -> str:
    """Read back the DACL since a filesystem may ignore the creation policy."""
    import ctypes
    from ctypes import POINTER, byref, wintypes as win

    security = ctypes.WinDLL("advapi32", use_last_error=True)
    read = security.GetFileSecurityW
    read.argtypes = [win.LPCWSTR, win.DWORD, win.LPVOID, win.DWORD, win.LPDWORD]
    read.restype = win.BOOL
    render = security.ConvertSecurityDescriptorToStringSecurityDescriptorW
    render.argtypes = [win.LPVOID, win.DWORD, win.DWORD, POINTER(win.LPWSTR), win.LPDWORD]
    render.restype = win.BOOL
    free = ctypes.WinDLL("kernel32", use_last_error=True).LocalFree
    free.argtypes = [win.LPVOID]
    free.restype = win.LPVOID

    # The expected descriptor has just three entries. Reject oversized ACLs.
    dacl = 4  # DACL_SECURITY_INFORMATION
    actual = ctypes.create_string_buffer(1024)
    if not read(path, dacl, actual, len(actual), byref(win.DWORD())):
        raise ctypes.WinError(ctypes.get_last_error())
    value = win.LPWSTR()
    if not render(actual, 1, dacl, byref(value), None):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        return value.value or ""
    finally:
        free(value)


def _create_windows_key_directory(directory: Path) -> None:
    """Create the private directory before generating any keys, even on older Python."""
    import ctypes
    from ctypes import POINTER, byref, wintypes as win

    class SecurityAttributes(ctypes.Structure):
        _fields_ = [("length", win.DWORD), ("descriptor", win.LPVOID), ("inherit_handle", win.BOOL)]

    # Match CPython's Windows mkdir(0o700) policy. Older patch releases
    # ignore mode. Protect the directory from parent grants at creation and
    # propagate full access to the owner, SYSTEM and administrators only.
    policy = "D:P(A;OICI;FA;;;SY)(A;OICI;FA;;;BA)(A;OICI;FA;;;OW)"
    security = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    parse = security.ConvertStringSecurityDescriptorToSecurityDescriptorW
    parse.argtypes = [win.LPCWSTR, win.DWORD, POINTER(win.LPVOID), win.LPDWORD]
    parse.restype = win.BOOL
    create = kernel.CreateDirectoryW
    create.argtypes = [win.LPCWSTR, POINTER(SecurityAttributes)]
    create.restype = win.BOOL
    free = kernel.LocalFree
    free.argtypes = [win.LPVOID]
    free.restype = win.LPVOID

    path = str(directory)
    if "\x00" in path:
        raise ValueError
    directory.parent.mkdir(parents=True, exist_ok=True)
    sys.audit("os.mkdir", path, 0o700, -1)
    descriptor = win.LPVOID()
    if not parse(policy, 1, byref(descriptor), None):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        attrs = SecurityAttributes(ctypes.sizeof(SecurityAttributes), descriptor, False)
        if not create(path, byref(attrs)):
            raise ctypes.WinError(ctypes.get_last_error())
    finally:
        free(descriptor)

    if _windows_directory_acl(path) != policy:
        raise PermissionError


def _check_model_manifest(models: Path, model: str) -> None:
    """Check only the selected model's manifest names, without loading Ollama or weights."""
    from localrag.adapters.ollama import OllamaBackend

    repository, _, tag = OllamaBackend.model_key(model).rpartition(":")
    folder = models / "manifests"
    alternatives = []
    try:
        # Match existing names rather than joining a CLI argument to the path.
        # The model registry may include a port and the disk may preserve case.
        parts = repository.split("/")
        if len(parts) != 3:
            raise CLIError("usage_error", "Use an Ollama model name such as team/model:tag.")
        for part in parts:
            child = next((p for p in folder.iterdir() if p.name.lower() == part and p.is_dir()), None)
            if child is None:
                raise CLIError("invalid_config", "Model not found in --ollama-models. Check the directory and model name.")
            folder = child
        for path in folder.iterdir():
            if not path.is_file():
                continue
            if path.name.lower() == tag:
                return
            if safe_token(path.name, None, 100, "-_.") and path.name[0].isalnum():
                alternatives.append(path.name)
    except OSError:
        raise CLIError("invalid_config", "Cannot read the model catalogue. Check access to --ollama-models.") from None
    message = "Model tag not found in --ollama-models."
    if alternatives:
        name = repository.removeprefix("registry.ollama.ai/library/").removeprefix("registry.ollama.ai/")
        options = ", ".join(f"--model {name}:{item}" for item in sorted(alternatives)[:4])
        message += f" Choose an installed tag ({options})."
    raise CLIError("invalid_config", message)


def _e5_repository(folder: Path) -> Path:
    """Mount only E5. Offline Hub lookups use refs/main, never an arbitrary snapshot."""
    name = "models--intfloat--multilingual-e5-large"
    try:
        folder = folder.expanduser().resolve()
        for repo in (folder / "hub" / name, folder / name, folder):
            if repo.name.startswith("models--") and repo.name != name:
                continue
            ref = repo / "refs/main"
            if not ref.is_file():
                continue
            with ref.open("rb") as stream:
                revision = stream.read(41)
            if not re.fullmatch(rb"[0-9a-f]{40}", revision):
                break
            snapshot = repo / "snapshots" / revision.decode("ascii")

            def present(filename: str) -> bool:
                path = snapshot / filename
                return path.is_file() and path.stat().st_size > 0

            if (present("config.json") and (present("tokenizer.json") or present("sentencepiece.bpe.model"))
                    and (present("model.safetensors") or present("pytorch_model.bin"))):
                return repo
            break
    except (OSError, RuntimeError):
        raise CLIError("invalid_config", "Cannot read the E5 cache. Check access to --e5-cache.") from None
    raise CLIError("invalid_config", "Cannot find the offline multilingual E5 large files in --e5-cache. "
                   "Use a complete cache or omit --e5-cache to download E5 at server startup.")


def _pc_environment(args, directory: Path) -> str | None:
    if args.pc is None:
        if any(value is not None for value in (args.model, args.port, args.ollama_models, args.e5_cache, args.subnet,
                                                args.answer_api, args.embedding_api, args.embedding_model)):
            raise CLIError("usage_error", "Use --pc DOCUMENTS with the Docker Desktop options.")
        return None
    if os.path.lexists(".env.server"):
        raise CLIError("config_exists", ".env.server already exists. Edit it to change the server settings.")
    if (args.embedding_api is None) != (args.embedding_model is None):
        raise CLIError("usage_error", "Specify --embedding-api URL and --embedding-model ID together.")
    if args.answer_api is not None and args.ollama_models is not None:
        raise CLIError("usage_error", "Choose either --answer-api or --ollama-models.")
    if args.embedding_api is not None and args.e5_cache is not None:
        raise CLIError("usage_error", "Choose either --embedding-api or --e5-cache.")
    model = args.model
    if model is None and args.answer_api is None:
        from localrag.runtime.settings import DEFAULT_LLM_MODEL
        model = DEFAULT_LLM_MODEL
    if not safe_token(model, None, 200, "-_.:/") or not model[0].isalnum():
        raise CLIError("usage_error", "Specify the answer model ID with --model.")
    if args.embedding_model is not None and (
            not safe_token(args.embedding_model, None, 200, "-_.:/") or not args.embedding_model[0].isalnum()):
        raise CLIError("usage_error", "Specify the search model ID with --embedding-model.")

    keys = directory.resolve()

    def mount(path, option, required=()):
        folder = path.expanduser().resolve()
        if not folder.is_dir() or not all((folder / name).is_dir() for name in required):
            hint = f" containing {' and '.join(required)}" if required else ""
            raise CLIError("invalid_config", f"{option} needs an existing folder{hint}.")
        if keys.is_relative_to(folder):
            raise CLIError("invalid_config", f"Keep the key directory outside the {option} folder.")
        return folder

    files = ["docker-compose.server.yml", "docker-compose.server.pc.yml"]
    values = {"LOCALRAG_DOCUMENTS_PATH": mount(args.pc, "--pc"),
              "LOCALRAG_KEYS_PATH": keys / "localrag-api-keys.json", "LLM_MODEL": model}
    if args.port is not None:
        values["LOCALRAG_PORT"] = args.port
    if args.ollama_models is not None:
        values["LOCALRAG_OLLAMA_MODELS"] = mount(args.ollama_models, "--ollama-models", ("blobs", "manifests"))
        _check_model_manifest(values["LOCALRAG_OLLAMA_MODELS"], model)
        files.append("docker-compose.server.ollama-models.yml")
    if args.e5_cache is not None:
        values["LOCALRAG_E5_CACHE"] = mount(_e5_repository(args.e5_cache), "--e5-cache")
        files.append("docker-compose.server.e5.yml")
    if args.subnet is not None:
        from ipaddress import IPv4Network
        try:
            network = IPv4Network(args.subnet)
            if network.prefixlen > 29:  # Gateway and two containers need at least three usable addresses.
                raise ValueError
            values["LOCALRAG_SUBNET"] = str(network)
        except ValueError:
            raise CLIError("usage_error", "Use an unused IPv4 subnet of /29 or larger, e.g. 10.252.0.0/28.") from None
        files.append("docker-compose.server.subnet.yml")
    if not all(Path(name).is_file() for name in files):
        raise CLIError("invalid_config", "Run server init --pc in the project folder with the selected Compose files.")

    def quoted(value):
        # Single quotes keep dollar signs, spaces and # literal in Compose.
        return "'" + value.replace("'", "\\'") + "'"

    lines = ["COMPOSE_FILE=" + os.pathsep.join(files)]
    for name, value in values.items():
        if isinstance(value, Path):
            raw = value.as_posix()
            if not raw.isprintable() or "\\" in raw:
                raise CLIError("invalid_config", "Choose a directory with a printable path for Docker Compose.")
            value = quoted(raw)
        lines.append(f"{name}={value}")
    if args.embedding_api is not None:
        lines.append(f"EMBED_MODEL={args.embedding_model}")
    for role, base in (("answer", args.answer_api), ("embedding", args.embedding_api)):
        if base is None:
            continue
        from localrag.runtime.settings import ModelAPI
        try:
            url = ModelAPI.normalize_url(base, f"--{role}-api")
        except ValueError as exc:
            raise CLIError("usage_error", str(exc)) from None
        prefix = f"LOCALRAG_{role.upper()}_API_"
        lines.append(prefix + "BASE_URL=" + quoted(url))
        lines.append("# " + prefix + "KEY=")
    return "\n".join(lines) + "\n"


def initialize_server(args):
    try:
        directory = args.directory.expanduser()
        environment = _pc_environment(args, directory)
        if os.name == "nt":
            _create_windows_key_directory(directory)
        else:
            directory.mkdir(parents=True, mode=0o700, exist_ok=False)
    except FileExistsError:
        raise CLIError("config_exists", "Server secret directory already exists; choose a new directory.") from None
    except (OSError, ValueError, ImportError, RuntimeError):
        raise CLIError("invalid_config", "Cannot create or verify a private server secret directory.") from None
    records = []
    try:
        for role in ("query", "admin"):
            key = secrets.token_urlsafe(32)
            fd = os.open(directory / f"{role}.key", os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                stream.write(key + "\n")
            records.append({"id": role, "role": role, "sha256": hashlib.sha256(key.encode()).hexdigest()})
        fd = os.open(directory / "localrag-api-keys.json", os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump({"keys": records}, stream, indent=2)
            stream.write("\n")
    except OSError:
        raise CLIError("invalid_config", "Secret generation failed; inspect the new directory before using it.") from None
    result = {"created": str(directory), "files": ["query.key", "admin.key", "localrag-api-keys.json"],
              "message": "Keep client keys private. Mount only localrag-api-keys.json on the server. Check access after copying files."}
    if environment is not None:
        try:
            fd = os.open(".env.server", os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as stream:
                stream.write(environment)
        except OSError:
            raise CLIError("invalid_config", "Keys created, but .env.server could not be saved. "
                           "Keep the keys and configure .env.server manually.") from None
        flags = "--build --wait" if args.ollama_models else "-d --build"
        if args.answer_api:
            flags += " --no-deps localrag"
            result["message"] += " The answer API receives questions, instructions and passages with source names."
        if args.embedding_api:
            result["message"] += (" The embedding API receives document text and filenames during indexing"
                                  " and search queries when you ask.")
        if args.answer_api or args.embedding_api:
            result["message"] += " Before startup, check destinations and set any required API keys in .env.server."
        result.update(env_file=".env.server", server=f"http://127.0.0.1:{args.port or 7860}",
                      next_command=f"docker compose --env-file .env.server up {flags}")
    return result


def _shell_arg(value):
    if os.name == "nt":
        # PowerShell treats typographic apostrophes as single quotes, too.
        return "'" + re.sub(r"['‘’‚‛]", lambda m: m[0] * 2, value) + "'"
    import shlex
    return shlex.quote(value)


def _print_pc_setup(result, *, installed_models):
    """Pin the local URL and key even when the client has a different default server."""
    server = result["server"]
    key_path = (Path(result["created"]) / "query.key").as_posix()
    client = f"--server {server} --key-file={_shell_arg(key_path)}"
    print("Created .env.server and private keys.")
    print(result["message"])
    print(f"\nStart the server at {server} from this directory")
    print(result["next_command"])
    if not installed_models:
        print("\nOnce the server starts, check which models are available")
        print(f"localrag models list {client}")
    print("\nOnce the model and index are ready, ask about your document")
    print(f'localrag ask "When is the report due?" {client}')


def _valid_source_file(value):
    """Check the wire path as received, without resolving it on the client."""
    if not isinstance(value, str) or "\\" in value or any(ord(char) < 32 for char in value):
        return False
    return all(part not in ("", ".", "..") and not PureWindowsPath(part).drive
               for part in value.split("/"))


def validate_query_response(data, request_id, *, query):
    """Check the reply against the submitted query before either renderer runs."""
    def invalid():
        raise CLIError("invalid_response", "Server returned an invalid query response.", 4, request_id)

    if not isinstance(data, dict) or not isinstance(data.get("answer"), str):
        invalid()
    # Older replies omit metadata. Defaults belong to the server, but an
    # explicit selection must be echoed exactly, including the model tag.
    for field in ("model", "role", "role_style", "answer_language"):
        if field in data and (not _nonblank(data[field]) or (field in query and data[field] != query[field])):
            invalid()
    if data.get("index_revision") is not None and not _nonblank(data["index_revision"]):
        invalid()
    if "duration_ms" in data and (type(data["duration_ms"]) is not int or data["duration_ms"] < 0):
        invalid()
    sources = data.get("sources", [])
    # A server can lower the v1 default, but cannot raise it above eight.
    top_k = query.get("top_k", 8)
    if type(top_k) is not int or not 1 <= top_k <= 50:
        invalid()
    if not isinstance(sources, list) or len(sources) > (top_k if query["include_sources"] else 0):
        invalid()
    for source in sources:
        if (not isinstance(source, dict) or not _valid_source_file(source.get("file"))
                or not isinstance(source.get("excerpt"), str) or len(source["excerpt"]) > 2000):
            invalid()
        score = source.get("score")
        if score is not None and type(score) not in (int, float):
            invalid()
        if "score_kind" in source and source["score_kind"] != ("hybrid_rank" if score is not None else None):
            invalid()
        page = source.get("page")
        if page is not None and (type(page) is not int or page < 1):
            invalid()
        start, end = source.get("line_start"), source.get("line_end")
        if start is not None or end is not None:
            if type(start) is not int or type(end) is not int or not 1 <= start <= end:
                invalid()
        synthetic = source.get("synthetic", False)
        if type(synthetic) is not bool or (synthetic and (page is not None or start is not None)):
            invalid()
    return data


def _nonblank(value):
    return isinstance(value, str) and bool(value.strip())


def _strings(value):
    return isinstance(value, list) and all(isinstance(item, str) for item in value)


def _valid_index(data):
    return (isinstance(data, dict) and _nonblank(data.get("status"))
            and type(data.get("ready")) is bool and type(data.get("needs_reindex")) is bool
            and type(data.get("indexed_file_count")) is int and data["indexed_file_count"] >= 0
            and "index_revision" in data and (data["index_revision"] is None or _nonblank(data["index_revision"])))


def _valid_models(data):
    return (isinstance(data, dict) and _nonblank(data.get("default_model"))
            and type(data.get("model_changes_enabled", True)) is bool
            and isinstance(data.get("models"), list)
            and all(isinstance(row, dict) and _nonblank(row.get("name")) and type(row.get("available")) is bool
                    for row in data["models"]))


def _valid_roles(data):
    return (isinstance(data, dict) and _nonblank(data.get("default_role"))
            and _strings(data.get("styles")) and _strings(data.get("languages"))
            and isinstance(data.get("roles"), list)
            and all(isinstance(row, dict) and _nonblank(row.get("id")) and isinstance(row.get("name"), str)
                    and type(row.get("custom")) is bool for row in data["roles"]))


def _valid_config(data):
    return (isinstance(data, dict) and data.get("mode") in ("web", "server", "api-only")
            and all(type(data.get(k)) is bool for k in ("ui_enabled", "auth_enabled", "admin_enabled"))
            and _nonblank(data.get("default_model")) and _strings(data.get("allowed_models"))
            and data["default_model"] in data["allowed_models"]
            and all(type(data.get(k)) is int for k in ("max_queue_size", "concurrent_queries",
                                                       "max_body_bytes", "max_question_chars", "max_top_k"))
            and data["concurrent_queries"] == 1 and type(data.get("query_timeout_seconds")) in (int, float)
            and data.get("jobs_lifecycle") == "process_memory")


def _valid_job(data, *, key, kind=None, job_id=None):
    """Distinguish a 202 receipt from the current state of a requested job."""
    if not (isinstance(data, dict) and _nonblank(data.get("job_id"))
            and safe_token(data.get("request_id"), key, 128, "-_.:/=")
            and _nonblank(data.get("created_at")) and data.get("kind") in ("index_rebuild", "model_pull", "model_delete")
            and all(k in data for k in ("started_at", "finished_at", "result", "error"))):
        return False
    status = data.get("status")
    if kind is not None and (data["kind"] != kind or status != "queued"):
        return False
    if job_id is not None and data["job_id"] != job_id:
        return False
    started, finished = data["started_at"], data["finished_at"]
    result, error = data["result"], data["error"]
    if status in ("queued", "running"):
        return ((started is None if status == "queued" else _nonblank(started))
                and finished is None and result is None and error is None)
    if not (_nonblank(started) and _nonblank(finished)):
        return False
    if status == "failed":
        return (result is None and isinstance(error, dict) and _nonblank(error.get("code"))
                and isinstance(error.get("message"), str) and type(error.get("retryable")) is bool
                and error.get("request_id") == data["request_id"])
    if status != "succeeded" or error is not None or not isinstance(result, dict):
        return False
    return _valid_index(result) if data["kind"] == "index_rebuild" else _nonblank(result.get("model"))


def execute(args, config, opener=None):
    if args.command == "init":
        return initialize(args, config)
    if args.command == "config" and args.action == "validate":
        if not config["api_key"]:
            raise CLIError("missing_api_key", "Set LOCALRAG_API_KEY or use a protected API-key file.", 3)
        return {"valid": True, "server": config["server"], "timeout": config["timeout"], "api_key_configured": True}
    client = HTTPClient(config, opener)

    def read(path, valid, *, auth=True):
        data = client.call("GET", path, auth=auth)
        if not valid(data):
            raise CLIError("invalid_response", "Server returned an invalid response.", 4, config["request_id"])
        return data

    def submit(kind, method, path, payload=None):
        data = client.call(method, path, payload, expected_status=202)
        if not _valid_job(data, key=config["api_key"], kind=kind):
            raise CLIError("invalid_response", "Invalid job receipt; check server state before retrying.",
                           4, config["request_id"])
        return data

    if args.command == "ask":
        payload = {"question": args.question, "include_sources": not args.no_sources}
        for field in ["model", "role", "role_style", "answer_language", "top_k"]:
            value = getattr(args, field)
            if value is not None:
                payload[field] = value
        return validate_query_response(client.call("POST", "/api/v1/query", payload), config["request_id"],
                                       query=payload)
    if args.command == "status":
        return read("/health/ready", lambda d: isinstance(d, dict) and d.get("status") == "ready", auth=False)
    if args.command == "index":
        if args.action == "rebuild":
            return submit("index_rebuild", "POST", "/api/v1/index/rebuild", {})
        return read("/api/v1/index", _valid_index)
    if args.command == "jobs":
        return read("/api/v1/jobs/" + parse.quote(args.job_id, safe=""),
                    lambda d: _valid_job(d, key=config["api_key"], job_id=args.job_id))
    if args.command == "models":
        if args.action == "pull":
            return submit("model_pull", "POST", "/api/v1/admin/models/pull", {"model": args.model})
        if args.action == "delete":
            return submit("model_delete", "DELETE", "/api/v1/admin/models/" + parse.quote(args.model, safe=""))
        return read("/api/v1/models", _valid_models)
    if args.command == "roles":
        return read("/api/v1/roles", _valid_roles)
    return read("/api/v1/admin/config", _valid_config)


def _next_command(args, key, command, *, needs_admin=False):
    # A copied command must not fall back to another profile. Only repeat
    # options the user explicitly typed, never values from files or env.
    options = [("--server", args.server), ("--config", args.config)]
    if not needs_admin and args.key_file is not None:
        options.append(("--key-file", args.key_file.as_posix()))
    for flag, value in options:
        if value is None:
            continue
        if not _safe_display(value, key, 4096):
            return "Use the same server and profile. Re-enter the connection options manually."
        command += f" {flag}={_shell_arg(value)}"
    if needs_admin and args.key_file is not None:
        # A query key can list models but cannot download one.
        command += " --key-file PATH_TO_ADMIN_KEY"
    return command


def _terminal_diagnostics(args, key, message):
    # Only expand read-only checks from our local hints. Never turn server
    # text, the submitted question or an admin operation into a command.
    commands = []
    for check, label in (("index status", "the index status"), ("models list", "the model list"),
                         ("roles list", "the role list")):
        command = f"localrag {check}"
        if f"'{command}'" in message:
            message = message.replace(f"'{command}'", label)
            commands.append(_next_command(args, key, command))
    message = message.replace("run 'localrag index rebuild'", "rebuild the index on this server")
    return message, dict.fromkeys(commands)


def _terminal_summary(args, data, key):
    """Summarize validated replies using the current response only."""
    def label(value):
        # A server-provided name in a copyable command must be a single safe argument.
        if safe_token(value, key, 200, "-_.:/") and value[0].isalnum():
            return value
        return None

    def index_summary(index):
        state = index["status"]
        ready = "ready" if index["ready"] else "not ready"
        count = index["indexed_file_count"]
        lines = [f"Index {ready} ({label(state) or 'unknown'})  |  {count} {'file' if count == 1 else 'files'}"]
        revision = label(index["index_revision"])
        if revision:
            lines[0] += f"  |  {revision}"
        if not index["ready"] and state in INDEX_HINTS and state != "changes_detected":
            lines.append(INDEX_HINTS[state])
        elif index["needs_reindex"] or state == "changes_detected":
            lines.append("Documents may be out of date. To rebuild, use an admin key:")
            lines.append(_next_command(args, key, "localrag index rebuild", needs_admin=True))
        return "\n".join(lines)

    if args.command == "ask":
        model = label(data.get("model"))
        parts = [f"Model  {model}"] if model else []
        if "duration_ms" in data:
            seconds, millis = divmod(data["duration_ms"], 1000)
            parts.append(f"Server time  {seconds}.{millis:03d} s")
        return "  |  ".join(parts) or None
    if args.command == "status":
        return "Server ready."
    if args.command == "roles":
        default = data["default_role"]
        lines = []
        for row in sorted(data["roles"], key=lambda item: item["id"] != default):
            role_id = label(row["id"])
            if not role_id:
                continue
            kind = "Default" if role_id == default else "Custom" if row["custom"] else "Built-in"
            name = row["name"].strip()
            display = f"  ({name})" if _safe_display(name, key, 80) else ""
            lines.append(f"{kind}  --role {role_id}{display}")
        for option, field in (("--role-style", "styles"), ("--language", "languages")):
            values = [value for value in data[field] if label(value)]
            if values:
                lines.append(f"{option}  {', '.join(values)}")
        return "\n".join(lines) or "No roles listed."
    if args.command == "index" and args.action == "status":
        return index_summary(data)
    if args.command == "models" and args.action == "list":
        default = data["default_model"]
        changes_enabled = data.get("model_changes_enabled", True)
        available = None
        missing_default = None
        lines = []
        for row in sorted(data["models"], key=lambda item: item["name"] != default):
            name = label(row["name"])
            is_default = row["name"] == default
            prefix = "Default" if is_default else "Allowed"
            state = "available" if row["available"] else "unavailable"
            lines.append(f"{prefix}  {name or '[unknown]'}  ({state})")
            if row["available"] and name and not available:
                available = name
            if is_default and not row["available"]:
                missing_default = name
        if not changes_enabled:
            lines.append("Model changes are disabled on this server.")
        if available and available != default:
            lines.append("To ask with an installed model:")
            lines.append(_next_command(args, key, f'localrag ask --model {available} "Your question"'))
        elif not changes_enabled and not any(row["available"] for row in data["models"]):
            lines.append("No allowed model is available. Ask the operator to check LLM_MODEL "
                         "and the provider's model names or Ollama tags.")
        if changes_enabled and missing_default:
            lines.append("To download the default model, use an admin key:")
            lines.append(_next_command(args, key, f"localrag models pull {missing_default}", needs_admin=True))
        return "\n".join(lines) or "No models listed."
    if args.command not in ("index", "models", "jobs"):
        return None
    job = label(data["job_id"])
    status = data["status"]
    action = {"index_rebuild": "Index rebuild", "model_pull": "Model download", "model_delete": "Model deletion"}
    lines = [f"{action[data['kind']]} {status}  |  job {job or '[unknown]'}  |  request {data['request_id']}"]
    if status in ("queued", "running") and job:
        lines.append("Check progress with the same admin key:")
        lines.append(_next_command(args, key, f"localrag jobs get {job}"))
    elif status == "failed":
        code = label(data["error"]["code"]) or "operation_failed"
        check = "index status" if data["kind"] == "index_rebuild" else "models list"
        lines.append(f"Error {code}. Check the server before resubmitting:")
        lines.append(_next_command(args, key, f"localrag {check}"))
    elif status == "succeeded":
        if data["kind"] == "index_rebuild":
            lines.append(index_summary(data["result"]))
        else:
            lines.append(f"Model  {label(data['result']['model']) or '[unknown]'}")
    return "\n".join(lines)


def render(data, json_output, *, query=False, query_summary=None):
    def encode_json(indent=None):
        try:
            return json.dumps(data, ensure_ascii=False, indent=indent)
        except RecursionError:
            raise CLIError("invalid_response", "Server response cannot be rendered as JSON.", 4) from None

    if json_output:
        print(encode_json())
    elif query:
        print(data["answer"])
        if query_summary:
            print(f"\n{query_summary}")
        for source in data.get("sources", []):
            location = source.get("file", "")
            details = []
            if source.get("synthetic"):
                details.append("filename metadata")
            if source.get("page") is not None:
                details.append(f"page {source['page']}")
            start, end = source.get("line_start"), source.get("line_end")
            if start is not None:
                details.append(f"line {start}" if start == end else f"lines {start}-{end}")
            if details:
                location += ": " + ", ".join(details)
            print(f"\n[{location}]\n{source.get('excerpt', '')}")
    else:
        print(encode_json(indent=2))


def main(argv=None, *, opener=None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    argv = list(sys.argv[1:] if argv is None else argv)
    json_output = "--json" in argv
    config = None
    try:
        defaults = argparse.Namespace(server=None, json=False, timeout=None, request_id=None, config=None, key_file=None)
        args = parser().parse_args(argv, namespace=defaults)
        if args.command in ("serve", "server") and args.key_file is not None:
            raise CLIError("usage_error", "Use --key-file with a client command only.")
        if args.command == "serve" or (args.command == "server" and args.action == "launch"):
            return launch(args)
        if args.command == "server" and args.action == "init":
            result = initialize_server(args)
            if args.pc is not None and not args.json and sys.stdout.isatty():
                _print_pc_setup(result, installed_models=args.ollama_models is not None)
            else:
                render(result, args.json)
            return 0
        config = load_config(args)
        if (args.command == "ask" and config["api_key"] and not args.json
                and sys.stdout.isatty() and sys.stderr.isatty()):
            print("Waiting for the server. Loading the model can take a moment.", file=sys.stderr, flush=True)
        data = execute(args, config, opener)
        summary = None
        if not args.json and sys.stdout.isatty():
            summary = _terminal_summary(args, data, config["api_key"])
        if args.command == "ask":
            render(data, args.json, query=True, query_summary=summary)
        elif summary is not None:
            print(summary)
        else:
            render(data, args.json)
        return 0
    except CLIError as exc:
        if json_output:
            render(exc.payload, True)
        else:
            detail = exc.payload["error"]
            suffix = f" [request_id={detail['request_id']}]" if detail["request_id"] else ""
            message, checks = detail["message"], ()
            if config is not None and sys.stdout.isatty() and sys.stderr.isatty():
                message, checks = _terminal_diagnostics(args, config["api_key"], message)
            print(f"localrag: {message}{suffix}", file=sys.stderr)
            for check in checks:
                print(check, file=sys.stderr)
        return exc.exit_code
    except KeyboardInterrupt:
        if json_output:
            render({"error": {"code": "interrupted", "message": "Operation interrupted.", "request_id": None, "retryable": False}}, True)
        return 130


if __name__ == "__main__":
    if not __package__:
        # Support running localrag/cli.py directly from an unpacked checkout.
        sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    raise SystemExit(main())
