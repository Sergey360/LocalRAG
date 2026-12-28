"""Opt-in tests of the installed console script against a loopback HTTP fixture."""
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from threading import Thread
import unittest


EXE = os.environ.get("LOCALRAG_TEST_INSTALLED_CLI")
KEY = "synthetic-installed-test-token"
MODEL = "org/model:tag"
INDEX = {"status": "ready", "ready": True, "indexed_file_count": 1,
         "index_revision": "idx_test", "needs_reindex": False}
JOB = {"job_id": "test-job", "request_id": "test-request", "kind": "index_rebuild",
       "created_at": "2026-10-14T12:00:00+00:00", "status": "queued",
       "started_at": None, "finished_at": None, "result": None, "error": None}

# Only the disposable child process sees this module. Record even import
# attempts that the CLI catches and treats as an optional dependency.
IMPORT_GUARD = """
import sys
from pathlib import Path

marker = Path(__file__).with_name("imports.log")
blocked = {"app", "main", "fastapi", "uvicorn", "gradio", "torch", "transformers",
           "sentence_transformers", "huggingface_hub", "langchain", "langchain_community",
           "langchain_huggingface", "chromadb", "faiss", "ollama", "pynvml"}

class ClientImports:
    def find_spec(self, fullname, path=None, target=None):
        if (fullname.partition(".")[0] in blocked or
                fullname.startswith("localrag.") and fullname != "localrag.cli"):
            marker.write_text(fullname, encoding="utf-8")
            raise ImportError("Unexpected client dependency")

guard = ClientImports()
for name in tuple(sys.modules):
    guard.find_spec(name)
sys.meta_path.insert(0, guard)
marker.write_text("armed", encoding="utf-8")
"""


class Handler(BaseHTTPRequestHandler):
    def respond(self):
        raw = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        self.server.calls.append((self.command, self.path, self.headers.get("Authorization"),
                                  json.loads(raw) if raw else None))
        if self.command == "GET":
            self.server.reads.append((self.headers.get_all("X-Request-ID", []), self.headers.get("Cache-Control")))
        status, response = self.server.reply
        body = response if isinstance(response, bytes) else json.dumps(response, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        for request_id in getattr(self.server, "response_ids", self.headers.get_all("X-Request-ID", [])):
            self.send_header("X-Request-ID", request_id)
        for state in getattr(self.server, "index_states", ()):
            self.send_header("X-LocalRAG-Index-Status", state)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    do_GET = do_POST = do_DELETE = respond

    def log_message(self, *args):
        pass


@unittest.skipUnless(EXE, "Set LOCALRAG_TEST_INSTALLED_CLI to the installed executable")
class InstalledClientTests(unittest.TestCase):
    def setUp(self):
        self.exe = Path(EXE).resolve(strict=True)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.cwd = Path(tmp.name)
        self.env = {k: v for k, v in os.environ.items()
                    if not k.upper().startswith(("LOCALRAG_", "PYTHON")) and not k.upper().endswith("_PROXY")}
        self.env.update(LOCALRAG_CLIENT_CONFIG=str(self.cwd / "client.json"), NO_PROXY="*",
                        PYTHONNOUSERSITE="1", PYTHONDONTWRITEBYTECODE="1", PYTHONUTF8="1")
        guard = self.cwd / "guard"
        guard.mkdir()
        (guard / "sitecustomize.py").write_text(IMPORT_GUARD, encoding="utf-8")
        self.marker = guard / "imports.log"
        self.env["PYTHONPATH"] = str(guard)
        self.http = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.addCleanup(self.http.server_close)
        self.http.calls = []
        self.http.reads = []
        self.http.reply = (500, {})
        thread = Thread(target=self.http.serve_forever, args=(0.05,), daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(self.http.shutdown)
        self.url = f"http://127.0.0.1:{self.http.server_port}"
        self.invoke(["init", "--server", self.url, "--timeout", "4"])
        self.assertEqual(self.http.calls, [])

    def invoke(self, args, code=0, *, json_output=True):
        flags = ["--json"] if json_output else []
        self.marker.unlink(missing_ok=True)
        proc = subprocess.run([self.exe, *args, *flags], cwd=self.cwd, env=self.env,
                              capture_output=True, encoding="utf-8", timeout=15)
        self.assertTrue(self.marker.is_file(), "Client import guard did not start")
        self.assertEqual(self.marker.read_text(encoding="utf-8"), "armed", args)
        self.assertNotIn(KEY, proc.stdout + proc.stderr)
        self.assertNotIn(hashlib.sha256(KEY.encode()).hexdigest(), (proc.stdout + proc.stderr).lower())
        self.assertNotIn("untrusted", proc.stdout + proc.stderr)
        self.assertEqual(proc.returncode, code, args)
        if json_output or code == 0:
            self.assertEqual(proc.stderr, "")
        else:
            self.assertEqual(proc.stdout, "")
            self.assertTrue(proc.stderr.startswith("localrag: "))
            self.assertNotIn("Traceback", proc.stderr)
        return json.loads(proc.stdout) if json_output else proc.stdout

    def exchange(self, args, path, status, reply, *, method="GET", payload=None, code=0, error=None):
        self.http.calls.clear()
        self.http.reply = (status, reply)
        data = self.invoke(args, code)
        auth = None if path == "/health/ready" else "Bearer " + KEY
        self.assertEqual(self.http.calls, [(method, path, auth, payload)])
        if error:
            self.assertEqual(data["error"]["code"], error)
        else:
            self.assertEqual(data, reply)
        return data

    def test_help_and_import_guard_control(self):
        self.assertIn("ask", self.invoke(["--help"], json_output=False))
        # A swallowed lookup must still leave evidence. Never load the library.
        probe = ("import importlib.util\ntry: importlib.util.find_spec('torch')\n"
                 "except ImportError: pass")
        subprocess.run([sys.executable, "-c", probe], cwd=self.cwd, env=self.env,
                       capture_output=True, timeout=15, check=True)
        self.assertEqual(self.marker.read_text(encoding="utf-8"), "torch")
        self.assertEqual(self.http.calls, [])

    def test_public_readiness_then_authenticated_query(self):
        self.exchange(["status"], "/health/ready", 200, {"status": "ready"})
        self.http.calls.clear()
        self.assertEqual(self.invoke(["config", "validate"], 2)["error"]["code"], "invalid_config")
        self.env["LOCALRAG_API_KEY"] = KEY
        self.assertEqual(self.invoke(["config", "validate"])["server"], self.url)
        self.assertEqual(self.http.calls, [])
        self.exchange(["status"], "/health/ready", 503, {"status": "not_ready"}, code=5, error="not_ready")
        self.exchange(["status"], "/health/ready", 200, {"status": "live"}, code=4, error="invalid_response")
        answer = {"answer": "Москва", "request_id": "test-request", "model": MODEL, "answer_language": "ru",
                  "role": "analyst", "role_style": "balanced", "index_revision": "idx_test", "duration_ms": 1,
                  "sources": [{"file": "пример.txt", "excerpt": "Место встречи — Москва."}]}
        self.exchange(["ask", "Где встреча?"], "/api/v1/query", 200, answer, method="POST",
                      payload={"question": "Где встреча?", "include_sources": True})
        self.exchange(["index", "status"], "/api/v1/index", 200, INDEX)

    def test_init_selects_profile_before_first_public_and_protected_request(self):
        primary = Path(self.env["LOCALRAG_CLIENT_CONFIG"])
        original = primary.read_bytes()
        profile = self.cwd / "second profile" / "client.json"
        select = ["--config", str(profile)]
        created = self.invoke([*select, "init", "--server", self.url, "--timeout", "6"])
        self.assertEqual(Path(created["created"]), profile)
        saved = profile.read_bytes()
        self.assertEqual(json.loads(saved), {"server": self.url, "timeout": 6, "api_key_file": "api-key"})
        self.assertEqual(self.invoke(["init", *select], 2)["error"]["code"], "config_exists")
        self.assertEqual(self.invoke(["config", "validate", *select], 2)["error"]["code"], "invalid_config")
        self.assertEqual(self.http.calls, [])
        self.exchange(["status", *select], "/health/ready", 200, {"status": "ready"})
        key = profile.with_name("api-key")
        key.write_text(KEY, encoding="utf-8")
        key.chmod(0o600)
        self.exchange([*select, "index", "status"], "/api/v1/index", 200, INDEX)
        self.assertEqual(profile.read_bytes(), saved)
        self.assertEqual(primary.read_bytes(), original)

    def test_init_output_does_not_read_or_copy_a_key(self):
        profile = Path(self.env["LOCALRAG_CLIENT_CONFIG"])
        original = profile.read_bytes()
        destination = self.cwd / "copy.json"
        args = ["init", "--config", str(profile), "--output", str(destination)]
        self.env["LOCALRAG_API_KEY_FILE"] = str(self.cwd / "untrusted-missing-key")
        self.assertEqual(Path(self.invoke(args)["created"]), destination)
        self.assertEqual(json.loads(destination.read_bytes()),
                         {"server": self.url, "timeout": 4, "api_key_file": "api-key"})
        self.assertEqual(self.invoke(args, 2)["error"]["code"], "config_exists")
        self.assertEqual(profile.read_bytes(), original)
        self.assertEqual(self.http.calls, [])

    def test_missing_explicit_profile_cannot_fall_back_to_environment_server(self):
        profile = self.cwd / "missing.json"
        self.env.update(LOCALRAG_SERVER=self.url, LOCALRAG_CLIENT_CONFIG=str(profile), LOCALRAG_API_KEY=KEY)
        target = self.cwd / "copy.json"
        for args in (["status"], ["ask", "Where?"], ["init", "--output", str(target)]):
            with self.subTest(command=args[0]):
                result = self.invoke([*args, "--config", str(profile)], 2)
                self.assertEqual(result["error"]["code"], "invalid_config")
                self.assertFalse(target.exists() or profile.exists())
                self.assertEqual(self.http.calls, [])

    def test_queue_full_and_readiness_recovery_are_distinct(self):
        self.env["LOCALRAG_API_KEY"] = KEY
        reply = {"error": {"code": "queue_full", "message": "untrusted",
                           "request_id": "busy", "retryable": True}}
        data = self.exchange(["ask", "Where?", "--request-id", "busy"], "/api/v1/query", 429, reply,
                             method="POST", payload={"question": "Where?", "include_sources": True},
                             code=5, error="queue_full")
        self.assertEqual(data["error"]["request_id"], "busy")
        self.assertIs(data["error"]["retryable"], True)
        self.assertNotIn("answer", data)
        self.exchange(["status"], "/health/ready", 200, {"status": "ready"})
        offline = self.exchange(["status", "--request-id", "outage"], "/health/ready", 503,
                                {"status": "not_ready"}, code=5, error="not_ready")
        self.assertEqual(offline["error"]["request_id"], "outage")
        self.assertIs(offline["error"]["retryable"], True)
        self.assertIn("localrag index status", offline["error"]["message"])
        self.assertIn("localrag models list", offline["error"]["message"])
        self.exchange(["status"], "/health/ready", 200, {"status": "ready"})

    def test_first_question_without_creating_a_profile(self):
        profile = self.cwd / "no-profile.json"
        self.env["LOCALRAG_CLIENT_CONFIG"] = str(profile)
        key = self.cwd / "query.key"
        key.write_text(KEY, encoding="utf-8")
        key.chmod(0o600)
        self.http.reply = (200, {"answer": "Friday", "request_id": "first", "answer_language": "en", "sources": []})
        answer = self.invoke(["ask", "When?", "--language", "en", "--server", self.url, "--key-file", "query.key"],
                             json_output=False)
        self.assertEqual(answer.strip(), "Friday")
        self.assertEqual(self.http.calls, [("POST", "/api/v1/query", "Bearer " + KEY,
                                           {"question": "When?", "answer_language": "en", "include_sources": True})])
        self.assertFalse(profile.exists())

    def test_job_status_access_and_missing_job_have_different_next_steps(self):
        self.env["LOCALRAG_API_KEY"] = KEY
        args = ["jobs", "get", JOB["job_id"]]
        for status, reason, exit_code, hint in [(403, "forbidden", 3, "--key-file"),
                                               (404, "not_found", 4, "localrag index status")]:
            reply = {"error": {"code": reason, "message": "untrusted", "request_id": "read-job"}}
            result = self.exchange(args, "/api/v1/jobs/test-job", status, reply, code=exit_code, error=reason)
            self.assertIn(hint, result["error"]["message"])
            self.assertFalse(result["error"]["retryable"])

    def test_admin_key_only_applies_to_one_command(self):
        profile = self.cwd / "profiles/query.json"
        self.invoke(["init", "--output", str(profile)])
        self.env["LOCALRAG_CLIENT_CONFIG"] = str(profile)
        original = profile.read_bytes()
        for path, token in [(profile.parent / "api-key", "query-only"), (self.cwd / "admin.key", KEY)]:
            path.write_text(token, encoding="utf-8")
            path.chmod(0o600)

        self.env["LOCALRAG_API_KEY"] = "query-only"
        self.exchange(["--key-file", "admin.key", "index", "rebuild"], "/api/v1/index/rebuild",
                      202, JOB, method="POST", payload={})
        self.http.calls.clear()
        missing = ["--key-file", "untrusted-missing.key"]
        self.assertEqual(self.invoke(["index", "rebuild", *missing], 2)["error"]["code"], "invalid_config")
        self.assertEqual(self.http.calls, [])
        del self.env["LOCALRAG_API_KEY"]
        self.exchange(["status", *missing], "/health/ready", 200, {"status": "ready"})
        self.exchange(["jobs", "get", JOB["job_id"], "--key-file", "admin.key"], "/api/v1/jobs/test-job",
                      200, dict(JOB, status="succeeded", started_at=JOB["created_at"],
                                finished_at=JOB["created_at"], result=INDEX))

        self.http.calls.clear()
        self.http.reply = (200, {"answer": "Friday", "request_id": "answer", "sources": []})
        self.assertEqual(self.invoke(["ask", "When?"])["answer"], "Friday")
        self.assertEqual(self.http.calls, [("POST", "/api/v1/query", "Bearer query-only",
                                           {"question": "When?", "include_sources": True})])
        self.assertEqual(profile.read_bytes(), original)

    def test_first_question_distinguishes_empty_index_from_startup(self):
        self.env["LOCALRAG_API_KEY"] = KEY
        reply = {"error": {"code": "index_not_ready", "message": "untrusted",
                           "request_id": "first", "retryable": True}}
        for states, expected in [([], "access to the documents folder"),
                                 (["loading"], "Wait for startup"), (["no_documents"], "documents folder"),
                                 (["loading", "no_documents"], "The document index is not ready.")]:
            self.http.index_states = states
            data = self.exchange(["ask", "When?"], "/api/v1/query", 503, reply, method="POST",
                                 payload={"question": "When?", "include_sources": True},
                                 code=5, error="index_not_ready")
            self.assertIn(expected, data["error"]["message"])

    def test_first_question_points_to_the_right_fix(self):
        key = self.cwd / "query.key"
        key.write_text(KEY, encoding="utf-8")
        key.chmod(0o600)
        self.invoke(["init", "--key-file", "query.key", "--output", "profiles/query.json"])
        self.env["LOCALRAG_CLIENT_CONFIG"] = str(self.cwd / "profiles/query.json")
        for status, reason, hint in [(503, "index_not_ready", "localrag index status"),
                                     (503, "model_unavailable", "localrag models list"),
                                     (403, "model_forbidden", "localrag models list"),
                                     (504, "query_timeout", "still be processing")]:
            with self.subTest(reason=reason):
                reply = {"error": {"code": reason, "message": "untrusted", "request_id": "first"}}
                data = self.exchange(["ask", "When?"], "/api/v1/query", status, reply, method="POST",
                                     payload={"question": "When?", "include_sources": True},
                                     code=3 if status == 403 else 5, error=reason)
                self.assertIn(hint, data["error"]["message"])

    def test_choose_role_and_correct_question_options(self):
        help_text = self.invoke(["ask", "--help"], json_output=False)
        for hint in ("localrag roles list", "localrag models list", "concise", "ru", "1-50"):
            self.assertIn(hint, " ".join(help_text.split()))
        error = self.invoke(["ask", "private question", "--top-k", "untrusted"], 2)["error"]
        self.assertIn("localrag ask --help", error["message"])
        self.assertEqual(self.http.calls, [])
        self.env["LOCALRAG_API_KEY"] = KEY
        reply = {"error": {"code": "validation_error", "message": "untrusted",
                           "request_id": "bad-options", "retryable": False}}
        for option, value, field, hint in [
                ("--language", "russian", "answer_language", "--language"),
                ("--role", "missing", "role", "localrag roles list"),
                ("--role-style", "short", "role_style", "concise"),
                ("--top-k", "10", "top_k", "--top-k")]:
            with self.subTest(option=option):
                payload = {"question": "private question", "include_sources": True,
                           field: int(value) if field == "top_k" else value}
                data = self.exchange(["ask", "private question", option, value], "/api/v1/query", 422,
                                     reply, method="POST", payload=payload, code=4, error="validation_error")
                self.assertIn(hint, data["error"]["message"])
                self.assertEqual(data["error"]["request_id"], "bad-options")
                self.assertNotIn("private question", str(data))
        role = {"id": "custom-review", "name": "Проверка фактов", "custom": True}
        builtin = {"id": "analyst", "name": "Analyst", "custom": False}
        choices = self.exchange(["roles", "list"], "/api/v1/roles", 200,
                                {"default_role": "analyst", "roles": [builtin, role],
                                 "styles": ["concise"], "languages": ["ru"]})
        self.exchange(["ask", "Когда?", "--role", choices["roles"][1]["id"],
                       "--language", choices["languages"][0], "--role-style", choices["styles"][0]],
                      "/api/v1/query", 200, {"answer": "В пятницу.", "sources": []}, method="POST",
                      payload={"question": "Когда?", "role": role["id"], "role_style": "concise",
                               "answer_language": "ru", "include_sources": True})

    def test_ask_reports_dependency_failure_without_retry(self):
        self.env["LOCALRAG_API_KEY"] = KEY
        reply = {"error": {"code": "dependency_unavailable", "message": "untrusted",
                           "request_id": "req_partial", "retryable": True}}
        data = self.exchange(["ask", "When?"], "/api/v1/query", 503, reply, method="POST",
                             payload={"question": "When?", "include_sources": True},
                             code=5, error="dependency_unavailable")
        self.assertEqual(data["error"]["request_id"], "req_partial")
        self.assertIn("localrag models list", data["error"]["message"])
        self.assertIs(data["error"]["retryable"], True)
        self.assertNotIn("answer", data)

    def test_ask_preserves_source_locations_without_forcing_top_k(self):
        self.env["LOCALRAG_API_KEY"] = KEY
        rows = [{"file": "report.pdf", "page": 1, "line_start": 4, "line_end": 5, "excerpt": "Tallinn"},
                {"file": "report.pdf", "synthetic": True, "excerpt": "Report"}]
        self.http.reply = (200, {"answer": "Office", "sources": rows})
        output = self.invoke(["ask", "Where?"], json_output=False)
        self.assertIn("[report.pdf: page 1, lines 4-5]\nTallinn", output)
        self.assertIn("[report.pdf: filename metadata]\nReport", output)
        self.assertEqual(self.http.calls, [("POST", "/api/v1/query", "Bearer " + KEY,
                                            {"question": "Where?", "include_sources": True})])
        self.exchange(["ask", "Where?", "--top-k", "3"], "/api/v1/query", 200,
                      {"answer": "untrusted", "sources": [*rows, dict(rows[1], page=1)]}, method="POST",
                      payload={"question": "Where?", "include_sources": True, "top_k": 3},
                      code=4, error="invalid_response")

    def test_ask_rejects_excess_fragments_before_output(self):
        self.env["LOCALRAG_API_KEY"] = KEY
        path = "/api/v1/query"
        row = {"file": "report.txt", "excerpt": "Passage"}
        for flags, payload, limit in (([], {}, 8), (["--top-k", "1"], {"top_k": 1}, 1)):
            with self.subTest(flags=flags):
                ask = ["ask", "Where?", *flags]
                body = {"question": "Where?", "include_sources": True, **payload}
                self.exchange(ask, path, 200, {"answer": "OK", "sources": [row] * limit},
                              method="POST", payload=body)
                reply = {"answer": "untrusted answer", "sources": [row] * (limit + 1)}
                self.exchange(ask, path, 200, reply, method="POST", payload=body, code=4, error="invalid_response")
                self.http.calls.clear()
                self.invoke(ask, 4, json_output=False)
                self.assertEqual(self.http.calls, [("POST", path, "Bearer " + KEY, body)])

    def test_ask_checks_query_metadata_before_output(self):
        self.env["LOCALRAG_API_KEY"] = KEY
        path = "/api/v1/query"
        ask = ["ask", "Where?", "--model", "org/model", "--role", "engineer",
               "--role-style", "concise", "--language", "en", "--request-id", "probe"]
        choices = {"model": "org/model", "role": "engineer", "role_style": "concise", "answer_language": "en"}
        payload = {"question": "Where?", "include_sources": True, **choices}
        reply = {"request_id": "probe", "answer": "Office", "sources": [], "index_revision": "idx_1",
                 "duration_ms": 0, "extension": {"v": 2}, **choices}
        self.exchange(ask, path, 200, reply, method="POST", payload=payload)
        for field, value in (("model", "org/model:latest"), ("duration_ms", True), ("index_revision", {})):
            with self.subTest(field=field):
                bad = {**reply, field: value, "answer": "untrusted answer",
                       "sources": [{"file": "report.txt", "excerpt": "untrusted evidence"}]}
                result = self.exchange(ask, path, 200, bad, method="POST", payload=payload,
                                       code=4, error="invalid_response")
                self.assertEqual(result["error"]["request_id"], "probe")
                self.assertFalse(result["error"]["retryable"])
                self.http.calls.clear()
                self.invoke(ask, 4, json_output=False)
                self.assertEqual(self.http.calls, [("POST", path, "Bearer " + KEY, payload)])

    def test_ask_checks_returned_sources_before_writing_either_format(self):
        self.env["LOCALRAG_API_KEY"] = KEY
        path = "/api/v1/query"
        ask = ["ask", "Where?", "--request-id", "probe"]
        payload = {"question": "Where?", "include_sources": False}
        self.exchange(ask + ["--no-sources"], path, 200,
                      {"answer": "Москва", "request_id": "probe", "sources": [], "index_revision": "idx_test"},
                      method="POST", payload=payload)
        for flags, file in [(["--no-sources"], "untrusted/file.txt"), ([], "../untrusted.txt")]:
            with self.subTest(flags=flags):
                reply = {"answer": "untrusted answer", "request_id": "probe",
                         "sources": [{"file": file, "excerpt": "untrusted"}]}
                body = dict(payload, include_sources=not flags)
                result = self.exchange(ask + flags, path, 200, reply, method="POST", payload=body,
                                       code=4, error="invalid_response")
                self.assertEqual(result["error"]["request_id"], "probe")
                self.assertFalse(result["error"]["retryable"])
                self.http.calls.clear()
                self.invoke(ask + flags, 4, json_output=False)
                self.assertEqual(self.http.calls, [("POST", path, "Bearer " + KEY, body)])

    def test_mismatched_http_ids_do_not_publish_an_answer_or_receipt(self):
        self.env["LOCALRAG_API_KEY"] = KEY
        cases = [
            (["ask", "Where?"], "/api/v1/query", 200, {"answer": "untrusted", "request_id": "other"},
             {"question": "Where?", "include_sources": True}),
            (["index", "rebuild"], "/api/v1/index/rebuild", 202, JOB, {}),
        ]
        for args, path, status, reply, payload in cases:
            with self.subTest(path=path):
                command = args + ["--request-id", "current"]
                result = self.exchange(command, path, status, reply, method="POST", payload=payload,
                                       code=4, error="invalid_response")
                self.assertEqual(result["error"]["request_id"], "current")
                self.assertFalse(result["error"]["retryable"])
                self.assertNotIn("job_id", result)
                self.assertNotIn("answer", result)
                self.http.calls.clear()
                self.invoke(command, 4, json_output=False)
                self.assertEqual(self.http.calls, [("POST", path, "Bearer " + KEY, payload)])

    def test_duplicate_server_in_file_stops_installed_client_before_request(self):
        config = Path(self.env["LOCALRAG_CLIENT_CONFIG"])
        config.write_text('{"server":"untrusted","server":' + json.dumps(self.url) + '}', encoding="utf-8")
        self.env["LOCALRAG_API_KEY"] = KEY
        reply = self.invoke(["status"], 2)
        self.assertEqual(reply["error"]["code"], "invalid_config")
        self.invoke(["ask", "Where?"], 2, json_output=False)
        self.assertEqual(self.http.calls, [])

    def test_duplicate_fields_do_not_publish_an_answer_or_receipt(self):
        self.env["LOCALRAG_API_KEY"] = KEY
        receipt = b'{"job_id":"untrusted",' + json.dumps(JOB).encode()[1:]
        for args, path, status, reply, payload in [
            (["ask", "Where?"], "/api/v1/query", 200,
             b'{"request_id":"other","request_id":"test-request","answer":"untrusted"}',
             {"question": "Where?", "include_sources": True}),
            (["index", "rebuild"], "/api/v1/index/rebuild", 202, receipt, {}),
        ]:
            with self.subTest(path=path):
                result = self.exchange(args + ["--request-id", "test-request"], path, status, reply,
                                       method="POST", payload=payload, code=4, error="invalid_response")
                self.assertEqual(result["error"]["request_id"], "test-request")
                self.assertFalse(result["error"]["retryable"])
                self.assertNotIn("job_id", result)
                self.assertNotIn("answer", result)
                if status == 202:
                    self.assertIn("check server state", result["error"]["message"])

    def test_invalid_or_sensitive_id_is_not_sent(self):
        self.env["LOCALRAG_API_KEY"] = KEY
        for value in ("", "trace-" + KEY, "trace-" + hashlib.sha256(KEY.encode()).hexdigest()):
            with self.subTest(empty=not value):
                result = self.invoke(["status", "--request-id", value], 2)
                self.assertEqual(result["error"]["code"], "invalid_request_id")
                self.assertIsNone(result["error"]["request_id"])
        self.assertEqual(self.http.calls, [])

    def test_server_generated_and_rewritten_request_ids(self):
        self.env["LOCALRAG_API_KEY"] = KEY
        path = "/api/v1/query"
        payload = {"question": "Where?", "include_sources": True}
        ask = ["ask", "Where?"]
        self.http.response_ids = ["api:host/1=2"]
        self.exchange(ask, path, 200, {"answer": "Office", "request_id": "api:host/1=2"},
                      method="POST", payload=payload)
        self.http.response_ids = []
        self.exchange(ask + ["--request-id", "current"], path, 200, {"answer": "Office", "request_id": "current"},
                      method="POST", payload=payload)
        for ids, flags, body in [
            (["other"], ["--request-id", "current"], {"request_id": "other"}),
            (["service"], [], {"request_id": "other"}),
            (["service"], [], {}),
            (["one", "two"], [], {"request_id": "one"}),
            ([KEY], [], {"request_id": KEY}),
            ([], [], {"request_id": KEY}),
            ([], [], {"request_id": hashlib.sha256(KEY.encode()).hexdigest().upper()}),
            ([], ["--request-id", "current"], {"request_id": "other"}),
            ([], ["--request-id", "current"], {}),
        ]:
            with self.subTest(count=len(ids), explicit=bool(flags), has_id=bool(body)):
                self.http.response_ids = ids
                result = self.exchange(ask + flags, path, 200, {"answer": "untrusted", **body},
                                       method="POST", payload=payload, code=4, error="invalid_response")
                self.assertEqual(result["error"]["request_id"], "current" if flags else None)

    def test_readiness_requires_a_fresh_http_reply(self):
        for _ in range(2):
            self.exchange(["status"], "/health/ready", 200, {"status": "ready"})
        first, second = self.http.reads
        self.assertEqual([len(first[0]), len(second[0])], [1, 1])
        self.assertNotEqual(first[0], second[0])
        self.assertEqual(first[1], "no-cache, no-store")
        self.http.response_ids = first[0]
        result = self.exchange(["status"], "/health/ready", 200, {"status": "ready", "detail": "untrusted"},
                               code=4, error="invalid_response")
        self.assertEqual(result["error"]["request_id"], self.http.reads[-1][0][0])

    def test_poll_requires_one_current_http_id_and_keeps_submission_id(self):
        self.env["LOCALRAG_API_KEY"] = KEY
        args = ["jobs", "get", JOB["job_id"], "--request-id", "poll"]
        path = "/api/v1/jobs/test-job"
        self.exchange(args, path, 200, JOB)
        self.assertEqual(self.http.reads, [(["poll"], "no-cache, no-store")])
        for ids in ([], ["untrusted"], [JOB["request_id"]], ["poll", "poll"], ["poll", "untrusted"]):
            with self.subTest(ids=ids):
                self.http.response_ids = ids
                result = self.exchange(args, path, 200, JOB, code=4, error="invalid_response")
                self.assertEqual(result["error"]["request_id"], "poll")

    def test_private_submission_id_is_rejected_during_poll(self):
        self.env["LOCALRAG_API_KEY"] = KEY
        args = ["jobs", "get", JOB["job_id"], "--request-id", "poll"]
        for value in (KEY, hashlib.sha256(KEY.encode()).hexdigest().upper()):
            with self.subTest(length=len(value)):
                result = self.exchange(args, "/api/v1/jobs/test-job", 200, dict(JOB, request_id="job-" + value),
                                       code=4, error="invalid_response")
                self.assertEqual(result["error"]["request_id"], "poll")
                self.http.calls.clear()
                self.invoke(args, 4, json_output=False)
                self.assertEqual(self.http.calls, [("GET", "/api/v1/jobs/test-job", "Bearer " + KEY, None)])

    def test_submissions_and_terminal_states(self):
        self.env["LOCALRAG_API_KEY"] = KEY
        receipt = self.exchange(["index", "rebuild", "--request-id", JOB["request_id"]],
                                "/api/v1/index/rebuild", 202, JOB, method="POST", payload={})
        done = dict(receipt, status="succeeded", started_at=JOB["created_at"], finished_at=JOB["created_at"],
                    result=INDEX)
        self.exchange(["jobs", "get", receipt["job_id"], "--request-id", "poll"], "/api/v1/jobs/test-job", 200, done)
        pull = dict(JOB, kind="model_pull", job_id="test-pull")
        self.exchange(["models", "pull", MODEL], "/api/v1/admin/models/pull", 202, pull, method="POST",
                      payload={"model": MODEL})
        failed = dict(pull, status="failed", started_at=JOB["created_at"], finished_at=JOB["created_at"],
                      error={"code": "operation_failed", "message": "Pull failed.", "retryable": True,
                             "request_id": JOB["request_id"]})
        self.exchange(["jobs", "get", pull["job_id"]], "/api/v1/jobs/test-pull", 200, failed)
        self.exchange(["models", "delete", MODEL], "/api/v1/admin/models/org%2Fmodel%3Atag", 202,
                      dict(JOB, kind="model_delete", job_id="test-delete"), method="DELETE")

    def test_first_pull_during_indexing_suggests_a_read_without_replaying(self):
        admin = self.cwd / "admin.key"
        admin.write_text(KEY, encoding="utf-8")
        admin.chmod(0o600)
        busy = {"error": {"code": "operation_conflict", "message": "untrusted",
                          "request_id": "first-pull", "retryable": True}}
        data = self.exchange(["models", "pull", MODEL, "--key-file", "admin.key"],
                             "/api/v1/admin/models/pull", 409, busy, method="POST",
                             payload={"model": MODEL}, code=4, error="operation_conflict")
        self.assertIn("localrag index status", data["error"]["message"])

    def test_conflict_retry_hint_does_not_repeat_a_mutation(self):
        self.env["LOCALRAG_API_KEY"] = KEY
        for retryable in (True, False):
            with self.subTest(retryable=retryable):
                reply = {"error": {"code": "operation_conflict", "message": "untrusted",
                                   "request_id": "req_conflict", "retryable": retryable}}
                data = self.exchange(["models", "delete", MODEL], "/api/v1/admin/models/org%2Fmodel%3Atag",
                                     409, reply, method="DELETE", code=4, error="operation_conflict")
                self.assertIs(data["error"]["retryable"], retryable)
                self.assertEqual(data["error"]["request_id"], "req_conflict")

    def test_errors_do_not_repeat_requests(self):
        self.env["LOCALRAG_API_KEY"] = KEY
        self.exchange(["roles", "list"], "/api/v1/roles", 401, {"message": "untrusted"},
                      code=3, error="unauthorized")
        self.exchange(["config", "show"], "/api/v1/admin/config", 403, {"message": "untrusted"},
                      code=3, error="forbidden")
        self.exchange(["jobs", "get", "other"], "/api/v1/jobs/other", 200, JOB, code=4, error="invalid_response")
        for status, body, error in ((409, {}, "http_error"), (202, dict(JOB, kind="model_pull"), "invalid_response"),
                                    (202, b'{"job_id":"untrusted', "invalid_response")):
            with self.subTest(status=status, error=error):
                self.exchange(["index", "rebuild"], "/api/v1/index/rebuild", status, body,
                              method="POST", payload={}, code=4, error=error)
