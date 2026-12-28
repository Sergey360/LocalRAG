"""Subprocess ownership and disposable files for actual HTTP acceptance."""
import hashlib
import json
import os
from pathlib import Path
import secrets
import signal
import socket
import subprocess
import time

import requests


class ContractClient:
    """Keep the per-test HTTP record separate from credentials and raw URLs."""

    model = "fixture/qa-model:latest"
    question = "Where must the fixture operator store backups?"

    def __init__(self, url, keys, log=None):
        self.url = url
        self.keys = keys
        self.log = log
        self.exchanges = []
        self._private = [value for value in keys.values() if isinstance(value, str) and value]
        self._digests = [hashlib.sha256(key.encode()).hexdigest() for key in self._private]

    def _check_private(self, fields):
        if (any(secret in field for secret in self._private for field in fields)
                or any(digest in field.lower() for digest in self._digests for field in fields)):
            raise AssertionError("Response or log disclosed a fixture credential")

    def _check_log(self, offset, request_id, method, status):
        # The HTTP middleware logs before sending the response. A concurrent
        # inventory or job event is not evidence that the request completed.
        with self.log.open("rb") as stream:
            # A concurrent event can straddle the offset. Scan all new bytes
            # for credentials, but only parse records that started after it.
            stream.seek(max(0, offset - 1))
            partial = offset > 0 and stream.read(1) != b"\n"
            data = stream.read()
        self._check_private([data.decode("utf-8", errors="replace")])
        if partial:
            data = data.partition(b"\n")[2]
        matches = []
        for line in data.splitlines(keepends=True):
            if not line.endswith(b"\n"):
                continue
            try:
                row = json.loads(line)
            except ValueError:
                raise AssertionError("Invalid structured log entry") from None
            if not isinstance(row, dict):
                raise AssertionError("Invalid structured log entry")
            if row.get("event_domain") == "http" and row.get("correlation_id") == request_id:
                matches.append(row)
        if (len(matches) != 1 or matches[0].get("event_name") != "http_request_completed"
                or matches[0].get("http_method") != method or type(matches[0].get("http_status_code")) is not int
                or matches[0]["http_status_code"] != status):
            raise AssertionError("Expected one new HTTP completion matching the response")
        return matches[0]

    def request(self, method, path, *, role="query", key_transport="bearer", probe=None, **kwargs):
        if probe is not None and not self.log:
            raise AssertionError("A load probe requires the managed server log")
        request_id = "contract-" + secrets.token_hex(16)
        headers = kwargs.pop("headers", {}).copy()
        if any(name.lower() == "x-request-id" for name in headers):
            raise AssertionError("The contract client assigns a fresh ID to each request")
        headers["X-Request-ID"] = request_id
        if role is not None:
            if key_transport == "bearer":
                headers["Authorization"] = "Bearer " + self.keys[role]
            elif key_transport == "query":
                kwargs["params"] = {"api_key": self.keys[role]}
            elif key_transport == "cookie":
                kwargs["cookies"] = {"api_key": self.keys[role]}
            else:
                raise AssertionError("Unsupported fixture credential transport")
        offset = self.log.stat().st_size if self.log else None
        with requests.Session() as session:
            session.trust_env = False
            start = time.perf_counter_ns()
            response = session.request(method, self.url + path, headers=headers,
                                       timeout=kwargs.pop("timeout", 5), allow_redirects=False, **kwargs)
            elapsed = time.perf_counter_ns() - start
        self._check_private([response.text, *response.headers.values()])
        if response.headers.get("X-Request-ID") != request_id:
            raise AssertionError("Response does not identify this HTTP request")
        exchange = {"method": method, "request_id": request_id, "status": response.status_code}
        event = self._check_log(offset, request_id, method, response.status_code) if self.log else None
        if probe is not None:
            # Only fixed scenario labels and numeric measurements enter JUnit.
            route = "/api/v1/admin/models/{model:path}" if method == "DELETE" else path
            if event.get("http_route") != route:
                raise AssertionError("Unexpected route for load probe")
            exchange.update(probe=probe, client_elapsed_ns=elapsed)
            for name in ("duration_ms", "queue_wait_ns", "corpus_filter_ns", "retrieval_ns"):
                if name == "duration_ms" or name in event:
                    value = event.get(name)
                    if type(value) is not int or value < 0:
                        raise AssertionError("Invalid load probe timing")
                    exchange[name] = value
        self.exchanges.append(exchange)
        return response


class CandidateProcess:
    def __init__(self, state):
        self.state = Path(state)
        self.state.mkdir(parents=True, exist_ok=True)
        self.keys = {role: secrets.token_urlsafe(32) for role in ("query", "admin")}
        self.corpus = self.state / "corpus"
        (self.corpus / "contracts").mkdir(parents=True)
        (self.corpus / "contracts/evidence.txt").write_text(
            "Fixture backup policy\nThe fixture operator stores backups in the Cedar vault.\nRecovery checks run each Friday.",
            encoding="utf-8",
        )
        self.secret = self.state / "server-keys.json"
        self.write_secret()
        self.client_secret = self.state / "client-keys.json"
        self.client_secret.write_text(json.dumps(self.keys), encoding="utf-8")
        self.client_secret.chmod(0o600)
        (self.state / "inventory.json").write_text(json.dumps(["fixture/qa-model:latest", "fixture/second:latest"]), encoding="utf-8")
        # S07 needs a visible choice with private fields to distinguish a
        # correctly filtered profile from a page that never loads it.
        profile = {"qa_sentinel": "fixture-profile-persist", "custom_roles": [{
            "id": "custom-auditor", "name": "Fixture auditor",
            "prompt": "fixture-private-instruction", "description": "fixture-private-description",
        }]}
        (self.state / "profile.json").write_text(json.dumps(profile), encoding="utf-8")
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            self.port = probe.getsockname()[1]
        self.url = f"http://127.0.0.1:{self.port}"
        self.process = None
        self.log = None
        self.log_paths = []
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("LOCALRAG_")}
        self.env.update({
            "LOCALRAG_MODE": "server", "LOCALRAG_API_KEYS_FILE": str(self.secret),
            "LOCALRAG_DOCS_ROOT": str(self.corpus), "DOCS_PATH": str(self.corpus),
            "PDF_PATH": str(self.corpus), "HOST_DOCS_PATH": str(self.corpus),
            "INDEX_PATH": str(self.state / "index"), "HF_HOME": str(self.state / "hf-cache"),
            "LLM_MODEL": "fixture/qa-model:latest", "LOCALRAG_ALLOWED_MODELS": "fixture/qa-model:latest,fixture/second:latest",
            "SKIP_INDEX_BOOTSTRAP": "0", "LOCALRAG_SKIP_STARTUP": "0", "HF_HUB_OFFLINE": "1",
            "OLLAMA_BASE_URL": "http://127.0.0.1:9", "PYTHONIOENCODING": "utf-8",
            "LOCALRAG_MAX_QUEUE_SIZE": "1", "LOCALRAG_QUERY_TIMEOUT_SECONDS": "2",
            "GRADIO_ANALYTICS_ENABLED": "False",
        })

    def write_secret(self):
        self.secret.write_text(json.dumps({"keys": [
            {"id": "qa-credential-" + role, "role": role, "sha256": hashlib.sha256(key.encode()).hexdigest()}
            for role, key in self.keys.items()
        ]}), encoding="utf-8")
        self.secret.chmod(0o600)

    def start(self, ready=True):
        from fixture_python import start_python

        if self.process is not None:
            raise AssertionError("Previous candidate shutdown has not completed")
        self.marker("stop-server", False)
        events = self.state / "events.jsonl"
        self.event_offset = events.stat().st_size if events.exists() else 0
        path = self.state / f"server-{len(self.log_paths)}.txt"
        self.log_paths.append(path)
        self.log = path.open("w", encoding="utf-8")
        self.process = start_python(
            str(Path(__file__).with_name("fixture_server.py")),
            "--state", str(self.state), "--port", str(self.port),
            env=self.env, stdout=self.log, stderr=subprocess.STDOUT,
        )
        self.wait(lambda: self.http("GET", "/health/ready" if ready else "/health/live", role=None).status_code == 200, timeout=60)

    def http(self, method, path, role="query", *, request_id=None, **kwargs):
        headers = {"X-Request-ID": request_id if request_id is not None else "lifecycle-" + secrets.token_hex(16)}
        if role:
            headers["Authorization"] = "Bearer " + self.keys[role]
        with requests.Session() as session:
            session.trust_env = False
            response = session.request(method, self.url + path, headers=headers, allow_redirects=False,
                                       timeout=kwargs.pop("timeout", 5), **kwargs)
        # A caller may deliberately provide an ID that the server must replace.
        if request_id is None and response.headers.get("X-Request-ID") != headers["X-Request-ID"]:
            raise AssertionError("Response does not identify this lifecycle request")
        return response

    def wait(self, predicate, timeout=10):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            process = self.process
            if process is not None and process.poll() is not None:
                raise AssertionError("Candidate process exited; inspect disposable log")
            try:
                if predicate():
                    return
            except requests.RequestException:
                pass
            time.sleep(0.03)
        raise AssertionError("Candidate condition deadline; inspect disposable logs")

    def read_events(self, offset=0):
        path = self.state / "events.jsonl"
        if not path.exists():
            return []
        with path.open("rb") as stream:
            stream.seek(offset)
            # A concurrent append can leave one unfinished line.
            return [json.loads(line) for line in stream if line.endswith(b"\n")]

    def events(self, name):
        return sum(row["event"] == name for row in self.read_events())

    def marker(self, name, enabled=True):
        path = self.state / name
        if enabled:
            path.touch()
        else:
            path.unlink(missing_ok=True)

    def stop(self, *, release_holds=True):
        if release_holds:
            for path in self.state.glob("hold-*"):
                path.unlink(missing_ok=True)
        process = self.process
        try:
            if process is None:
                return
            if process.poll() is not None:
                self.process = None
                raise AssertionError("Candidate exited before shutdown was requested")
            if os.name == "nt":
                self.marker("stop-server")
            else:
                process.terminate()
            try:
                code = process.wait(timeout=20)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)
                self.process = None
                raise AssertionError("Candidate shutdown timed out and required forced cleanup") from None
            self.process = None
            # Uvicorn can re-raise SIGTERM after completing ASGI shutdown.
            if code != 0 and not (os.name == "posix" and code == -signal.SIGTERM):
                raise AssertionError(f"Unexpected candidate shutdown exit code {code}")
            events = [row["event"] for row in self.read_events(self.event_offset)
                      if row["pid"] == process.pid and row["event"].startswith("shutdown_")]
            if events != ["shutdown_started", "shutdown_complete"]:
                raise AssertionError("Missing or invalid ASGI shutdown sequence for this process")
            return {"pid": process.pid, "exit_code": code, "method": "marker" if os.name == "nt" else "SIGTERM"}
        finally:
            if self.log:
                self.log.close()

    def restart(self, ready=True):
        stopped = self.stop()
        if not stopped:
            raise AssertionError("Cannot verify restart without a previous shutdown")
        self.start(ready=ready)
        return stopped
