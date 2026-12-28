"""Transport failure regressions; no server, model, or external network required."""
import contextlib
from http.client import BadStatusLine, HTTPResponse, IncompleteRead, RemoteDisconnected
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import os
from pathlib import Path
import socket
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import ProxyHandler, build_opener

from localrag import cli


class BrokenBody(io.BytesIO):
    def __init__(self, failure):
        super().__init__()
        self.failure = failure

    def read(self, *args):
        raise self.failure


class Transport:
    def __init__(self, response=None, failure=None):
        self.response = response
        self.failure = failure
        self.calls = 0

    def open(self, req, timeout):
        self.calls += 1
        if self.failure is not None:
            raise self.failure
        return self.response


class CLIHarness(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        config = Path(self.tmp.name) / "client.json"
        config.write_text("{}", encoding="utf-8")
        config.chmod(0o600)
        self.key = "synthetic_private_key"
        env = {k: v for k, v in os.environ.items() if not k.startswith("LOCALRAG_")}
        env.update(LOCALRAG_CLIENT_CONFIG=str(config), LOCALRAG_API_KEY=self.key)
        patcher = patch.dict(os.environ, env, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)

    def run_cli(self, transport, *, json_output=True, command=None):
        out, err = io.StringIO(), io.StringIO()
        argv = list(command) if command is not None else ["ask", "synthetic-private-question"]
        argv.extend(["--request-id", "client-req"])
        if json_output:
            argv.append("--json")
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(argv, opener=transport)
        self.assertEqual(transport.calls, 1, "An uncertain POST must never be retried automatically")
        self.assertNotIn(self.key, out.getvalue() + err.getvalue())
        self.assertNotIn("synthetic-private-question", out.getvalue() + err.getvalue())
        return code, out.getvalue(), err.getvalue()

    def http_error(self, status, body, headers=None):
        return HTTPError("http://invalid.test", status, "private upstream message",
                         headers or {}, body)


class HTTPFailureTests(CLIHarness):
    def test_text_failure_includes_the_request_id_for_logs(self):
        body = io.BytesIO(b'{"error":{"code":"internal_error","message":"private","request_id":"req-500"}}')
        code, out, err = self.run_cli(Transport(failure=self.http_error(500, body)), json_output=False)
        self.assertEqual((code, out), (4, ""))
        self.assertIn("[request_id=req-500]", err)
        self.assertNotIn("private", err)

    def test_unrecognized_index_status_keeps_the_local_hint(self):
        body = io.BytesIO(b'{"error":{"code":"index_not_ready","message":"private"}}')
        failure = self.http_error(503, body, {"X-LocalRAG-Index-Status": "private"})
        code, out, err = self.run_cli(Transport(failure=failure), json_output=False)
        self.assertEqual((code, out), (5, ""))
        self.assertIn("localrag index status", err)
        self.assertNotIn("private", err)

    def test_only_a_temporary_conflict_suggests_waiting_on_stderr(self):
        for flag in (True, False, None):
            with self.subTest(flag=flag):
                detail = {"code": "operation_conflict", "message": self.key, "retryable": flag}
                body = io.BytesIO(json.dumps({"error": detail}).encode())
                code, out, err = self.run_cli(Transport(failure=self.http_error(409, body)), json_output=False)
                self.assertEqual((code, out), (4, ""))
                self.assertEqual("Wait for it to finish" in err, flag is True)
                self.assertTrue(body.closed)

    def test_retryable_is_boolean_and_cannot_override_auth_or_unrelated_errors(self):
        for status, name, flag, expected, exit_code in [
            (409, "operation_conflict", True, True, 4),
            (409, "operation_conflict", False, False, 4),
            (409, "operation_conflict", 1, False, 4),
            (409, "operation_conflict", "true", False, 4),
            (409, "unknown", True, False, 4),
            (403, "forbidden", True, False, 3),
            (429, "queue_full", True, True, 5),
            (503, "dependency_unavailable", False, False, 5),
            (503, "dependency_unavailable", 0, True, 5),
            (504, "query_timeout", True, True, 5),
        ]:
            with self.subTest(status=status, name=name, flag=flag):
                detail = {"code": name, "message": self.key, "request_id": "req_server", "retryable": flag}
                body = io.BytesIO(json.dumps({"error": detail}).encode())
                code, out, err = self.run_cli(Transport(failure=self.http_error(status, body)))
                self.assertEqual((code, err), (exit_code, ""))
                self.assertIs(json.loads(out)["error"]["retryable"], expected)
                self.assertTrue(body.closed)

    def test_non_object_error_envelopes_keep_http_status(self):
        for envelope in (None, [], "synthetic_private_key", 17, False):
            with self.subTest(envelope_type=type(envelope).__name__):
                body = io.BytesIO(json.dumps({"error": envelope}).encode())
                transport = Transport(failure=self.http_error(503, body, {"X-Request-ID": "server-req"}))
                code, out, err = self.run_cli(transport)
                self.assertEqual((code, err), (5, ""))
                self.assertEqual(json.loads(out)["error"], {
                    "code": "not_ready", "message": "Server dependencies are not ready.",
                    "request_id": "server-req", "retryable": True})
                self.assertTrue(body.closed)

    def test_invalid_json_keeps_header_request_id(self):
        body = io.BytesIO(b"<html>synthetic_private_key</html>")
        code, out, err = self.run_cli(Transport(failure=self.http_error(502, body, {"X-Request-ID": "proxy-req"})))
        self.assertEqual((code, err), (4, ""))
        self.assertEqual(json.loads(out)["error"]["request_id"], "proxy-req")
        self.assertTrue(body.closed)

    def test_invalid_body_id_falls_back_to_safe_header(self):
        for request_id in ("invalid id", self.key, 17, {"raw": "synthetic_private_key"}):
            with self.subTest(request_id_type=type(request_id).__name__):
                body = io.BytesIO(json.dumps({"error": {"code": "validation_error", "request_id": request_id}}).encode())
                code, out, err = self.run_cli(Transport(failure=self.http_error(422, body, {"X-Request-ID": "header-req"})))
                self.assertEqual((code, err), (4, ""))
                self.assertEqual(json.loads(out)["error"]["request_id"], "header-req")

    def test_api_key_cannot_be_reflected_as_error_code_or_id(self):
        body = io.BytesIO(json.dumps({"error": {"code": self.key, "request_id": self.key}}).encode())
        code, out, err = self.run_cli(Transport(failure=self.http_error(401, body, {"X-Request-ID": self.key})))
        self.assertEqual((code, err), (3, ""))
        self.assertEqual(json.loads(out)["error"]["code"], "unauthorized")
        self.assertEqual(json.loads(out)["error"]["request_id"], "client-req")

    def test_empty_error_code_is_not_accepted(self):
        body = io.BytesIO(b'{"error":{"code":""}}')
        code, out, err = self.run_cli(Transport(failure=self.http_error(403, body)))
        self.assertEqual((code, err), (3, ""))
        self.assertEqual(json.loads(out)["error"]["code"], "forbidden")

    def test_embedded_key_is_not_reflected_in_error_code(self):
        for candidate in ("prefix_" + self.key, self.key + "_suffix", "prefix_" + self.key + "_suffix"):
            for json_output in (False, True):
                with self.subTest(candidate=candidate, json_output=json_output):
                    body = io.BytesIO(json.dumps({"error": {"code": candidate, "request_id": "safe-req"}}).encode())
                    code, out, err = self.run_cli(Transport(failure=self.http_error(401, body)), json_output=json_output)
                    self.assertEqual(code, 3)
                    if json_output:
                        self.assertEqual(err, "")
                        self.assertEqual(json.loads(out)["error"]["code"], "unauthorized")
                        self.assertEqual(json.loads(out)["error"]["request_id"], "safe-req")
                    else:
                        self.assertEqual(out, "")
                        self.assertIn("API key was rejected.", err)

    def test_embedded_key_request_ids_use_safe_fallback(self):
        for candidate in ("prefix_" + self.key, self.key + "_suffix", "prefix_" + self.key + "_suffix"):
            scenarios = ((candidate, "header-req", "header-req"),
                         (None, candidate, "client-req"),
                         (candidate, candidate, "client-req"))
            for body_id, header_id, expected in scenarios:
                for json_output in (False, True):
                    with self.subTest(body_id=body_id, header_id=header_id, json_output=json_output):
                        body = io.BytesIO(json.dumps({"error": {"code": "validation_error", "request_id": body_id}}).encode())
                        transport = Transport(failure=self.http_error(422, body, {"X-Request-ID": header_id}))
                        code, out, err = self.run_cli(transport, json_output=json_output)
                        self.assertEqual(code, 4)
                        if json_output:
                            self.assertEqual(err, "")
                            self.assertEqual(json.loads(out)["error"]["code"], "validation_error")
                            self.assertEqual(json.loads(out)["error"]["request_id"], expected)
                        else:
                            self.assertEqual(out, "")
                            self.assertIn(f"[request_id={expected}]", err)

    def test_safe_error_metadata_remains_available_without_key(self):
        body = io.BytesIO(b'{"error":{"code":"dependency_unavailable","request_id":"server-req"}}')
        transport = Transport(failure=self.http_error(503, body, {"X-Request-ID": "header-req"}))
        config = {"api_key": None, "server": "http://invalid.test", "timeout": 2, "request_id": None}
        with self.assertRaises(cli.CLIError) as caught:
            cli.HTTPClient(config, transport).call("GET", "/health/ready", auth=False)
        self.assertEqual(caught.exception.exit_code, 5)
        self.assertEqual(caught.exception.payload["error"]["code"], "dependency_unavailable")
        self.assertEqual(caught.exception.payload["error"]["request_id"], "server-req")
        self.assertEqual(transport.calls, 1)
        self.assertTrue(body.closed)

    def test_non_secret_partial_fragments_remain_valid(self):
        body = io.BytesIO(b'{"error":{"code":"synthetic_trace","request_id":"synthetic-req"}}')
        code, out, err = self.run_cli(Transport(failure=self.http_error(422, body)))
        self.assertEqual((code, err), (4, ""))
        self.assertEqual(json.loads(out)["error"]["code"], "synthetic_trace")
        self.assertEqual(json.loads(out)["error"]["request_id"], "synthetic-req")

    def test_partial_success_body_is_structured_and_closed(self):
        body = BrokenBody(IncompleteRead(b"synthetic_private_key", 20))
        code, out, err = self.run_cli(Transport(response=body))
        self.assertEqual((code, err), (5, ""))
        self.assertEqual(json.loads(out)["error"]["code"], "connection_error")
        self.assertEqual(json.loads(out)["error"]["request_id"], "client-req")
        self.assertTrue(body.closed)

    def test_protocol_failures_before_headers_are_structured(self):
        for failure in (RemoteDisconnected("synthetic_private_key"), BadStatusLine("synthetic_private_key")):
            with self.subTest(failure=type(failure).__name__):
                code, out, err = self.run_cli(Transport(failure=failure))
                self.assertEqual((code, err), (5, ""))
                self.assertEqual(json.loads(out)["error"]["code"], "connection_error")

    def test_error_body_read_failures_preserve_known_http_status(self):
        for status, expected_code, expected_exit in ((401, "unauthorized", 3), (503, "not_ready", 5)):
            for failure in (IncompleteRead(b"synthetic_private_key", 20), TimeoutError("synthetic_private_key")):
                with self.subTest(status=status, failure=type(failure).__name__):
                    body = BrokenBody(failure)
                    code, out, err = self.run_cli(Transport(failure=self.http_error(status, body, {"X-Request-ID": "header-req"})))
                    self.assertEqual((code, err), (expected_exit, ""))
                    self.assertEqual(json.loads(out)["error"]["code"], expected_code)
                    self.assertEqual(json.loads(out)["error"]["request_id"], "header-req")
                    self.assertTrue(body.closed)

    def test_text_mode_reports_protocol_failure_without_traceback(self):
        code, out, err = self.run_cli(Transport(failure=BadStatusLine(self.key)), json_output=False)
        self.assertEqual((code, out), (5, ""))
        self.assertIn("localrag:", err)
        self.assertNotIn("Traceback", err)

    def test_real_http_truncated_responses_are_not_retried(self):
        received = []

        class Handler(BaseHTTPRequestHandler):
            status = 200

            def do_POST(self):
                self.rfile.read(int(self.headers["Content-Length"]))
                received.append(self.status)
                body = b'{"answer":"incomplete'
                self.send_response(self.status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body) + 100))
                self.send_header("X-Request-ID", "wire-req")
                self.end_headers()
                self.wfile.write(body)
                self.close_connection = True

            def log_message(self, *args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        opener = build_opener(ProxyHandler({}), cli.NoRedirect())

        class WireTransport:
            calls = 0

            def open(self, req, timeout):
                self.calls += 1
                return opener.open(req, timeout=timeout)

        with patch.dict(os.environ, {"LOCALRAG_SERVER": f"http://127.0.0.1:{server.server_port}",
                                     "LOCALRAG_TIMEOUT": "2"}):
            for status, expected in ((200, "connection_error"), (503, "not_ready")):
                with self.subTest(status=status):
                    Handler.status = status
                    code, out, err = self.run_cli(WireTransport())
                    self.assertEqual((code, err), (5, ""))
                    self.assertEqual(json.loads(out)["error"]["code"], expected)
                    if status == 503:
                        self.assertEqual(json.loads(out)["error"]["request_id"], "wire-req")
        self.assertEqual(received, [200, 503])


class SocketTimeoutTransport:
    """Exercise the platform's timeout conversion without ever connecting."""
    def __init__(self):
        self.calls = 0
        self.probe = None
        self.response = None

    def open(self, req, timeout):
        self.calls += 1
        self.probe = socket.socket()
        with self.probe:
            self.probe.settimeout(timeout)
            self.accepted_timeout = self.probe.gettimeout()
        self.response = io.BytesIO(b'{"answer":"timeout fixture","sources":[]}')
        return self.response


class SocketTimeoutTests(CLIHarness):
    def test_socket_timeout_overflow_is_structured_and_not_retried(self):
        for json_output in (False, True):
            with self.subTest(json_output=json_output):
                transport = SocketTimeoutTransport()
                with patch.dict(os.environ, {"LOCALRAG_TIMEOUT": "1e300"}):
                    code, out, err = self.run_cli(transport, json_output=json_output)
                self.assertEqual(code, 2)
                self.assertEqual(transport.probe.fileno(), -1)
                self.assertIsNone(transport.response)
                if json_output:
                    self.assertEqual(err, "")
                    self.assertEqual(json.loads(out)["error"], {
                        "code": "invalid_config", "message": "HTTP timeout exceeds this platform's supported range.",
                        "request_id": "client-req", "retryable": False})
                else:
                    self.assertEqual(out, "")
                    self.assertIn("localrag:", err)
                self.assertNotIn("1e300", out + err)
                self.assertNotIn("Traceback", out + err)

    def test_supported_socket_timeouts_retain_success_and_close_resources(self):
        for timeout in ("0.25", "1.5", "360"):
            with self.subTest(timeout=timeout):
                transport = SocketTimeoutTransport()
                with patch.dict(os.environ, {"LOCALRAG_TIMEOUT": timeout}):
                    code, out, err = self.run_cli(transport)
                self.assertEqual((code, err), (0, ""))
                self.assertEqual(json.loads(out)["answer"], "timeout fixture")
                self.assertEqual(transport.accepted_timeout, float(timeout))
                self.assertEqual(transport.probe.fileno(), -1)
                self.assertTrue(transport.response.closed)


class ContentLengthTests(CLIHarness):
    def raw_response(self, status):
        # The declared integer is huge; the actual fixture buffer is under 1 KiB.
        raw = (f"HTTP/1.1 {status} Fixture\r\nContent-Length: {10**400}\r\n"
               "X-Request-ID: length-header\r\n\r\nsynthetic_private_key").encode()
        self.assertLess(len(raw), 1024)
        stream = io.BytesIO(raw)
        response = HTTPResponse(SimpleNamespace(makefile=lambda *args: stream))
        response.begin()
        return response, stream

    def test_unrepresentable_content_length_success_is_safe(self):
        for json_output in (False, True):
            with self.subTest(json_output=json_output):
                response, stream = self.raw_response(200)
                code, out, err = self.run_cli(Transport(response=response), json_output=json_output)
                self.assertEqual(code, 5)
                if json_output:
                    self.assertEqual(err, "")
                    self.assertEqual(json.loads(out)["error"]["code"], "connection_error")
                    self.assertEqual(json.loads(out)["error"]["request_id"], "client-req")
                else:
                    self.assertEqual(out, "")
                    self.assertIn("localrag:", err)
                self.assertTrue(stream.closed)
                self.assertTrue(response.isclosed())

    def test_unrepresentable_content_length_error_retains_status(self):
        for status, exit_code, expected in ((401, 3, "unauthorized"), (503, 5, "not_ready")):
            for json_output in (False, True):
                with self.subTest(status=status, json_output=json_output):
                    response, stream = self.raw_response(status)
                    failure = self.http_error(status, response, response.headers)
                    code, out, err = self.run_cli(Transport(failure=failure), json_output=json_output)
                    self.assertEqual(code, exit_code)
                    if json_output:
                        self.assertEqual(err, "")
                        self.assertEqual(json.loads(out)["error"]["code"], expected)
                        self.assertEqual(json.loads(out)["error"]["request_id"], "length-header")
                    else:
                        self.assertEqual(out, "")
                        self.assertIn("localrag:", err)
                    self.assertTrue(stream.closed)
                    self.assertTrue(response.isclosed())


class JSONDepthTests(CLIHarness):
    def nested_value(self):
        # Python's JSON C-decoder guard need not equal getrecursionlimit().
        # Select an actually unsupported fixture instead of assuming a depth.
        for depth in (2048, 4096, 8192):
            value = b"[" * depth + b"0" + b"]" * depth
            self.assertLess(len(value), 64 * 1024)
            try:
                json.loads(value)
            except RecursionError:
                return value
        self.skipTest("Decoder supports all bounded fixtures; parser-limit edge not reproduced")

    def test_deep_json_query_response_is_structured_before_output(self):
        for json_output in (False, True):
            with self.subTest(json_output=json_output):
                raw = b'{"answer":"unvalidated-depth-answer","sources":' + self.nested_value() + b'}'
                self.assertLess(len(raw), 64 * 1024)
                body = io.BytesIO(raw)
                code, out, err = self.run_cli(Transport(response=body), json_output=json_output)
                self.assertEqual(code, 4)
                if json_output:
                    self.assertEqual(err, "")
                    self.assertEqual(json.loads(out)["error"]["code"], "invalid_response")
                else:
                    self.assertEqual(out, "")
                    self.assertIn("localrag:", err)
                self.assertNotIn("unvalidated-depth-answer", out + err)
                self.assertNotIn("Traceback", out + err)
                self.assertTrue(body.closed)

    def test_deep_json_error_body_retains_status_and_header(self):
        for status, exit_code, expected in ((401, 3, "unauthorized"), (503, 5, "not_ready")):
            for json_output in (False, True):
                with self.subTest(status=status, json_output=json_output):
                    raw = (b'{"error":{"code":"body-code","request_id":"body-req","message":'
                           + self.nested_value() + b'}}')
                    self.assertLess(len(raw), 64 * 1024)
                    body = io.BytesIO(raw)
                    failure = self.http_error(status, body, {"X-Request-ID": "depth-header"})
                    code, out, err = self.run_cli(Transport(failure=failure), json_output=json_output)
                    self.assertEqual(code, exit_code)
                    if json_output:
                        self.assertEqual(err, "")
                        self.assertEqual(json.loads(out)["error"]["code"], expected)
                        self.assertEqual(json.loads(out)["error"]["request_id"], "depth-header")
                    else:
                        self.assertEqual(out, "")
                        self.assertIn("localrag:", err)
                    self.assertNotIn("Traceback", out + err)
                    self.assertTrue(body.closed)


class JSONRenderTests(CLIHarness):
    def nested_reply(self):
        for depth in (1032, 2048, 4096):
            raw = (b'{"status":"ready","details":' + b'[' * depth + b'0'
                   + b']' * depth + b',"notice":"fixture-render-marker"}')
            self.assertLess(len(raw), 64 * 1024)
            try:
                value = json.loads(raw)
                json.dumps(value, ensure_ascii=False)
            except RecursionError:
                continue
            try:
                json.dumps(value, ensure_ascii=False, indent=2)
            except RecursionError:
                return raw, depth
        self.skipTest("No bounded parseable/compact-encodable pretty-encoder edge reproduced")

    def test_pretty_nested_status_is_structured_before_stdout(self):
        raw, _depth = self.nested_reply()
        body = io.BytesIO(raw)
        code, out, err = self.run_cli(Transport(response=body), json_output=False, command=["status"])
        self.assertEqual(code, 4)
        self.assertEqual(out, "")
        self.assertIn("localrag:", err)
        self.assertNotIn("fixture-render-marker", err)
        self.assertNotIn("Traceback", err)
        self.assertTrue(body.closed)

    def test_compact_json_retains_parseable_nested_status(self):
        raw, depth = self.nested_reply()
        body = io.BytesIO(raw)
        code, out, err = self.run_cli(Transport(response=body), command=["status"])
        self.assertEqual((code, err), (0, ""))
        value = json.loads(out)
        self.assertEqual((value["status"], value["notice"]), ("ready", "fixture-render-marker"))
        nested = value["details"]
        for _ in range(depth):
            self.assertIsInstance(nested, list)
            self.assertEqual(len(nested), 1)
            nested = nested[0]
        self.assertEqual(nested, 0)
        self.assertTrue(body.closed)

    def test_pretty_shallow_status_keeps_unicode_and_metadata(self):
        value = {"status": "ready", "details": [{"label": "Пример", "count": 2}]}
        body = io.BytesIO(json.dumps(value, ensure_ascii=False).encode("utf-8"))
        code, out, err = self.run_cli(Transport(response=body), json_output=False, command=["status"])
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(json.loads(out), value)
        self.assertIn("Пример", out)
        self.assertTrue(out.startswith("{\n"))
        self.assertTrue(body.closed)


class DuplicateFieldTests(CLIHarness):
    def test_ambiguous_success_is_never_rendered(self):
        for raw in [
            br'{"request_id":"other","request_\u0069d":"client-req","answer":"untrusted"}',
            b'{"answer":"old","answer":"untrusted"}',
            b'{"answer":"untrusted","sources":[{"file":"old","file":"new","excerpt":"text"}]}',
            b'{"answer":"untrusted","sources":[{"file":"old","excerpt":"text"}],"sources":[]}',
        ]:
            for json_output in (False, True):
                with self.subTest(raw=raw, json_output=json_output):
                    stream = io.BytesIO(raw)
                    code, out, err = self.run_cli(Transport(response=stream), json_output=json_output)
                    self.assertTrue(stream.closed)
                    self.assertEqual(code, 4)
                    if json_output:
                        self.assertEqual(err, "")
                        self.assertEqual(json.loads(out)["error"]["code"], "invalid_response")
                    else:
                        self.assertEqual(out, "")
                        self.assertIn("localrag:", err)
                    self.assertNotIn("untrusted", out + err)

    def test_duplicate_error_fields_fall_back_to_status_and_header(self):
        body = io.BytesIO(b'{"error":{"code":"operation_conflict","request_id":"untrusted",'
                          b'"retryable":false,"retryable":true}}')
        failure = self.http_error(409, body, {"X-Request-ID": "header-req"})
        code, out, err = self.run_cli(Transport(failure=failure), command=["index", "rebuild"])
        self.assertEqual((code, err), (4, ""))
        detail = json.loads(out)["error"]
        self.assertEqual((detail["code"], detail["request_id"]), ("http_error", "header-req"))
        self.assertFalse(detail["retryable"])
        self.assertTrue(body.closed)

    def test_repeated_names_in_separate_objects_are_valid(self):
        source = {"file": "report.txt", "excerpt": "duplicate JSON key names"}
        reply = {"answer": "text", "sources": [source, dict(source, file="other.txt")],
                 "details": {"file": "title", "File": "a different name"}}
        stream = io.BytesIO(json.dumps(reply).encode())
        code, out, err = self.run_cli(Transport(response=stream))
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(json.loads(out), reply)
        self.assertTrue(stream.closed)


class JSONNumberTests(CLIHarness):
    def test_non_finite_json_tokens_are_rejected_before_output(self):
        for number in ("NaN", "Infinity", "-Infinity", "1e400"):
            for json_output in (False, True):
                with self.subTest(number=number, json_output=json_output):
                    body = io.BytesIO((
                        '{"answer":"unvalidated-number-answer","sources":['
                        '{"file":"fixture.txt","excerpt":"fixture","score":' + number + '}]}').encode())
                    code, out, err = self.run_cli(Transport(response=body), json_output=json_output)
                    self.assertEqual(code, 4)
                    if json_output:
                        self.assertEqual(err, "")
                        self.assertEqual(json.loads(out)["error"]["code"], "invalid_response")
                    else:
                        self.assertEqual(out, "")
                        self.assertIn("localrag:", err)
                    self.assertNotIn("unvalidated-number-answer", out + err)
                    self.assertTrue(body.closed)

    def test_non_finite_error_body_retains_status_and_header(self):
        for number in ("NaN", "Infinity", "-Infinity", "1e400"):
            with self.subTest(number=number):
                body = io.BytesIO(('{"error":{"code":"dependency_unavailable",'
                                   '"request_id":"body-req","detail":' + number + '}}').encode())
                code, out, err = self.run_cli(Transport(failure=self.http_error(
                    503, body, {"X-Request-ID": "header-req"})))
                self.assertEqual((code, err), (5, ""))
                self.assertEqual(json.loads(out)["error"], {
                    "code": "not_ready", "message": "Server dependencies are not ready.",
                    "request_id": "header-req", "retryable": True})
                self.assertTrue(body.closed)

    def test_finite_json_numbers_keep_compatible_output(self):
        for number in ("0", "-0.25", "1e300", "-1e300", "1e-300"):
            with self.subTest(number=number):
                raw = ('{"answer":"finite answer","sources":['
                       '{"file":"fixture.txt","excerpt":"fixture","score":' + number + '}]}').encode()
                code, out, err = self.run_cli(Transport(response=io.BytesIO(raw)))
                self.assertEqual((code, err), (0, ""))
                self.assertEqual(json.loads(out), json.loads(raw))

    def test_number_names_in_strings_remain_valid(self):
        value = {"answer": "Strings may mention NaN, Infinity and -Infinity.", "sources": []}
        for json_output in (False, True):
            code, out, err = self.run_cli(Transport(response=io.BytesIO(json.dumps(value).encode())),
                                          json_output=json_output)
            self.assertEqual((code, err), (0, ""))
            if json_output:
                self.assertEqual(json.loads(out), value)
            else:
                self.assertEqual(out.strip(), value["answer"])


class QueryResponseTests(CLIHarness):
    def transport(self, value):
        return Transport(response=io.BytesIO(json.dumps(value, ensure_ascii=False).encode("utf-8")))

    def assert_invalid(self, value):
        for json_output in (False, True):
            with self.subTest(json_output=json_output):
                code, out, err = self.run_cli(self.transport(value), json_output=json_output)
                self.assertEqual(code, 4)
                if json_output:
                    self.assertEqual(err, "")
                    self.assertEqual(json.loads(out)["error"]["code"], "invalid_response")
                    self.assertEqual(json.loads(out)["error"]["request_id"], "client-req")
                else:
                    self.assertEqual(out, "", "Validate the whole response before printing an answer")
                    self.assertIn("localrag:", err)
                self.assertNotIn("unvalidated-answer-marker", out + err)

    def test_missing_or_non_string_answer_is_rejected(self):
        for value in (None, [], {}, {"ok": True}, {"answer": None}, {"answer": 12},
                      {"answer": True}, {"answer": ["unvalidated-answer-marker"]}):
            with self.subTest(value=value):
                self.assert_invalid(value)

    def test_non_list_sources_are_rejected(self):
        for sources in (None, {}, "unvalidated-answer-marker", 1):
            with self.subTest(sources_type=type(sources).__name__):
                self.assert_invalid({"answer": "unvalidated-answer-marker", "sources": sources})

    def test_malformed_source_rows_are_rejected(self):
        for source in (None, "text", 1, {}, {"file": 1, "excerpt": "text"},
                       {"file": "doc.txt", "excerpt": None}):
            with self.subTest(source=source):
                self.assert_invalid({"answer": "unvalidated-answer-marker", "sources": [source]})

    def test_source_file_must_be_a_relative_posix_path(self):
        for file in ("", "/private.txt", "//server/share/doc.txt", r"\\server\share\doc.txt",
                     "C:/private.txt", "dir/D:private.txt", r"dir\private.txt", "dir/../private.txt",
                     "dir/./private.txt", "dir//private.txt", "dir/", "dir/\nprivate.txt"):
            with self.subTest(file=file):
                self.assert_invalid({"answer": "unvalidated-answer-marker", "sources": [
                    {"file": "ok.txt", "excerpt": "text"}, {"file": file, "excerpt": "private"}]})

    def test_source_excerpt_and_ranking_follow_the_query_contract(self):
        valid = {"file": "Мои заметки/..черновик.txt", "excerpt": "Б" * 2000, "score": -2,
                 "score_kind": "hybrid_rank", "extension": True}
        reply = {"answer": "Ответ", "sources": [valid, {**valid, "score": None, "score_kind": None}]}
        code, out, err = self.run_cli(self.transport(reply))
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(json.loads(out), reply)
        for invalid in ({"excerpt": "Б" * 2001}, {"score": True}, {"score": "2"}, {"score": None},
                        {"score_kind": "confidence"}, {"score_kind": None}):
            with self.subTest(field=next(iter(invalid))):
                self.assert_invalid({"answer": "unvalidated-answer-marker", "sources": [{**valid, **invalid}]})

    def test_invalid_page_is_rejected(self):
        for page in (True, 0, -1, "2", 1.5, {}):
            with self.subTest(page=page):
                self.assert_invalid({"answer": "unvalidated-answer-marker", "sources": [
                    {"file": "doc.pdf", "excerpt": "text", "page": page}]})

    def test_source_location_must_be_consistent_before_rendering(self):
        valid = {"file": "ok.txt", "excerpt": "text"}
        for invalid in ({"line_start": 1}, {"line_end": 2}, {"line_start": 3, "line_end": 2},
                        {"line_start": True, "line_end": 3}, {"line_start": 0, "line_end": 1},
                        {"line_start": 1, "line_end": "3"}, {"synthetic": "false"},
                        {"synthetic": True, "page": 1},
                        {"synthetic": True, "line_start": 1, "line_end": 2}):
            with self.subTest(invalid=invalid):
                self.assert_invalid({"answer": "unvalidated-answer-marker", "sources": [
                    valid, {**valid, **invalid}]})

    def test_real_coordinates_and_filename_metadata_are_distinct_in_text_and_json(self):
        value = {"answer": "Answer", "sources": [
            {"file": "report.pdf", "excerpt": "From page", "page": 1, "line_start": 4, "line_end": 5},
            {"file": "report.pdf", "excerpt": "From name", "synthetic": True,
             "page": None, "line_start": None, "line_end": None},
            {"file": "notes.txt", "excerpt": "Note", "line_start": 7, "line_end": 7}]}
        code, out, err = self.run_cli(self.transport(value), json_output=False)
        self.assertEqual((code, err), (0, ""))
        self.assertIn("[report.pdf: page 1, lines 4-5]\nFrom page", out)
        self.assertIn("[report.pdf: filename metadata]\nFrom name", out)
        self.assertIn("[notes.txt: line 7]\nNote", out)
        code, out, err = self.run_cli(self.transport(value))
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(json.loads(out), value)

    def test_late_bad_source_does_not_print_partial_answer(self):
        self.assert_invalid({"answer": "unvalidated-answer-marker", "sources": [
            {"file": "valid.txt", "excerpt": "valid"}, None]})

    def test_valid_response_retains_unicode_sources_and_metadata(self):
        value = {"answer": "Ответ", "sources": [
            {"file": "документы/книга.pdf", "excerpt": "Источник", "page": 2,
             "score": 1.25, "score_kind": "hybrid_rank"}],
            "request_id": "server-req", "model": "org/model:9b", "duration_ms": 25,
            "index_revision": "idx_1"}
        code, out, err = self.run_cli(self.transport(value))
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(json.loads(out), value)
        code, out, err = self.run_cli(self.transport(value), json_output=False)
        self.assertEqual((code, err), (0, ""))
        self.assertIn("Ответ", out)
        self.assertIn("[документы/книга.pdf: page 2]", out)

    def test_empty_answer_and_omitted_or_empty_sources_remain_valid(self):
        for value in ({"answer": ""}, {"answer": "", "sources": []}):
            code, out, err = self.run_cli(self.transport(value))
            self.assertEqual((code, err), (0, ""))
            self.assertEqual(json.loads(out), value)


if __name__ == "__main__":
    unittest.main()
