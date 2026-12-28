"""Opt-in real Uvicorn stop tests; no ML or live LocalRAG stand involved."""
from concurrent.futures import ThreadPoolExecutor
import hashlib
import importlib.util
import json
import logging
import os
from pathlib import Path
import runpy
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch
from urllib import request
import uuid


ROOT = Path(__file__).resolve().parents[2]
start_python = runpy.run_path(str(ROOT / "tests/fixture_python.py"))["start_python"]
ServerProbe = runpy.run_path(str(Path(__file__).with_name("probe_image.py")))["ServerProbe"]


def events(path):
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []


def check_drain(rows, pid):
    expected = ["startup", "request_started", "shutdown_started", "request_finished", "shutdown_complete"]
    if [row["event"] for row in rows] != expected or any(row["pid"] != pid for row in rows):
        raise AssertionError("Expected a single clean shutdown during the pending request for the server PID")


def check_stock_drain(rows, exit_code):
    if exit_code not in (0, 143):
        raise AssertionError("Expected clean exit or SIGTERM after shutdown")
    check_drain(rows, 1)


class StockShutdownEvidenceTests(unittest.TestCase):
    def test_requires_shutdown_to_begin_while_request_is_pending(self):
        names = ["startup", "request_started", "shutdown_started", "request_finished", "shutdown_complete"]
        rows = [{"event": name, "pid": 1} for name in names]
        for code in (0, 143):
            check_stock_drain(rows, code)
        for invalid in (rows[:2] + rows[3:], rows[:2] + [rows[3], rows[2], rows[4]], rows * 2,
                        rows[:-1], [*rows[:-1], dict(rows[-1], pid=2)]):
            with self.subTest(events=invalid), self.assertRaises(AssertionError):
                check_stock_drain(invalid, 0)
        for code in (1, 137):
            with self.subTest(code=code), self.assertRaises(AssertionError):
                check_stock_drain(rows, code)

    def test_observer_uses_only_the_uvicorn_shutdown_message(self):
        with tempfile.TemporaryDirectory() as directory:
            log = Path(directory) / "events.jsonl"
            with patch.dict(os.environ, {"LOCALRAG_LAUNCHER_PROBE_EVENTS": str(log)}):
                fixture = runpy.run_path(str(Path(__file__).with_name("launcher-fixture.py")))
            observer = fixture["ShutdownObserver"]()
            self.addCleanup(observer.close)
            for name, level, message in (("other", logging.INFO, "Shutting down"),
                                         ("uvicorn.error", logging.ERROR, "Shutting down"),
                                         ("uvicorn.error", logging.INFO, "Application shutdown complete.")):
                observer.handle(logging.LogRecord(name, level, __file__, 0, message, (), None))
            self.assertFalse(observer.started.is_set())
            for _ in range(2):
                observer.handle(logging.LogRecord("uvicorn.error", logging.INFO, __file__, 0, "Shutting down", (), None))
            self.assertTrue(observer.started.is_set())
            self.assertEqual([(r["event"], r["pid"]) for r in events(log)], [("shutdown_started", os.getpid())])


class FixtureInterpreterTests(unittest.TestCase):
    def test_child_pid_and_python_environment_belong_to_same_interpreter(self):
        command = "import json, os, sys; print(json.dumps([os.getpid(), sys.executable, sys.prefix]))"
        env = dict(os.environ)
        original_launcher = env.get("__PYVENV_LAUNCHER__")
        with start_python("-I", "-B", "-c", command, env=env, stdout=subprocess.PIPE) as process:
            output, _ = process.communicate(timeout=10)
        self.assertEqual(process.returncode, 0)
        pid, executable, prefix = json.loads(output)
        self.assertEqual(pid, process.pid)
        self.assertEqual(Path(executable), Path(sys.executable))
        self.assertEqual(Path(prefix), Path(sys.prefix))
        self.assertEqual(env.get("__PYVENV_LAUNCHER__"), original_launcher)


@unittest.skipUnless(os.name == "nt" and os.environ.get("LOCALRAG_WINDOWS_LAUNCHER_TEST") == "1", "Opt-in Windows Uvicorn launcher probe")
class WindowsLauncherTests(unittest.TestCase):
    def setUp(self):
        if importlib.util.find_spec("uvicorn") is None:
            self.skipTest("Existing Uvicorn installation required; no dependency install in this test")
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.fixture = Path(self.tmp.name)
        (self.fixture / "main.py").write_bytes((ROOT / "tests/cli/launcher-fixture.py").read_bytes())
        # Match an installed console script: its directory is not app cwd.
        (self.fixture / "launcher-bin").mkdir()
        driver = self.fixture / "launcher-bin/driver.py"
        driver.write_text("import runpy,sys\nsys.argv=['localrag','serve','--port',sys.argv[1]]\nrunpy.run_path(" + repr(str(ROOT / "localrag/cli.py")) + ",run_name='__main__')\n")
        with socket.socket() as reserved:
            reserved.bind(("127.0.0.1", 0))
            self.port = reserved.getsockname()[1]
        self.log = self.fixture / "events.jsonl"
        self.process = start_python("-B", str(driver), str(self.port), cwd=self.fixture,
            env={**os.environ, "LOCALRAG_LAUNCHER_PROBE_EVENTS": str(self.log), "PYTHONDONTWRITEBYTECODE": "1"},
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(self.stop_if_running)
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            if self.process.poll() is not None:
                self.fail("Launcher exited before fixture readiness")
            try:
                self.metadata = self.get("/health/live")
                break
            except OSError:
                time.sleep(0.02)
        else:
            self.fail("Fixture readiness deadline")
        self.assertEqual(self.metadata["pid"], self.process.pid)
        self.assertFalse(self.metadata["ml_loaded"])

    def get(self, path):
        with request.urlopen(f"http://127.0.0.1:{self.port}" + path, timeout=5) as response:
            return json.load(response)

    def stop_if_running(self):
        if self.process.poll() is None:
            self.process.kill()
            self.process.wait(timeout=5)

    def assert_listener_closed(self):
        with self.assertRaises(OSError):
            socket.create_connection(("127.0.0.1", self.port), timeout=1)

    def test_python_sigint_drains_inflight_and_lifespan(self):
        with ThreadPoolExecutor(max_workers=1) as pool:
            pending = pool.submit(self.get, "/hold")
            deadline = time.monotonic() + 5
            while "request_started" not in [row["event"] for row in events(self.log)] and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertIn("request_started", [row["event"] for row in events(self.log)])
            self.get("/signal")
            self.process.wait(timeout=10)
            self.assertEqual(pending.result(timeout=2)["pid"], self.process.pid)
        check_drain(events(self.log), self.process.pid)
        self.assert_listener_closed()
        print(json.dumps({"platform": "Windows", "in_process": True, "python_sigint_drain": True,
                          "uvicorn_version": self.metadata["uvicorn_version"], "os_console_event_tested": False}), flush=True)

    def test_forced_launcher_termination_has_no_server_child_listener(self):
        self.process.terminate()
        self.process.wait(timeout=5)
        self.assert_listener_closed()
        # Windows TerminateProcess is abrupt: graceful ASGI drain is not claimed.
        print(json.dumps({"platform": "Windows", "in_process": True, "forced_termination_listener_closed": True,
                          "graceful_forced_termination": False}), flush=True)


@unittest.skipUnless(os.environ.get("LOCALRAG_STOCK_STOP_TEST") == "1", "Opt-in real stock Compose stop probe")
class StockComposeStopTests(unittest.TestCase):
    def test_stock_command_sigterm_reaches_asgi_and_drains(self):
        with tempfile.TemporaryDirectory() as directory:
            fixture = Path(directory)
            secret = fixture / "keys.json"
            secret.write_text(json.dumps({"keys": [{"id": "fixture", "role": "query",
                "sha256": hashlib.sha256(b"launcher-synthetic-private-token").hexdigest()}]}))
            secret.chmod(0o600)
            corpus = fixture / "corpus"
            corpus.mkdir()
            project = "localrag-launcher-stop-" + uuid.uuid4().hex[:10]
            env = {"LOCALRAG_MODE": "server", "LOCALRAG_KEYS_PATH": str(secret),
                   "LOCALRAG_TEST_SERVER_IMAGE_ID": os.environ.get("LOCALRAG_TEST_SERVER_IMAGE_ID", ""),
                   "LOCALRAG_DOCUMENTS_PATH": str(corpus)}
            probe = ServerProbe(project, "compose-launcher-probe.yml", env)
            run = probe.run

            def call(path):
                code = "import urllib.request; print(urllib.request.urlopen('http://127.0.0.1:7860" + path + "',timeout=10).read().decode())"
                return json.loads(run("docker", "exec", "--user", "10001", container, "python", "-B", "-c", code).stdout)

            def read_events():
                return json.loads(run("docker", "exec", "--user", "10001", container, "python", "-B", "-c",
                    "import json; from pathlib import Path; p=Path('/data/home/launcher-events.jsonl'); print(json.dumps([json.loads(s) for s in p.read_text().splitlines()] if p.exists() else []))").stdout)

            try:
                container = probe.create(["localrag", "serve", "--mode", "server", "--host", "0.0.0.0", "--port", "7860"])
                run("docker", "start", container)
                deadline = time.monotonic() + 15
                while time.monotonic() < deadline:
                    try:
                        metadata = call("/health/live")
                        break
                    except subprocess.CalledProcessError:
                        time.sleep(0.1)
                else:
                    self.fail("Stock launcher fixture readiness failed")
                self.assertEqual(metadata["pid"], 1)
                self.assertEqual(metadata["uid"], 10001)
                self.assertFalse(metadata["ml_loaded"])
                inspected = probe.inspect(container, "running")
                self.assertEqual(inspected["Config"]["StopTimeout"], 360)
                with ThreadPoolExecutor(max_workers=1) as pool:
                    pending = pool.submit(call, "/hold")
                    deadline = time.monotonic() + 5
                    while time.monotonic() < deadline:
                        if "request_started" in [row["event"] for row in read_events()]:
                            break
                        time.sleep(0.02)
                    else:
                        self.fail("In-flight request did not start")
                    # No explicit timeout and no child signal: exercise stock stop.
                    run(*probe.compose, "stop", "localrag")
                    self.assertEqual(pending.result(timeout=5)["pid"], 1)
                inspected = probe.inspect(container, "exited")
                # Read private lifespan evidence from only this project's volume.
                saved = run("docker", "run", "--rm", "--pull", "never", "--network", "none", "--mount",
                    f"type=volume,src={project}_home,dst=/probe-state,readonly", "--entrypoint", "python",
                    inspected["Image"], "-B", "-c", "print(open('/probe-state/launcher-events.jsonl').read())").stdout
                rows = [json.loads(line) for line in saved.splitlines() if line]
                check_stock_drain(rows, inspected["State"]["ExitCode"])
                print(json.dumps({"platform": "Linux Docker", "stock_command": True, "server_pid": 1,
                    "image_id": inspected["Image"], "container_id": container,
                    "uid": 10001, "ml_loaded": False, "stop_timeout": 360,
                    "exit_code": inspected["State"]["ExitCode"], "inflight_drained": True,
                    "events": [row["event"] for row in rows],
                    "asgi_shutdown": True, "container_stopped": True, "uvicorn_version": metadata["uvicorn_version"]}), flush=True)
            finally:
                # Bound cleanup of this disposable project even if startup or stop fails.
                probe.down()


if __name__ == "__main__":
    unittest.main()
