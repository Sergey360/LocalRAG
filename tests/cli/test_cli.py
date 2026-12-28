"""Client-only tests: unittest avoids importing the server's pytest fixtures."""
import contextlib
import hashlib
import io
import json
import os
from http.client import IncompleteRead
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch
from types import SimpleNamespace
from urllib.error import HTTPError, URLError
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from localrag import cli


INDEX = {"status": "empty", "ready": False, "indexed_file_count": 0, "index_revision": None, "needs_reindex": True}
MODELS = {"default_model": "org/model:9b", "models": [{"name": "org/model:9b", "available": True}]}
ROLES = {"default_role": "analyst", "roles": [{"id": "analyst", "name": "Аналитик", "custom": False}],
         "languages": ["ru", "en"], "styles": ["balanced"]}
CONFIG = {"mode": "server", "ui_enabled": False, "auth_enabled": True, "admin_enabled": True,
          "default_model": "org/model:9b", "allowed_models": ["org/model:9b"], "max_queue_size": 0,
          "concurrent_queries": 1, "query_timeout_seconds": 300.0, "max_body_bytes": 65536,
          "max_question_chars": 8000, "max_top_k": 50, "jobs_lifecycle": "process_memory"}
JOB = {"job_id": "job/one", "request_id": "req-1", "kind": "index_rebuild", "status": "queued",
       "created_at": "2026-10-14T12:00:00+00:00", "started_at": None, "finished_at": None,
       "result": None, "error": None}


class Transport:
    def __init__(self, data=None, failure=None, status=200):
        self.data = data if data is not None else {"ok": True}
        self.failure = failure
        self.status = status
        self.calls = []

    def open(self, req, timeout):
        self.calls.append((req, timeout))
        if self.failure:
            raise self.failure
        response = io.BytesIO(json.dumps(self.data).encode())
        response.status = self.status
        return response


class CLITests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.config = Path(self.tmp.name) / "client.json"
        self.config.write_text('{}', encoding="utf-8")
        self.config.chmod(0o600)
        isolated_env = {key: value for key, value in os.environ.items() if not key.startswith("LOCALRAG_")}
        isolated_env.update({"LOCALRAG_CLIENT_CONFIG": str(self.config), "LOCALRAG_API_KEY": "private-test-token"})
        self.env = patch.dict(os.environ, isolated_env, clear=True)
        self.env.start()
        self.addCleanup(self.env.stop)

    def run_cli(self, argv, transport=None):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(argv, opener=transport or Transport())
        return code, out.getvalue(), err.getvalue()

    def test_query_payload_unicode_headers_and_global_flags(self):
        transport = Transport({"answer": "Ответ", "sources": []})
        code, out, err = self.run_cli(["--json", "--server", "http://example.test/prefix", "ask", "Вопрос",
                                       "--model", "org/model:9b", "--role", "analyst", "--language", "ru",
                                       "--role-style", "concise", "--top-k", "8", "--timeout", "4", "--request-id", "req-1"], transport)
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(json.loads(out)["answer"], "Ответ")
        req, timeout = transport.calls[0]
        self.assertEqual(req.full_url, "http://example.test/prefix/api/v1/query")
        self.assertEqual(timeout, 4)
        self.assertEqual(req.get_header("Authorization"), "Bearer private-test-token")
        self.assertEqual(req.get_header("X-request-id"), "req-1")
        self.assertEqual(json.loads(req.data), {"question": "Вопрос", "model": "org/model:9b", "role": "analyst",
                                               "role_style": "concise", "answer_language": "ru", "top_k": 8, "include_sources": True})

    def test_all_routes_and_percent_encoding(self):
        cases = [(["index", "status"], "GET", "/api/v1/index", None, INDEX),
                 (["index", "rebuild"], "POST", "/api/v1/index/rebuild", {}, JOB),
                 (["jobs", "get", "job/one"], "GET", "/api/v1/jobs/job%2Fone", None, JOB),
                 (["models", "list"], "GET", "/api/v1/models", None, MODELS),
                 (["models", "pull", "org/model:9b"], "POST", "/api/v1/admin/models/pull",
                  {"model": "org/model:9b"}, dict(JOB, kind="model_pull")),
                 (["models", "delete", "org/model:9b"], "DELETE", "/api/v1/admin/models/org%2Fmodel%3A9b",
                  None, dict(JOB, kind="model_delete")),
                 (["roles", "list"], "GET", "/api/v1/roles", None, ROLES),
                 (["config", "show"], "GET", "/api/v1/admin/config", None, CONFIG)]
        for argv, method, path, payload, response in cases:
            with self.subTest(argv=argv):
                transport = Transport(response, status=200 if method == "GET" else 202)
                code, out, err = self.run_cli(argv + ["--json"], transport)
                self.assertEqual((code, err), (0, ""))
                self.assertEqual(json.loads(out), response)
                req, _ = transport.calls[0]
                self.assertEqual(req.method, method)
                self.assertTrue(req.full_url.endswith(path))
                self.assertEqual(json.loads(req.data) if req.data else None, payload)

    def test_ask_rejects_conflicting_explicit_choices(self):
        command = ["ask", "Where?", "--model", "org/model", "--role", "archivist",
                   "--role-style", "detailed", "--language", "ru"]
        reply = {"answer": "untrusted answer", "request_id": "probe", "model": "org/model",
                 "role": "archivist", "role_style": "detailed", "answer_language": "ru"}
        for field, value in (("model", "org/model:latest"), ("role", "analyst"),
                             ("role_style", "balanced"), ("answer_language", "en")):
            with self.subTest(field=field):
                self.assert_rejected_response(command, {**reply, field: value})

    def test_ask_checks_metadata_even_when_server_selects_defaults(self):
        reply = {"answer": "untrusted answer", "request_id": "probe"}
        for field, value in (("model", {}), ("role", " "), ("role_style", False),
                             ("answer_language", None), ("index_revision", {"id": "untrusted"}),
                             ("index_revision", " "), ("duration_ms", True), ("duration_ms", -1),
                             ("duration_ms", 1.5), ("duration_ms", "50")):
            with self.subTest(field=field, value=value):
                self.assert_rejected_response(["ask", "Where?", "--no-sources"], {**reply, field: value})

    def test_ask_preserves_inherited_metadata_and_extensions(self):
        reply = {"answer": "Ответ", "model": "org/model:latest", "role": "custom-editor",
                 "role_style": "detailed", "answer_language": "ru", "duration_ms": 0,
                 "index_revision": None, "extension": {"v": 2}}
        transport = Transport(reply)
        code, out, err = self.run_cli(["ask", "Where?", "--role", "custom-editor", "--json"], transport)
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(json.loads(out), reply)
        self.assertEqual(len(transport.calls), 1)
        self.assertEqual(json.loads(transport.calls[0][0].data),
                         {"question": "Where?", "role": "custom-editor", "include_sources": True})

    def test_terminal_wait_hint_precedes_ask_only_when_both_streams_are_interactive(self):
        for stdout_tty, stderr_tty, options in [
            (True, True, []), (True, False, []), (False, True, []), (True, True, ["--json"]),
        ]:
            with self.subTest(stdout=stdout_tty, stderr=stderr_tty, options=options):
                output, errors = io.StringIO(), io.StringIO()
                output.isatty = lambda: stdout_tty
                errors.isatty = lambda: stderr_tty
                before_open = []

                class Probe(Transport):
                    def open(self, req, timeout):
                        before_open.append((output.getvalue(), errors.getvalue()))
                        return super().open(req, timeout)

                with contextlib.redirect_stdout(output), contextlib.redirect_stderr(errors):
                    code = cli.main(["ask", "private-question", *options], opener=Probe({"answer": "Friday"}))
                self.assertEqual(code, 0)
                hint = errors.getvalue()
                self.assertEqual(before_open, [("", hint)])
                if stdout_tty and stderr_tty and not options:
                    self.assertIn("Waiting", hint)
                    self.assertNotIn("private", hint)
                else:
                    self.assertEqual(hint, "")
                if options:
                    self.assertEqual(json.loads(output.getvalue()), {"answer": "Friday"})
                else:
                    self.assertEqual(output.getvalue(), "Friday\n")

    def test_terminal_ask_reports_the_selected_model_and_server_time(self):
        source = {"file": "report.txt", "line_start": 3, "line_end": 3, "excerpt": "Submit by Friday."}
        reply = {"answer": "Friday", "model": "team/text:mini", "duration_ms": 12004, "sources": [source]}

        def terminal(payload, *options):
            output, errors = io.StringIO(), io.StringIO()
            output.isatty = lambda: True
            transport = Transport(payload)
            with contextlib.redirect_stdout(output), contextlib.redirect_stderr(errors):
                result = cli.main(["ask", "When?", *options], opener=transport)
            self.assertEqual((result, errors.getvalue(), len(transport.calls)), (0, "", 1))
            return output.getvalue()

        citations = "\n[report.txt: line 3]\nSubmit by Friday.\n"
        self.assertEqual(terminal(reply), "Friday\n\nModel  team/text:mini  |  Server time  12.004 s\n" + citations)
        self.assertEqual(terminal({"answer": "Friday"}), "Friday\n")
        self.assertEqual(terminal(dict(reply, model="private-test-token", duration_ms=0, sources=[]), "--no-sources"),
                         "Friday\n\nServer time  0.000 s\n")
        self.assertEqual(json.loads(terminal(reply, "--json")), reply)
        self.assertEqual(self.run_cli(["ask", "When?"], Transport(reply)), (0, "Friday\n" + citations, ""))

    def test_ask_limits_fragments_per_query_including_filename_headers(self):
        for flags, limit in (([], 8), (["--top-k", "1"], 1), (["--top-k", "50"], 50)):
            with self.subTest(flags=flags):
                command = ["ask", "Where?", *flags]
                rows = [{"file": "report.txt", "excerpt": str(i)} for i in range(limit)]
                reply = {"answer": "Here", "sources": rows}
                transport = Transport(reply)
                code, out, err = self.run_cli(command + ["--json"], transport)
                self.assertEqual((code, err), (0, ""))
                self.assertEqual(json.loads(out), reply)
                self.assertEqual(json.loads(transport.calls[0][0].data).get("top_k"), limit if flags else None)
                header = {"file": "report.txt", "excerpt": "untrusted metadata", "synthetic": True}
                self.assert_rejected_response(command, {"answer": "untrusted", "sources": [*rows, header]})

    def test_ask_rejects_success_for_out_of_range_top_k(self):
        for invalid in ("0", "51"):
            self.assert_rejected_response(["ask", "Where?", "--top-k", invalid], {"answer": "untrusted"})

    def test_no_sources_rejects_unexpected_excerpts_before_output(self):
        self.assert_rejected_response(["ask", "Where?", "--no-sources"], {
            "answer": "untrusted answer", "request_id": "untrusted-id",
            "sources": [{"file": "notes/untrusted.txt", "excerpt": "untrusted excerpt"}],
        })

    def test_no_sources_preserves_answer_and_extra_metadata(self):
        for fields in ({}, {"sources": []}):
            reply = {"answer": "Ответ", "index_revision": "idx_1", "extra": {"v": 2}, **fields}
            transport = Transport(reply)
            code, out, err = self.run_cli(["ask", "Where?", "--no-sources", "--json"], transport)
            self.assertEqual((code, err), (0, ""))
            self.assertEqual(json.loads(out), reply)
            self.assertEqual(len(transport.calls), 1)
            self.assertEqual(json.loads(transport.calls[0][0].data), {"question": "Where?", "include_sources": False})

    def assert_rejected_response(self, command, data, status=200):
        for flags in ([], ["--json"]):
            with self.subTest(command=command, status=status, flags=flags):
                transport = Transport(data, status=status)
                code, out, err = self.run_cli(command + ["--request-id", "probe"] + flags, transport)
                self.assertEqual(len(transport.calls), 1)
                self.assertEqual(code, 4)
                for private in ("untrusted", "private-test-token", "Traceback"):
                    self.assertNotIn(private, out + err)
                if flags:
                    self.assertEqual(err, "")
                    error = json.loads(out)["error"]
                    self.assertEqual((error["code"], error["request_id"]), ("invalid_response", "probe"))
                    self.assertFalse(error["retryable"])
                else:
                    self.assertEqual(out, "")
                    self.assertIn("localrag:", err)

    def test_read_commands_validate_all_rows_and_required_types(self):
        for argv, data in [
            (["index", "status"], dict(INDEX, ready=1)),
            (["index", "status"], dict(INDEX, indexed_file_count=True)),
            (["index", "status"], dict(INDEX, index_revision=1)),
            (["index", "status"], {k: v for k, v in INDEX.items() if k != "index_revision"}),
            (["models", "list"], dict(MODELS, models=MODELS["models"] + [{"name": "untrusted"}])),
            (["models", "list"], dict(MODELS, models="untrusted")),
            (["models", "list"], dict(MODELS, model_changes_enabled="false")),
            (["roles", "list"], dict(ROLES, languages=["en", 3])),
            (["roles", "list"], dict(ROLES, roles=[dict(ROLES["roles"][0], custom=1)])),
            (["config", "show"], dict(CONFIG, allowed_models=["ok", False])),
            (["config", "show"], dict(CONFIG, concurrent_queries=True)),
            (["config", "show"], dict(CONFIG, mode=[])),
            (["config", "show"], dict(CONFIG, query_timeout_seconds="300")),
            (["config", "show"], {"ok": True, "detail": "untrusted"}),
        ]:
            self.assert_rejected_response(argv, data)

    def test_read_commands_reject_unconfirmed_success_before_output(self):
        for args, reply in [(["status"], {"status": "ready"}), (["index", "status"], INDEX),
                            (["models", "list"], MODELS), (["roles", "list"], ROLES),
                            (["config", "show"], CONFIG), (["jobs", "get", JOB["job_id"]], JOB)]:
            for flags in ([], ["--json"]):
                with self.subTest(args=args, flags=flags):
                    body = io.BytesIO(json.dumps(dict(reply, detail="untrusted")).encode())
                    body.status = 200
                    body.headers = {"x-request-id": "previous"}
                    transport = Mock()
                    transport.open.return_value = body
                    code, out, err = self.run_cli(args + flags + ["--request-id", "current"], transport)
                    self.assertEqual(code, 4)
                    self.assertNotIn("untrusted", out + err)
                    self.assertNotIn("previous", out + err)
                    if flags:
                        detail = json.loads(out)["error"]
                        self.assertEqual((detail["code"], detail["request_id"]), ("invalid_response", "current"))
                    else:
                        self.assertEqual(out, "")
                    self.assertTrue(body.closed)
                    transport.open.assert_called_once()
                    req = transport.open.call_args.args[0]
                    self.assertEqual(req.get_header("Cache-control"), "no-cache, no-store")
                    self.assertEqual(req.get_header("X-request-id"), "current")

    def test_automatic_read_id_is_per_exchange(self):
        config = {"server": "http://example.test", "api_key": "test-key", "timeout": 1, "request_id": None}
        transport = Transport(INDEX)
        client = cli.HTTPClient(config, transport)
        for _ in range(2):
            self.assertEqual(client.call("GET", "/api/v1/index"), INDEX)
        ids = [req.get_header("X-request-id") for req, _ in transport.calls]
        self.assertIsNone(config["request_id"])
        self.assertTrue(all(cli.safe_token(value, config["api_key"], 128, "-_.") for value in ids))
        self.assertEqual(len(set(ids)), 2)

    def test_read_id_cannot_expose_an_inline_key(self):
        body = io.BytesIO(b'{"status": "ready"}')
        body.headers = {"x-request-id": "safe"}
        transport = Mock()
        transport.open.return_value = body
        with patch.object(cli.secrets, "token_urlsafe", side_effect=["private-test-token", "safe"]):
            code, out, err = self.run_cli(["status", "--json"], transport)
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(json.loads(out), {"status": "ready"})
        transport.open.assert_called_once()
        req = transport.open.call_args.args[0]
        self.assertEqual(req.get_header("X-request-id"), "safe")
        self.assertIsNone(req.get_header("Authorization"))

    def test_read_commands_keep_extensions_and_use_command_renderer(self):
        for args, data in [(["status"], {"status": "ready"}), (["index", "status"], INDEX),
                           (["models", "list"], MODELS), (["roles", "list"], ROLES),
                           (["config", "show"], CONFIG)]:
            value = dict(data, answer="Дополнительное поле", sources=None)
            for flags in ([], ["--json"]):
                with self.subTest(args=args, flags=flags):
                    code, out, err = self.run_cli(args + flags, Transport(value))
                    self.assertEqual((code, err), (0, ""))
                    self.assertEqual(json.loads(out), value)

    def test_first_run_in_terminal_gives_next_step_and_preserves_script_output(self):
        def terminal(args, data, status=200):
            transport = Transport(data, status=status)
            out, err = io.StringIO(), io.StringIO()
            out.isatty = lambda: True
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                code = cli.main(args, opener=transport)
            self.assertEqual((code, err.getvalue(), len(transport.calls)), (0, "", 1))
            self.assertNotIn("private-test-token", out.getvalue())
            return out.getvalue()

        self.assertIn("Server ready", terminal(["status"], {"status": "ready"}))
        indexing = terminal(["index", "status"], dict(INDEX, status="indexing"))
        self.assertIn("Wait for indexing", indexing)
        self.assertNotIn("rebuild", indexing)
        catalog = {"default_model": "org/tiny:tag", "models": [
            {"name": "other", "available": True}, {"name": "org/tiny:tag", "available": False}]}
        listing = terminal(["models", "list"], catalog)
        self.assertTrue(listing.startswith("Default  org/tiny:tag  (unavailable)"))
        self.assertIn("other  (available)", listing)
        ask = 'localrag ask --model other "Your question"'
        pull = "localrag models pull org/tiny:tag"
        self.assertIn(ask, listing)
        self.assertIn(pull, listing)
        self.assertLess(listing.index(ask), listing.index(pull))
        self.assertNotIn("ask --model", terminal(["models", "list"], MODELS))
        self.assertNotIn("ask --model", terminal(["models", "list"], dict(catalog, models=catalog["models"][1:])))
        self.assertEqual(json.loads(terminal(["models", "list", "--json"], catalog)), catalog)
        self.assertEqual(json.loads(self.run_cli(["models", "list"], Transport(catalog))[1]), catalog)
        read_only = dict(catalog, model_changes_enabled=False)
        listing = terminal(["models", "list"], read_only)
        self.assertIn("other  (available)", listing)
        self.assertIn("Model changes are disabled", listing)
        self.assertIn("localrag ask --model other", listing)
        self.assertNotIn("models pull", listing)
        self.assertEqual(json.loads(terminal(["models", "list", "--json"], read_only)), read_only)
        missing = dict(read_only, models=[catalog["models"][1]])
        listing = terminal(["models", "list"], missing)
        self.assertIn("LLM_MODEL", listing)
        self.assertIn("tags", listing)
        self.assertNotIn("models pull", listing)
        self.assertNotIn("ask --model", listing)

        roles = dict(ROLES, roles=[{"id": "custom-review", "name": "Проверка фактов", "custom": True},
                                   *ROLES["roles"]], extra="private-test-token")
        overview = terminal(["roles", "list"], roles)
        self.assertTrue(overview.startswith("Default  --role analyst  (Аналитик)"))
        self.assertIn("Custom  --role custom-review  (Проверка фактов)", overview)
        self.assertIn("--role-style  balanced", overview)
        self.assertIn("--language  ru, en", overview)
        self.assertNotIn("detailed", overview)
        digest = hashlib.sha256(b"private-test-token").hexdigest()
        dirty = dict(ROLES, roles=[dict(ROLES["roles"][0], name="private-test-token"),
                                   {"id": "custom-review", "custom": True, "name": digest}],
                     styles=["concise", "\x1b[31m"], languages=["ru", "private-test-token"])
        redacted = terminal(["roles", "list"], dirty)
        self.assertNotIn("\x1b", redacted)
        self.assertNotIn(digest, redacted)
        self.assertEqual(json.loads(terminal(["roles", "list", "--json"], ROLES)), ROLES)

        job = dict(JOB, kind="model_pull")
        receipt = terminal(["models", "pull", catalog["default_model"]], job, 202)
        self.assertIn("queued", receipt)
        self.assertIn("localrag jobs get job/one", receipt)
        done = dict(job, started_at=job["created_at"], finished_at=job["created_at"])
        poll = ["jobs", "get", job["job_id"]]
        error = dict(code="dependency_unavailable", message="private-test-token", request_id="req-1", retryable=False)
        failed = terminal(poll, dict(done, status="failed", error=error))
        self.assertIn("failed", failed)
        self.assertIn("req-1", failed)
        self.assertIn("localrag models list", failed)
        result = dict(INDEX, status="ready_loaded", ready=True, needs_reindex=False,
                      indexed_file_count=1, index_revision="idx_1")
        finished = terminal(poll, dict(done, status="succeeded", kind="index_rebuild", result=result))
        self.assertIn("succeeded", finished)
        self.assertIn("1 file", finished)
        self.assertIn("idx_1", finished)

    def test_terminal_next_command_targets_the_selected_server(self):
        import shlex

        os.environ["LOCALRAG_SERVER"] = "https://previous.example.invalid"
        server = "http://127.0.0.1:7861"
        profile = self.config.parent / "chosen profile.json"
        profile.write_text("{}", encoding="utf-8")
        profile.chmod(0o600)
        admin = self.config.parent / "admin key"
        admin.write_text("temporary-admin-token", encoding="utf-8")
        admin.chmod(0o600)
        options = ["--server", server, "--config", str(profile), "--key-file", str(admin)]

        def suggestion(args, data, status, prefix):
            out = io.StringIO()
            out.isatty = lambda: True
            transport = Transport(data, status=status)
            with contextlib.redirect_stdout(out):
                self.assertEqual(cli.main(args + options, opener=transport), 0)
            self.assertEqual(len(transport.calls), 1)
            text = out.getvalue()
            self.assertNotIn("temporary-admin-token", text)
            self.assertNotIn("previous.example.invalid", text)
            line = next(line for line in text.splitlines() if prefix in line)
            return shlex.split(line)[1:]

        poll = suggestion(["index", "rebuild"], JOB, 202, "localrag jobs get ")
        read = Transport(JOB)
        self.assertEqual(self.run_cli(poll, read)[0], 0)
        (request, _), = read.calls
        self.assertEqual(request.full_url, server + "/api/v1/jobs/job%2Fone")
        self.assertEqual(request.get_header("Authorization"), "Bearer temporary-admin-token")
        self.assertIn("--config=" + str(profile), poll)
        self.assertNotIn("--request-id", poll)

        catalog = {"default_model": "org/tiny:tag", "models": [
            {"name": "other", "available": True}, {"name": "org/tiny:tag", "available": False}]}
        download = suggestion(["models", "list"], catalog, 200, "localrag models pull ")
        self.assertIn("--server=" + server, download)
        self.assertEqual(download[-2:], ["--key-file", "PATH_TO_ADMIN_KEY"])
        self.assertNotIn(admin.as_posix(), " ".join(download))
        stale = dict(INDEX, status="changes_detected")
        rebuild = suggestion(["index", "status"], stale, 200, "localrag index rebuild")
        self.assertIn("--server=" + server, rebuild)
        self.assertEqual(rebuild[-2:], ["--key-file", "PATH_TO_ADMIN_KEY"])
        failed = dict(JOB, status="failed", started_at=JOB["created_at"], finished_at=JOB["created_at"],
                      error={"code": "operation_failed", "retryable": False,
                             "message": "failed", "request_id": JOB["request_id"]})
        check = suggestion(["jobs", "get", JOB["job_id"]], failed, 200, "localrag index status")
        self.assertIn("--server=" + server, check)
        self.assertIn("--key-file=" + admin.as_posix(), check)
        question = suggestion(["models", "list"], catalog, 200, "localrag ask --model ")
        self.assertEqual(question, suggestion(["models", "list"], dict(catalog, model_changes_enabled=False),
                                              200, "localrag ask --model "))
        read = Transport({"answer": "Friday", "sources": []})
        self.assertEqual(self.run_cli(question, read)[0], 0)
        (request, _), = read.calls
        self.assertEqual(request.full_url, server + "/api/v1/query")
        self.assertEqual(request.get_header("Authorization"), "Bearer temporary-admin-token")

    def test_terminal_diagnostics_target_the_same_server_without_replaying_the_question(self):
        import shlex

        os.environ["LOCALRAG_SERVER"] = "https://previous.example.invalid"
        server = "http://127.0.0.1:7861"
        key_file = self.config.parent / "query key"
        key_file.write_text("test-query-token", encoding="utf-8")
        key_file.chmod(0o600)
        flags = ["--server", server, "--config", str(self.config), "--key-file", str(key_file)]
        for command, code, checks in [
            (["ask", "private-question"], "model_unavailable", ["models list"]),
            (["ask", "private-question"], "index_not_ready", ["index status"]),
            (["status"], "not_ready", ["index status", "models list"]),
        ]:
            with self.subTest(code=code):
                out, err = io.StringIO(), io.StringIO()
                out.isatty = err.isatty = lambda: True
                body = io.BytesIO(json.dumps({"error": {"code": code, "message": "private-response"}}).encode())
                failure = Transport(failure=HTTPError(server, 503, "", {}, body))
                with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                    result = cli.main(command + flags + ["--request-id", "original"], opener=failure)
                self.assertEqual((result, out.getvalue(), len(failure.calls)), (5, "", 1))
                text = err.getvalue()
                self.assertIn("[request_id=original]", text)
                for secret in ("test-query-token", "private-question", "private-response", "previous.example"):
                    self.assertNotIn(secret, text)
                for check in checks:
                    line = next((line for line in text.splitlines() if line.startswith("localrag " + check)), "")
                    self.assertTrue(line, text)
                    copied = shlex.split(line)[1:]
                    transport = Transport(MODELS if check == "models list" else INDEX)
                    self.assertEqual(self.run_cli(copied, transport)[0], 0)
                    (req, _), = transport.calls
                    self.assertEqual(req.full_url, server + "/api/v1/" + check.split()[0])
                    self.assertEqual(req.get_header("Authorization"), "Bearer test-query-token")
                    self.assertNotEqual(req.get_header("X-request-id"), "original")
                    self.assertIn("--config=" + str(self.config), copied)

    def test_diagnostics_keep_connection_options_out_of_json_and_redirected_output(self):
        address = "https://example.invalid/explicit-path"
        argv = ["ask", "private-question", "--server", address, "--config", str(self.config)]
        for options, interactive in [(["--json"], True), ([], False)]:
            with self.subTest(options=options):
                out, err = io.StringIO(), io.StringIO()
                out.isatty = err.isatty = lambda: interactive
                body = io.BytesIO(b'{"error":{"code":"model_forbidden","message":"private-response"}}')
                failure = Transport(failure=HTTPError(address, 403, "", {}, body))
                with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                    result = cli.main(argv + options, opener=failure)
                self.assertEqual((result, len(failure.calls)), (3, 1))
                if options:
                    self.assertEqual(err.getvalue(), "")
                    self.assertEqual(json.loads(out.getvalue())["error"]["code"], "model_forbidden")
                else:
                    self.assertEqual(out.getvalue(), "")
                text = out.getvalue() + err.getvalue()
                self.assertIn("localrag models list", text)
                for secret in ("explicit-path", "client.json", "private-question", "private-response",
                               "private-test-token", "--server", "--config"):
                    self.assertNotIn(secret, text)

    def test_terminal_omits_a_follow_up_if_the_destination_would_expose_the_key(self):
        for suffix in ("private-test-token", hashlib.sha256(b"private-test-token").hexdigest()):
            output = io.StringIO()
            output.isatty = lambda: True
            with contextlib.redirect_stdout(output):
                code = cli.main(["index", "rebuild", "--server", "https://example.invalid/" + suffix],
                                opener=Transport(JOB, status=202))
            self.assertEqual(code, 0)
            self.assertIn("job/one", output.getvalue())
            self.assertNotIn(suffix, output.getvalue())
            self.assertNotIn("localrag jobs get", output.getvalue())

    def test_ask_validation_keeps_the_question_private(self):
        for question in ("   ", "x" * 8001):
            body = io.BytesIO(b'{"error":{"code":"validation_error","message":"untrusted"}}')
            transport = Transport(failure=HTTPError("http://test", 422, "", {}, body))
            code, out, err = self.run_cli(["ask", question], transport)
            self.assertEqual((code, out, len(transport.calls)), (4, "", 1))
            self.assertIn("non-empty question", err)
            self.assertIn("8000", err)
            self.assertNotIn("untrusted", err)
            self.assertNotIn(question, err)

    def test_invalid_operation_receipt_is_not_retried(self):
        for cmd in (["index", "rebuild"], ["models", "pull", "org/name"], ["models", "delete", "org/name"]):
            self.assert_rejected_response(cmd, {"ok": True}, 202)
        for data in (dict(JOB, kind="model_delete"), dict(JOB, job_id=" "), dict(JOB, result=INDEX),
                     dict(JOB, status="running", started_at=JOB["created_at"])):
            self.assert_rejected_response(["index", "rebuild"], data, 202)
        self.assert_rejected_response(["index", "rebuild"], JOB, 200)
        self.assert_rejected_response(["status"], {"status": "ready"}, 202)

    def test_receipt_must_match_http_request_before_returning_a_job(self):
        for command, kind in [(["index", "rebuild"], "index_rebuild"),
                              (["models", "pull", "org/name"], "model_pull"),
                              (["models", "delete", "org/name"], "model_delete")]:
            with self.subTest(kind=kind):
                body = io.BytesIO(json.dumps(dict(JOB, kind=kind)).encode())
                body.status = 202
                body.headers = {"X-Request-ID": "req-1"}
                transport = Mock()
                transport.open.return_value = body
                code, out, err = self.run_cli(command + ["--json", "--request-id", "req-2"], transport)
                self.assertEqual((code, err), (4, ""))
                self.assertTrue(body.closed)
                transport.open.assert_called_once()
                detail = json.loads(out)["error"]
                self.assertEqual((detail["code"], detail["request_id"]), ("invalid_response", "req-2"))
                self.assertIn("check server state", detail["message"])
                self.assertNotIn(JOB["job_id"], out)

    def test_incomplete_receipt_advises_check_before_retry(self):
        body = io.BytesIO(b'{"job_id":"untrusted')
        body.status = 202
        transport = Mock()
        transport.open.return_value = body
        code, out, err = self.run_cli(["index", "rebuild", "--request-id", "probe", "--json"], transport)
        transport.open.assert_called_once()
        self.assertTrue(body.closed)
        self.assertEqual((code, err), (4, ""))
        detail = json.loads(out)["error"]
        self.assertIn("check server state", detail["message"])
        self.assertEqual((detail["code"], detail["request_id"], detail["retryable"]), ("invalid_response", "probe", False))
        self.assertNotIn("untrusted", out)

    def test_jobs_get_checks_identity_and_consistent_outcomes(self):
        args = ["jobs", "get", JOB["job_id"]]
        running = dict(JOB, status="running", started_at=JOB["created_at"])
        success = dict(running, status="succeeded", finished_at=JOB["created_at"], result=INDEX)
        error = {"code": "operation_failed", "message": "Rebuild failed.", "retryable": True, "request_id": "req-1"}
        failure = dict(success, status="failed", result=None, error=error)
        for data in (JOB, running, success, failure, dict(success, kind="model_pull", result={"model": "org/name"})):
            code, out, err = self.run_cli(args + ["--json"], Transport(data))
            self.assertEqual((code, err), (0, ""))
            self.assertEqual(json.loads(out), data)
        for data in ([], dict(JOB, status=[]), dict(JOB, kind="untrusted"), dict(JOB, job_id="untrusted"),
                     dict(running, finished_at=JOB["created_at"]), dict(success, finished_at=None),
                     dict(success, result={}), dict(success, error=error), dict(success, kind="model_pull"),
                     dict(failure, error=None), dict(failure, error=dict(error, request_id="other")),
                     dict(failure, error=dict(error, retryable=1))):
            self.assert_rejected_response(args, data)

    def test_job_poll_does_not_expose_sensitive_submission_ids(self):
        key = os.environ["LOCALRAG_API_KEY"]
        digest = hashlib.sha256(key.encode()).hexdigest()
        for value in (key, f"submit-{key}", digest, f"submit-{digest.upper()}"):
            with self.subTest(length=len(value)):
                self.assert_rejected_response(["jobs", "get", JOB["job_id"]], dict(JOB, request_id=value))

    def test_key_digest_in_request_id_is_rejected_before_transport(self):
        transport = Transport()
        digest = hashlib.sha256(os.environ["LOCALRAG_API_KEY"].encode()).hexdigest()
        for args in (["status"], ["ask", "Where?"], ["index", "rebuild"]):
            with self.subTest(args=args):
                code, out, err = self.run_cli(args + ["--json", "--request-id", f"trace-{digest.upper()}"], transport)
                self.assertEqual(transport.calls, [])
                self.assertEqual((code, err), (2, ""))
                self.assertEqual(json.loads(out)["error"]["code"], "invalid_request_id")
                self.assertNotIn(digest, out.lower())

    def test_error_metadata_does_not_echo_key_digest(self):
        digest = hashlib.sha256(os.environ["LOCALRAG_API_KEY"].encode()).hexdigest()
        body = io.BytesIO(json.dumps({"error": {"code": digest, "request_id": "job-" + digest}}).encode())
        failure = HTTPError("http://fixture", 401, "", {"X-Request-ID": digest.upper()}, body)
        code, out, err = self.run_cli(["ask", "Where?", "--json", "--request-id", "probe"], Transport(failure=failure))
        self.assertEqual((code, err), (3, ""))
        detail = json.loads(out)["error"]
        self.assertEqual((detail["code"], detail["request_id"]), ("unauthorized", "probe"))
        self.assertNotIn(digest, out.lower())

    def test_readiness_has_no_authorization(self):
        transport = Transport({"status": "ready"})
        self.assertEqual(self.run_cli(["status", "--json"], transport)[0], 0)
        self.assertIsNone(transport.calls[0][0].get_header("Authorization"))

    def test_readiness_after_init_does_not_open_key_file(self):
        del os.environ["LOCALRAG_API_KEY"]
        path = self.config.parent / "fresh/client.json"
        os.environ["LOCALRAG_CLIENT_CONFIG"] = str(path)
        self.assertEqual(self.run_cli(["init", "--server", "https://example.test/api", "--timeout", "8"])[0], 0)
        for override in ({}, {"LOCALRAG_API_KEY_FILE": "missing-secret"}):
            with self.subTest(override=override), patch.dict(os.environ, override):
                transport = Transport({"status": "ready"})
                with patch.object(cli, "protected_read", wraps=cli.protected_read) as read:
                    code, out, err = self.run_cli(["status", "--json", "--request-id", "probe"], transport)
                self.assertEqual((code, err), (0, ""))
                self.assertEqual(json.loads(out), {"status": "ready"})
                read.assert_called_once_with(path)
                [(req, timeout)] = transport.calls
                self.assertEqual((req.method, req.full_url, timeout), ("GET", "https://example.test/api/health/ready", 8))
                self.assertIsNone(req.get_header("Authorization"))
                self.assertEqual(req.get_header("X-request-id"), "probe")
                for args in (["config", "validate"], ["index", "status"], ["ask", "question"]):
                    code, out, err = self.run_cli(args + ["--json"], transport)
                    self.assertEqual((code, err), (2, ""))
                    self.assertEqual(json.loads(out)["error"]["code"], "invalid_config")
                    self.assertNotIn("missing-secret", out)
                self.assertEqual(len(transport.calls), 1)

    def test_readiness_distinguishes_unavailable_and_wrong_endpoint(self):
        failed = HTTPError("http://fixture", 503, "", {}, io.BytesIO(b'{"status":"not_ready"}'))
        code, out, err = self.run_cli(["status", "--json"], Transport(failure=failed))
        self.assertEqual((code, err), (5, ""))
        self.assertEqual(json.loads(out)["error"]["code"], "not_ready")
        for data in ({"ok": True}, {"status": "live"}, {"status": "not_ready"}, ["ready"]):
            with self.subTest(data=data):
                code, out, err = self.run_cli(["status", "--json"], Transport(data))
                self.assertEqual((code, err), (4, ""))
                self.assertEqual(json.loads(out)["error"]["code"], "invalid_response")

    def test_missing_key_fails_before_transport(self):
        del os.environ["LOCALRAG_API_KEY"]
        transport = Transport()
        code, out, err = self.run_cli(["ask", "secret-question", "--json"], transport)
        self.assertEqual((code, err), (3, ""))
        self.assertEqual(json.loads(out)["error"]["code"], "missing_api_key")
        self.assertEqual(transport.calls, [])
        self.assertNotIn("secret-question", out)

    def test_secret_file_relative_to_config_and_precedence(self):
        del os.environ["LOCALRAG_API_KEY"]
        secret = self.config.parent / "key"
        secret.write_text("file-token\n", encoding="utf-8")
        secret.chmod(0o600)
        self.config.write_text(json.dumps({"server": "http://config.test", "timeout": 7, "api_key_file": "key"}))
        transport = Transport(ROLES)
        self.assertEqual(self.run_cli(["roles", "list"], transport)[0], 0)
        self.assertEqual(transport.calls[0][0].get_header("Authorization"), "Bearer file-token")
        self.assertEqual(transport.calls[0][1], 7)
        os.environ["LOCALRAG_API_KEY"] = "env-token"
        os.environ["LOCALRAG_SERVER"] = "https://env.test"
        transport = Transport(ROLES)
        self.assertEqual(self.run_cli(["roles", "list", "--server", "https://flag.test"], transport)[0], 0)
        self.assertEqual(transport.calls[0][0].full_url, "https://flag.test/api/v1/roles")
        self.assertEqual(transport.calls[0][0].get_header("Authorization"), "Bearer env-token")

    @unittest.skipIf(os.name == "nt", "POSIX mode check; Windows relies on operator ACLs")
    def test_unsafe_secret_file_rejected(self):
        self.config.chmod(0o644)
        self.assertEqual(json.loads(self.run_cli(["status", "--json"])[1])["error"]["code"], "unsafe_permissions")

    def test_http_failures_are_machine_readable_and_redacted(self):
        for status, expected in [(401, 3), (403, 3), (409, 4), (422, 4), (429, 5), (503, 5), (504, 5)]:
            with self.subTest(status=status):
                body = io.BytesIO(json.dumps({"error": {"code": "stable_error", "message": "private-test-token secret-question /private/path"}}).encode())
                transport = Transport(failure=HTTPError("http://secret-url", status, "secret-message", {}, body))
                code, out, err = self.run_cli(["ask", "secret-question", "--json"], transport)
                self.assertEqual((code, err), (expected, ""))
                self.assertEqual(json.loads(out)["error"]["code"], "stable_error")
                for secret in ["private-test-token", "secret-question", "/private/path", "secret-url"]:
                    self.assertNotIn(secret, out)

    def test_disabled_model_changes_explain_policy_without_replaying(self):
        for action in ("pull", "delete"):
            body = io.BytesIO(b'{"error":{"code":"model_changes_disabled","message":"private-test-token"}}')
            transport = Transport(failure=HTTPError("http://test", 403, "Forbidden", {}, body))
            code, out, err = self.run_cli(["models", action, "test-model", "--json"], transport)
            self.assertEqual((code, err, len(transport.calls)), (3, "", 1))
            detail = json.loads(out)["error"]
            self.assertEqual(detail["code"], "model_changes_disabled")
            self.assertFalse(detail["retryable"])
            self.assertIn("localrag models list", detail["message"])
            self.assertNotIn("private-test-token", out)

    def test_timeout_and_connection_error(self):
        for failure, expected in [(socket.timeout(), "timeout"), (URLError("secret-url"), "connection_error")]:
            code, out, err = self.run_cli(["ask", "question", "--json"], Transport(failure=failure))
            self.assertEqual((code, err), (5, ""))
            self.assertEqual(json.loads(out)["error"]["code"], expected)

    def test_interrupted_ask_warns_about_processing_without_job_instructions(self):
        for failure, expected in [(socket.timeout(), "timeout"), (IncompleteRead(b"private"), "connection_error")]:
            with self.subTest(error=expected):
                transport = Transport(failure=failure)
                code, out, err = self.run_cli(["ask", "private-question", "--request-id", "q1", "--json"], transport)
                self.assertEqual((code, err, len(transport.calls)), (5, "", 1))
                detail = json.loads(out)["error"]
                self.assertEqual((detail["code"], detail["request_id"]), (expected, "q1"))
                self.assertIn("still be processing", detail["message"])
                self.assertNotIn("job", detail["message"])
                self.assertNotIn("private", out)
                if expected == "timeout":
                    self.assertIn("--timeout", detail["message"])
                code, out, err = self.run_cli(["index", "rebuild"], Transport(failure=failure))
                self.assertEqual((code, out), (5, ""))
                self.assertIn("job status", err)

    def test_error_preserves_server_request_id(self):
        body = io.BytesIO(b'{"error":{"code":"validation_error","request_id":"server-req-123"}}')
        code, out, err = self.run_cli(["ask", "q", "--json"], Transport(failure=HTTPError("http://localhost", 422, "", {}, body)))
        self.assertEqual((code, err), (4, ""))
        self.assertEqual(json.loads(out)["error"]["request_id"], "server-req-123")

    def test_nonascii_or_control_keys_fail_cleanly(self):
        del os.environ["LOCALRAG_API_KEY"]
        for key in ["token\x00", "токен"]:
            self.config.write_text(json.dumps({"api_key": key}), encoding="utf-8")
            code, out, err = self.run_cli(["ask", "q", "--json"])
            self.assertEqual((code, err), (2, ""))
            self.assertEqual(json.loads(out)["error"]["code"], "invalid_config")

    def test_invalid_arguments_and_config_do_not_echo_secrets(self):
        cases = [["--api-key", "secret-token", "status", "--json"],
                 ["status", "--server", "https://user:secret-token@host", "--json"],
                 ["status", "--timeout", "nan", "--json"],
                 ["status", "--request-id", "bad\nsecret-token", "--json"]]
        for argv in cases:
            code, out, err = self.run_cli(argv)
            self.assertEqual((code, err), (2, ""))
            self.assertIn("error", json.loads(out))
            self.assertNotIn("secret-token", out)

    def test_invalid_json_response(self):
        class InvalidTransport:
            def open(self, req, timeout):
                return io.BytesIO(b"<html>private-test-token</html>")
        code, out, err = self.run_cli(["status", "--json"], InvalidTransport())
        self.assertEqual((code, err), (4, ""))
        self.assertEqual(json.loads(out)["error"]["code"], "invalid_response")
        self.assertNotIn("private-test-token", out)

    def test_validate_is_local_and_redacted(self):
        transport = Transport()
        code, out, err = self.run_cli(["config", "validate", "--json"], transport)
        self.assertEqual((code, err), (0, ""))
        self.assertTrue(json.loads(out)["valid"])
        self.assertEqual(transport.calls, [])
        self.assertNotIn("private-test-token", out)

    def test_duplicate_config_fields_are_rejected_before_overrides_and_transport(self):
        for content in [r'{"server":"http://first.test","s\u0065rver":"http://second.test"}',
                        '{"api_key":"first-private","api_key":"second-private"}',
                        '{"timeout":-1,"timeout":3}']:
            self.config.write_text(content, encoding="utf-8")
            for command in (["config", "validate"], ["status"], ["ask", "question"]):
                with self.subTest(field=content.split('"')[1], command=command[0]):
                    transport = Transport({"status": "ready"})
                    code, out, err = self.run_cli(command + ["--json", "--server", "http://override.test"], transport)
                    self.assertEqual(transport.calls, [])
                    self.assertEqual((code, err), (2, ""))
                    self.assertEqual(json.loads(out)["error"]["code"], "invalid_config")
                    self.assertNotIn("private", out)
                    self.assertNotIn(".test", out)

    def test_config_rejects_invalid_field_types_before_transport(self):
        cases = {
            "server": [1, 0, {"private-config-value": "secret"}, ["private-config-value"], True, False, None],
            "timeout": [{"private-config-value": "secret"}, ["private-config-value"], True, False, None],
            "api_key_file": [1, 0, {"private-config-value": "secret"}, ["private-config-value"], True, False, None],
            "api_key": [1, 0, {"private-config-value": "secret"}, ["private-config-value"], True, False, None],
        }
        for field, values in cases.items():
            for value in values:
                with self.subTest(field=field, value_type=type(value).__name__):
                    self.config.write_text(json.dumps({field: value}), encoding="utf-8")
                    transport = Transport()
                    code, out, err = self.run_cli(["config", "validate", "--json"], transport)
                    self.assertEqual((code, err), (2, ""))
                    self.assertEqual(json.loads(out)["error"]["code"], "invalid_config")
                    self.assertEqual(transport.calls, [])
                    self.assertNotIn("private-config-value", out)
                    self.assertNotIn("private-test-token", out)

    def test_deep_config_json_is_safe_before_transport(self):
        original_limit = sys.getrecursionlimit()
        for depth in (2048, 4096, 8192):
            raw = ('{"api_key":"synthetic-config-depth-canary","timeout":'
                   + '[' * depth + '0' + ']' * depth + '}')
            self.assertLess(len(raw.encode()), 64 * 1024)
            try:
                json.loads(raw)
            except RecursionError:
                break
        else:
            self.skipTest("No parser-limit edge among bounded config fixtures")
        self.config.write_text(raw, encoding="utf-8")
        for command in (["config", "validate"], ["status"]):
            for json_output in (False, True):
                with self.subTest(command=command, json_output=json_output):
                    transport = Transport()
                    args = command + (["--json"] if json_output else [])
                    code, out, err = self.run_cli(args, transport)
                    self.assertEqual(code, 2)
                    self.assertEqual(transport.calls, [])
                    if json_output:
                        self.assertEqual(err, "")
                        self.assertEqual(json.loads(out)["error"]["code"], "invalid_config")
                    else:
                        self.assertEqual(out, "")
                        self.assertIn("localrag:", err)
                    for private in (str(self.config), "synthetic-config-depth-canary", "private-test-token", "Traceback"):
                        self.assertNotIn(private, out + err)
        self.assertEqual(sys.getrecursionlimit(), original_limit)

    def test_config_timeout_validation_and_valid_numeric_forms(self):
        for timeout in ["private-config-value", "nan", "inf", 0, -1, float("nan"), float("inf"), 10**1000]:
            with self.subTest(timeout_type=type(timeout).__name__):
                self.config.write_text(json.dumps({"timeout": timeout}), encoding="utf-8")
                code, out, err = self.run_cli(["config", "validate", "--json"])
                self.assertEqual((code, err), (2, ""))
                self.assertEqual(json.loads(out)["error"]["code"], "invalid_config")
                self.assertNotIn("private-config-value", out)
        for timeout in [7, 7.5, "7.5"]:
            with self.subTest(timeout=timeout):
                self.config.write_text(json.dumps({"server": "https://config.test", "timeout": timeout,
                                                   "api_key_file": "relative-key", "api_key": "config-token"}), encoding="utf-8")
                code, out, err = self.run_cli(["config", "validate", "--json"])
                self.assertEqual((code, err), (0, ""))
                self.assertEqual(json.loads(out)["timeout"], float(timeout))
                self.assertEqual(json.loads(out)["server"], "https://config.test")

    def test_timeout_precedence_preserves_valid_overrides(self):
        self.config.write_text(json.dumps({"timeout": 7}), encoding="utf-8")
        os.environ["LOCALRAG_TIMEOUT"] = "9.5"
        self.assertEqual(json.loads(self.run_cli(["config", "validate", "--json"])[1])["timeout"], 9.5)
        self.assertEqual(json.loads(self.run_cli(["config", "validate", "--timeout", "11", "--json"])[1])["timeout"], 11)

    def test_default_timeout_exceeds_server_deadline_without_waiting(self):
        transport = Transport({"answer": "test answer", "sources": []})
        code, out, err = self.run_cli(["ask", "question", "--json"], transport)
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(transport.calls[0][1], 360)
        self.assertGreater(transport.calls[0][1], 300)

    def test_init_does_not_copy_key_or_overwrite(self):
        target = self.config.parent / "new/client.json"
        code, out, err = self.run_cli(["init", "--output", str(target), "--json"])
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(json.loads(target.read_text())["api_key_file"], "api-key")
        self.assertNotIn("private-test-token", target.read_text())
        self.assertEqual(self.run_cli(["init", "--output", str(target), "--json"])[0], 2)
        if os.name != "nt":
            self.assertEqual(target.stat().st_mode & 0o777, 0o600)

    def test_init_links_query_key_from_working_directory(self):
        del os.environ["LOCALRAG_API_KEY"]
        profile = self.config.parent / "profiles/client.json"
        key = self.config.parent / "secrets/query.key"
        select = ["--config", str(profile)]
        with patch("os.getcwd", return_value=str(self.config.parent)):
            code, out, err = self.run_cli(["init", *select, "--key-file", "secrets/query.key", "--json"])
        self.assertEqual((code, err), (0, ""))
        self.assertNotIn("query.key", out)
        self.assertEqual(Path(json.loads(profile.read_bytes())["api_key_file"]), key)
        self.assertFalse(key.exists())

        key.parent.mkdir()
        key.write_text("query-token\n", encoding="utf-8")
        key.chmod(0o600)
        transport = Transport({"answer": "Да", "sources": []})
        self.assertEqual(self.run_cli(["ask", "Вопрос", *select], transport)[0], 0)
        self.assertEqual(transport.calls[0][0].get_header("Authorization"), "Bearer query-token")

    def test_init_uses_selected_config_for_creation_and_status(self):
        del os.environ["LOCALRAG_API_KEY"]
        original = self.config.read_bytes()
        for before in (True, False):
            with self.subTest(before=before):
                path = self.config.parent / str(before) / "client.json"
                select = ["--config", str(path)]
                server = "https://example.test/team"
                args = select + ["init"] if before else ["init"] + select
                transport = Transport({"status": "ready"})
                code, out, err = self.run_cli(args + ["--server", server, "--timeout", "8", "--json"], transport)
                self.assertEqual((code, err), (0, ""))
                self.assertEqual(Path(json.loads(out)["created"]), path)
                self.assertEqual(json.loads(path.read_bytes()),
                                 {"server": server, "timeout": 8, "api_key_file": "api-key"})
                self.assertEqual(self.config.read_bytes(), original)
                self.assertEqual(transport.calls, [])
                self.assertEqual(self.run_cli(["status", *select], transport)[0], 0)
                [(req, timeout)] = transport.calls
                self.assertEqual((req.full_url, timeout), (server + "/health/ready", 8))
                self.assertIsNone(req.get_header("Authorization"))

    def test_init_existing_selected_config_never_creates_default(self):
        self.config.unlink()
        path = self.config.parent / "other.json"
        original = b'{"server":"https://example.test"}'
        path.write_bytes(original)
        path.chmod(0o600)
        code, out, err = self.run_cli(["init", "--config", str(path), "--json"])
        self.assertEqual((code, err), (2, ""))
        self.assertEqual(json.loads(out)["error"]["code"], "config_exists")
        self.assertFalse(self.config.exists())
        self.assertEqual(path.read_bytes(), original)

    def test_init_and_repeat_do_not_read_missing_key(self):
        self.config.unlink()
        del os.environ["LOCALRAG_API_KEY"]
        os.environ["LOCALRAG_API_KEY_FILE"] = "missing-secret"
        transport = Transport()
        with patch.object(cli, "protected_read", wraps=cli.protected_read) as read:
            self.assertEqual(self.run_cli(["init"], transport)[0], 0)
            original = self.config.read_bytes()
            code, out, err = self.run_cli(["init", "--json"], transport)
            self.assertEqual((code, err), (2, ""))
            self.assertEqual(json.loads(out)["error"]["code"], "config_exists")
            self.assertEqual(self.config.read_bytes(), original)
            self.assertNotIn("missing-secret", out)
            self.assertTrue(all(call.args[0] == self.config for call in read.call_args_list))
        for args in (["config", "validate"], ["ask", "question"]):
            code, out, err = self.run_cli(args + ["--json"], transport)
            self.assertEqual((code, err), (2, ""))
            self.assertEqual(json.loads(out)["error"]["code"], "invalid_config")
        self.assertEqual(transport.calls, [])

    def test_init_output_copies_only_server_and_timeout_from_config(self):
        del os.environ["LOCALRAG_API_KEY"]
        original = b'{"server":"https://first.test/prefix","timeout":7,"api_key_file":"missing-secret"}'
        self.config.write_bytes(original)
        for explicit in (True, False):
            with self.subTest(explicit=explicit):
                target = self.config.parent / str(explicit) / "client.json"
                select = ["--config", str(self.config)] if explicit else []
                with patch.object(cli, "protected_read", wraps=cli.protected_read) as read:
                    code, out, err = self.run_cli([*select, "init", "--output", str(target), "--json"])
                    read.assert_called_once_with(self.config)
                self.assertEqual((code, err), (0, ""))
                self.assertEqual(Path(json.loads(out)["created"]), target)
                self.assertEqual(json.loads(target.read_bytes()),
                                 {"server": "https://first.test/prefix", "timeout": 7, "api_key_file": "api-key"})
                self.assertEqual(self.config.read_bytes(), original)

    def test_missing_explicit_input_is_not_treated_as_an_empty_profile(self):
        self.config.unlink()
        target = self.config.parent / "other.json"
        transport = Transport()
        for missing in (self.config.parent / "missing.json", self.config):
            for args in (["init", "--output", str(target)], ["status"], ["ask", "question"]):
                with self.subTest(args=args, matches_default=missing == self.config):
                    code, out, err = self.run_cli([*args, "--config", str(missing), "--json"], transport)
                    self.assertEqual((code, err), (2, ""))
                    self.assertEqual(json.loads(out)["error"]["code"], "invalid_config")
                    self.assertFalse(missing.exists() or target.exists())
                    self.assertEqual(transport.calls, [])

    def test_init_output_without_profile_still_accepts_defaults(self):
        self.config.unlink()
        target = self.config.parent / "other.json"
        code, out, err = self.run_cli(["init", "--output", str(target), "--json"])
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(Path(json.loads(out)["created"]), target)
        self.assertEqual(json.loads(target.read_bytes()), {
            "server": "http://127.0.0.1:7860", "timeout": 360, "api_key_file": "api-key"})
        self.assertFalse(self.config.exists())

    def test_text_answer_has_sources(self):
        code, out, err = self.run_cli(["ask", "question"], Transport({"answer": "Answer", "sources": [{"file": "doc.pdf", "page": 2, "excerpt": "Evidence"}]}))
        self.assertEqual((code, err), (0, ""))
        self.assertIn("[doc.pdf: page 2]", out)
        self.assertIn("Evidence", out)

    def test_client_import_does_not_load_server_or_ml(self):
        result = subprocess.run([sys.executable, "-B", "-c", "import localrag.cli, sys; assert not ({'torch', 'gradio', 'sentence_transformers', 'uvicorn', 'app.app', 'main'} & set(sys.modules))"], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_launch_uses_one_worker_and_mode_without_importing_main(self):
        with patch.object(cli.importlib.util, "find_spec", return_value=object()), patch.object(cli.Path, "is_file", return_value=True), patch.object(cli.sys, "platform", "linux"), patch.object(cli.os, "execvpe") as call:
            self.assertEqual(self.run_cli(["serve", "--mode", "api-only", "--port", "17860"])[0], 0)
            argv = call.call_args.args[1]
            self.assertEqual(call.call_args.args[0], sys.executable)
            self.assertEqual(argv[-2:], ["--workers", "1"])
            self.assertEqual(call.call_args.args[2]["LOCALRAG_MODE"], "api-only")
            self.assertIn("17860", argv)

    def test_windows_launch_runs_uvicorn_in_the_launcher_process(self):
        run = Mock()
        with patch.object(cli.importlib.util, "find_spec", return_value=object()), patch.object(cli.Path, "is_file", return_value=True), patch.object(cli.sys, "platform", "win32"), patch.dict(sys.modules, {"uvicorn": SimpleNamespace(run=run)}), patch.object(cli.os, "execvpe") as execute:
            self.assertEqual(self.run_cli(["serve", "--mode", "api-only", "--port", "17860"])[0], 0)
            run.assert_called_once_with("main:app", host="127.0.0.1", port=17860, workers=1, app_dir=str(Path.cwd()))
            self.assertEqual(os.environ["LOCALRAG_MODE"], "api-only")
            execute.assert_not_called()

    def test_exec_failure_does_not_echo_exception_or_environment(self):
        with patch.object(cli.importlib.util, "find_spec", return_value=object()), patch.object(cli.Path, "is_file", return_value=True), patch.object(cli.sys, "platform", "linux"), patch.object(cli.os, "execvpe", side_effect=OSError("private-test-token")):
            code, out, err = self.run_cli(["serve"])
            self.assertEqual(code, 2)
            self.assertNotIn("private-test-token", out + err)

    def test_server_keys_match_contract_without_outputting_raw_secrets(self):
        directory = self.config.parent / "server-secrets"
        code, out, err = self.run_cli(["server", "init", "--directory", str(directory), "--json"])
        self.assertEqual((code, err), (0, ""))
        records = json.loads((directory / "localrag-api-keys.json").read_text())["keys"]
        for record in records:
            key = (directory / (record["role"] + ".key")).read_text().strip()
            self.assertGreaterEqual(len(key), 43)
            self.assertEqual(record["sha256"], cli.hashlib.sha256(key.encode()).hexdigest())
            self.assertNotIn(key, out)
            self.assertNotIn(key, (directory / "localrag-api-keys.json").read_text())
            if os.name != "nt":
                self.assertEqual((directory / (record["role"] + ".key")).stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.run_cli(["server", "init", "--directory", str(directory), "--json"])[0], 2)

    def test_pc_init_checks_inputs_before_creating_keys(self):
        project = self.config.parent
        self.addCleanup(os.chdir, Path.cwd())
        os.chdir(project)
        for name in ("docker-compose.server.yml", "docker-compose.server.pc.yml"):
            Path(name).touch()
        Path("docs").mkdir()
        args = ["server", "init", "--pc", "docs", "--model", "phi3:mini", "--json"]
        self.assertEqual(self.run_cli(["server", "init", "--port", "7861", "--json"])[0], 2)
        for extra in (["--directory", "docs/secrets"], ["--model", ""], ["--pc", "absent"],
                      ["--port", "0"], ["--port", "65536"],
                      ["--subnet", "not-a-network"], ["--ollama-models", "."], ["--e5-cache", "absent"]):
            with self.subTest(extra=extra):
                code, out, err = self.run_cli(args + extra)
                self.assertEqual((code, err), (2, ""))
                self.assertIn(json.loads(out)["error"]["code"], ("invalid_config", "usage_error"))
                self.assertFalse(any(Path(p).exists() for p in (".env.server", "secrets", "docs/secrets")))
        Path(".env.server").write_text("existing", encoding="utf-8")
        code, out, err = self.run_cli(args)
        self.assertEqual((code, err), (2, ""))
        self.assertEqual(json.loads(out)["error"]["code"], "config_exists")
        self.assertEqual(Path(".env.server").read_text(encoding="utf-8"), "existing")
        self.assertFalse(Path("secrets").exists())
        Path(".env.server").unlink()
        Path("secrets").mkdir()
        Path("secrets/query.key").write_text("already-in-use", encoding="utf-8")
        self.assertEqual(self.run_cli(args)[0], 2)
        self.assertFalse(Path(".env.server").exists())
        self.assertEqual(Path("secrets/query.key").read_text(encoding="utf-8"), "already-in-use")

    def test_read_only_model_selection_requires_a_matching_tag_before_writing(self):
        self.addCleanup(os.chdir, Path.cwd())
        os.chdir(self.config.parent)
        for name in ("server", "server.pc", "server.ollama-models"):
            Path(f"docker-compose.{name}.yml").touch()
        Path("docs").mkdir()
        Path("models/blobs").mkdir(parents=True)
        tags = Path("models/manifests/registry.ollama.ai/library/phi3")
        tags.mkdir(parents=True)
        (tags / "mini").touch()
        (tags / "private notes").touch()
        args = ["server", "init", "--pc", "docs", "--ollama-models", "models", "--json", "--model"]
        for name in ("phi3", "phi3:latest", "phi3:wrong", "team/phi3:mini"):
            with self.subTest(name=name):
                code, out, err = self.run_cli([*args, name])
                self.assertEqual((code, err), (2, ""))
                error = json.loads(out)["error"]
                self.assertEqual(error["code"], "invalid_config")
                self.assertEqual("--model phi3:mini" in error["message"], not name.startswith("team/"))
                self.assertNotIn("private notes", out)
                self.assertFalse(Path("secrets").exists())
                self.assertFalse(Path(".env.server").exists())
        # A tagless name is valid if the matching default tag exists.
        (tags / "latest").touch()
        code, out, err = self.run_cli([*args, "library/Phi3"])
        self.assertEqual((code, err), (0, ""))
        self.assertIn("LLM_MODEL=library/Phi3", Path(".env.server").read_text(encoding="utf-8").splitlines())

    def test_pc_init_rejects_an_incomplete_offline_e5_cache(self):
        self.addCleanup(os.chdir, Path.cwd())
        os.chdir(self.config.parent)
        for name in ("server", "server.pc", "server.e5"):
            Path(f"docker-compose.{name}.yml").touch()
        Path("docs").mkdir()
        repo = Path("hub/models--intfloat--multilingual-e5-large")
        (repo / "refs").mkdir(parents=True)
        revision = "b" * 40
        snapshot = repo / "snapshots" / revision
        snapshot.mkdir(parents=True)
        (snapshot / "config.json").write_text("{}", encoding="ascii")
        (snapshot / "sentencepiece.bpe.model").write_bytes(b"tokenizer")
        (snapshot / "pytorch_model.bin").touch()
        args = ["server", "init", "--pc", "docs", "--model", "phi3:mini", "--json", "--e5-cache"]
        for ref in (None, "c" * 40, revision):
            with self.subTest(ref=ref):
                if ref:
                    (repo / "refs/main").write_text(ref, encoding="ascii")
                code, out, err = self.run_cli([*args, str(repo)])
                self.assertEqual((code, err), (2, ""))
                error = json.loads(out)["error"]
                self.assertEqual(error["code"], "invalid_config")
                self.assertIn("omit --e5-cache", error["message"])
                self.assertFalse(Path("secrets").exists())
                self.assertFalse(Path(".env.server").exists())
        (snapshot / "pytorch_model.bin").write_bytes(b"weights")
        self.assertEqual(cli._e5_repository(repo.parent), repo.resolve())
        self.assertEqual(self.run_cli([*args, str(repo)])[0], 0)

    def test_pc_init_first_question_uses_its_own_server_and_query_key(self):
        import shlex

        self.addCleanup(os.chdir, Path.cwd())
        os.chdir(self.config.parent)
        for name in ("server", "server.pc", "server.ollama-models"):
            Path(f"docker-compose.{name}.yml").touch()
        Path("docs").mkdir()
        Path("models/blobs").mkdir(parents=True)
        manifest = Path("models/manifests/registry.ollama.ai/library/phi3/mini")
        manifest.parent.mkdir(parents=True)
        manifest.touch()
        original = b'{"server":"https://previous.example.invalid"}'
        self.config.write_bytes(original)
        os.environ["LOCALRAG_SERVER"] = "http://127.0.0.1:7860"
        transport = Transport({"answer": "Friday", "sources": []})
        output = io.StringIO()
        output.isatty = lambda: True
        args = ["server", "init", "--pc", "docs", "--model", "phi3:mini", "--port", "7861",
                "--ollama-models", "models", "--directory", "my keys"]
        with contextlib.redirect_stdout(output):
            self.assertEqual(cli.main(args, opener=transport), 0)
        self.assertEqual(transport.calls, [])
        text = output.getvalue()
        self.assertIn("docker compose --env-file .env.server up --build --wait", text)
        self.assertNotIn("localrag models list", text)
        self.assertNotIn(Path("my keys/admin.key").read_text().strip(), text)
        key = Path("my keys/query.key").read_text().strip()
        self.assertNotIn(key, text)
        commands = [line.strip() for line in text.splitlines() if line.strip().startswith("localrag ask ")]
        self.assertEqual(len(commands), 1)
        command = shlex.split(commands[0])
        self.assertEqual(self.run_cli(command[1:], transport), (0, "Friday\n", ""))
        (request, _), = transport.calls
        self.assertEqual(request.full_url, "http://127.0.0.1:7861/api/v1/query")
        self.assertTrue(request.get_header("Authorization") == "Bearer " + key)
        self.assertEqual(self.config.read_bytes(), original)

    def test_pc_init_without_cached_models_points_to_the_local_catalog(self):
        import shlex

        self.addCleanup(os.chdir, Path.cwd())
        os.chdir(self.config.parent)
        for name in ("server", "server.pc"):
            Path(f"docker-compose.{name}.yml").touch()
        Path("docs").mkdir()
        output = io.StringIO()
        output.isatty = lambda: True
        transport = Transport(MODELS)
        with contextlib.redirect_stdout(output):
            self.assertEqual(cli.main(["server", "init", "--pc", "docs", "--model", "phi3:mini"],
                                      opener=transport), 0)
        self.assertEqual(transport.calls, [])
        text = output.getvalue()
        self.assertIn("docker compose --env-file .env.server up -d --build", text)
        commands = [shlex.split(line) for line in text.splitlines() if line.startswith("localrag ")]
        self.assertEqual([cmd[1] for cmd in commands], ["models", "ask"])
        self.assertEqual(commands[0][2], "list")
        for cmd in commands:
            self.assertEqual(cmd[-3:], ["--server", "http://127.0.0.1:7860", "--key-file=secrets/query.key"])

    def test_pc_init_rejects_bad_api_options_before_creating_keys(self):
        self.addCleanup(os.chdir, Path.cwd())
        os.chdir(self.config.parent)
        Path("docs").mkdir()
        for name in ("server", "server.pc"):
            Path(f"docker-compose.{name}.yml").touch()
        args = ["server", "init", "--pc", "docs", "--model", "team/answer", "--json"]
        api = "https://service.invalid/v1"
        for extra in (["--answer-api", ""], ["--answer-api", "https://user:PRIVATE@service.invalid"],
                      ["--answer-api", api + "?token=PRIVATE"], ["--answer-api", api, "--ollama-models", "."],
                      ["--embedding-api", api], ["--embedding-model", "team/search"],
                      ["--embedding-api", api, "--embedding-model", "in valid"],
                      ["--embedding-api", api, "--embedding-model", "team/search", "--e5-cache", "."],
                      ["--answer-api-key", "PRIVATE"]):
            with self.subTest(extra=extra):
                code, out, err = self.run_cli(args + extra)
                self.assertEqual((code, err), (2, ""))
                self.assertEqual(json.loads(out)["error"]["code"], "usage_error")
                self.assertNotIn("PRIVATE", out)
                self.assertFalse(Path("secrets").exists() or Path(".env.server").exists())
        self.assertEqual(self.run_cli(["server", "init", "--answer-api", api])[0], 2)
        self.assertFalse(Path("secrets").exists())

    def test_pc_init_api_only_for_search_keeps_local_ollama(self):
        self.addCleanup(os.chdir, Path.cwd())
        os.chdir(self.config.parent)
        Path("docs").mkdir()
        for name in ("server", "server.pc"):
            Path(f"docker-compose.{name}.yml").touch()
        transport = Transport()
        output = io.StringIO()
        output.isatty = lambda: True
        with contextlib.redirect_stdout(output):
            self.assertEqual(cli.main(["server", "init", "--pc", "docs", "--model", "phi3:mini",
                                       "--embedding-api", "https://search.invalid/v1",
                                       "--embedding-model", "team/search"], opener=transport), 0)
        self.assertEqual(transport.calls, [])
        text = output.getvalue()
        self.assertIn("embedding API receives document text", text)
        self.assertNotIn("answer API", text)
        self.assertNotIn("--no-deps", text)
        env = Path(".env.server").read_text(encoding="utf-8")
        self.assertIn("EMBED_MODEL=team/search", env)
        self.assertNotIn("LOCALRAG_ANSWER_API", env)

    def test_pc_init_defaults_to_gemma_only_for_local_answers(self):
        self.addCleanup(os.chdir, Path.cwd())
        os.chdir(self.config.parent)
        for name in ("docker-compose.server.yml", "docker-compose.server.pc.yml"):
            Path(name).touch()
        Path("docs").mkdir()
        args = ["server", "init", "--pc", "docs"]
        code, out, _ = self.run_cli([*args, "--answer-api", "https://service.invalid/v1", "--json"])
        self.assertEqual((code, json.loads(out)["error"]["code"]), (2, "usage_error"))
        self.assertFalse(Path("secrets").exists() or Path(".env.server").exists())
        code, out, err = self.run_cli(args)
        self.assertEqual((code, err), (0, ""))
        result = json.loads(out)
        self.assertEqual(result["server"], "http://127.0.0.1:7860")
        self.assertEqual(result["next_command"], "docker compose --env-file .env.server up -d --build")
        env = Path(result["env_file"]).read_text(encoding="utf-8").splitlines()
        self.assertIn("LLM_MODEL=gemma4:12b-it-qat", env)
        self.assertIn("COMPOSE_FILE=docker-compose.server.yml" + os.pathsep + "docker-compose.server.pc.yml", env)
        self.assertTrue(Path("secrets/localrag-api-keys.json").is_file())

    @unittest.skipUnless(os.name == "nt", "Windows access control lists")
    def test_server_init_creates_private_directory_and_files_on_windows(self):
        powershell = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
        if not powershell.is_file():
            self.skipTest("Windows PowerShell is unavailable for independent ACL inspection")
        directory = self.config.parent / "new parent" / "ключи"
        with patch.object(cli.secrets, "token_urlsafe", side_effect=["fixture-query", "fixture-admin"]):
            code, out, err = self.run_cli(["server", "init", "--directory", str(directory), "--json"])
        self.assertEqual((code, err), (0, ""))
        self.assertNotIn("fixture-", out)
        # Inspect the directory and all three children independently of the CLI.
        check = """
        $ErrorActionPreference = 'Stop'
        $sid = [System.Security.Principal.SecurityIdentifier]
        $owner = [System.Security.Principal.WindowsIdentity]::GetCurrent().User.Value
        $dir = $env:LOCALRAG_TEST_DIRECTORY
        if (-not [IO.Directory]::GetAccessControl($dir).AreAccessRulesProtected) { exit 11 }
        foreach ($name in '.', 'query.key', 'admin.key', 'localrag-api-keys.json') {
            $acl = [IO.File]::GetAccessControl([IO.Path]::Combine($dir, $name))
            if ($acl.GetOwner($sid).Value -notin $owner, 'S-1-5-32-544') { exit 2 }
            $rules = $acl.GetAccessRules($true, $true, $sid)
            if ($rules.Count -eq 0) { exit 3 }
            foreach ($rule in $rules) {
                if ($rule.AccessControlType -eq 'Allow' -and
                    $rule.IdentityReference.Value -notin $owner, 'S-1-3-4', 'S-1-5-18', 'S-1-5-32-544') { exit 4 }
            }
        }
        """
        result = subprocess.run([powershell, "-NoProfile", "-NonInteractive", "-Command", check],
                                env=dict(os.environ, LOCALRAG_TEST_DIRECTORY=str(directory)),
                                capture_output=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)

    @unittest.skipUnless(os.name == "nt", "Windows access control lists")
    def test_server_init_requires_verified_acl_before_key_generation(self):
        for case, result in (("unprotected", "D:(A;OICI;FA;;;WD)"), ("unreadable", PermissionError("private-path"))):
            with self.subTest(case=case):
                directory = self.config.parent / case
                with patch.object(cli, "_windows_directory_acl", side_effect=[result]), \
                        patch.object(cli.secrets, "token_urlsafe") as generate:
                    code, out, err = self.run_cli(["server", "init", "--directory", str(directory), "--json"])
                self.assertEqual((code, err), (2, ""))
                self.assertEqual(json.loads(out)["error"]["code"], "invalid_config")
                self.assertNotIn("private-path", out)
                self.assertNotIn(str(directory), out)
                generate.assert_not_called()
                self.assertEqual(list(directory.iterdir()), [])

    def test_server_launch_does_not_require_client_config(self):
        self.config.write_text('invalid config')
        with patch.object(cli.importlib.util, "find_spec", return_value=object()), patch.object(cli.Path, "is_file", return_value=True), patch.object(cli.sys, "platform", "linux"), patch.object(cli.os, "execvpe"):
            self.assertEqual(self.run_cli(["server", "launch"])[0], 0)

    def test_real_http_redirect_does_not_send_key_to_target(self):
        received = []
        class Target(BaseHTTPRequestHandler):
            def do_GET(self):
                received.append(self.headers.get("Authorization"))
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b'{}')
            def log_message(self, *args):
                pass
        target = ThreadingHTTPServer(("127.0.0.1", 0), Target)
        class Redirect(Target):
            def do_GET(self):
                self.send_response(302)
                self.send_header("Location", f"http://127.0.0.1:{target.server_port}/steal")
                self.end_headers()
        source = ThreadingHTTPServer(("127.0.0.1", 0), Redirect)
        threads = [threading.Thread(target=server.serve_forever, daemon=True) for server in (source, target)]
        for thread in threads:
            thread.start()
        try:
            config = {"server": f"http://127.0.0.1:{source.server_port}", "timeout": 2, "api_key": "secret", "request_id": None}
            with self.assertRaises(cli.CLIError):
                cli.HTTPClient(config).call("GET", "/api/v1/roles")
            self.assertEqual(received, [])
        finally:
            for server in (source, target):
                server.shutdown()
                server.server_close()
            for thread in threads:
                thread.join()


if __name__ == "__main__":
    unittest.main()
