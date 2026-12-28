"""Real nonroot runtime/index lifecycle with local BoW embeddings, no LLM.

The tiny HTTP inventory is a fixture, not Ollama/model acceptance. No backend
functions are replaced; real main:app, auth, FAISS persistence/jobs are used.
"""
from contextlib import ExitStack, contextmanager
import hashlib
import json
import os
from pathlib import Path
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib import error, request


class Inventory(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(b'{"models":[{"name":"fixture:tiny"}]}')

    def log_message(self, *args):
        pass


def private_metadata(info, *, directory=False):
    assert (stat.S_ISDIR if directory else stat.S_ISREG)(info.st_mode)
    assert info.st_uid == info.st_gid == 10001
    mode = stat.S_IMODE(info.st_mode)
    assert mode == (0o700 if directory else 0o600)
    return {"uid": info.st_uid, "gid": info.st_gid, "mode": f"{mode:04o}"}


def application_inputs(root):
    """Hash the files this account can actually read, without importing the app."""
    def unreadable(error):
        raise error

    paths = [root / "main.py", root / "VERSION"]
    for package in ("app", "web", "localrag"):
        folder = root / package
        assert stat.S_ISDIR(folder.lstat().st_mode)
        for directory, dirs, files in os.walk(folder, onerror=unreadable):
            dirs[:] = [d for d in dirs if d not in {"__pycache__", "vectorstore", "hf_cache"}]
            for name in files:
                path = Path(directory) / name
                # Include any legacy module or nested app Dockerfile in the
                # observed set. Neither belongs in the candidate inventory.
                if (path.suffix == ".py" or path == root / "app/Dockerfile"
                        or path.relative_to(folder).parts[0] in {"locales", "templates", "static"}):
                    paths.append(path)
    hashes = {}
    for path in paths:
        assert stat.S_ISREG(path.lstat().st_mode)
        hashes[path.relative_to(root).as_posix()] = hashlib.sha256(path.read_bytes()).hexdigest()
    return hashes


def check_mounts(mountinfo):
    # Check the kernel's view, including the actual mount holding the staged key.
    mounts = {}
    for line in mountinfo.splitlines():
        details, _, fs = line.partition(" - ")
        fields = details.split()
        if fields[4] in ("/run/localrag", "/run/secrets/localrag_api_keys", "/data/documents"):
            assert fields[4] not in mounts
            mounts[fields[4]] = (fs.split()[0], set(fields[5].split(",")))
    kind, flags = mounts["/run/localrag"]
    assert kind == "tmpfs" and {"rw", "nodev", "nosuid", "noexec"} <= flags
    assert "ro" in mounts["/run/secrets/localrag_api_keys"][1]
    assert "ro" in mounts["/data/documents"][1]


def request_checks(run_id, phase, stage):
    prefix = f"{run_id}-{phase}-{stage}"
    return {prefix + "-live": ("GET", "/health/live", 200),
            prefix + "-invalid": ("POST", "/api/v1/query", 422)}


def verify_log_events(streams, expected, private):
    missing = set(expected)
    for stream in streams:
        for line in stream:
            if any(value in line for value in private):
                raise AssertionError("Private fixture value in log")
            # File logging can prefix the JSON with time and severity.
            _, brace, body = line.partition("{")
            if not brace:
                continue
            try:
                event = json.loads(brace + body)
            except ValueError:
                continue
            if not isinstance(event, dict) or event.get("event_name") != "http_request_completed":
                continue
            request_id = event.get("correlation_id")
            if request_id not in expected:
                continue
            assert request_id in missing, "Duplicate HTTP event"
            assert event.get("event_domain") == "http"
            method, route, status = expected[request_id]
            assert (event.get("http_method"), event.get("http_route"), event.get("http_status_code")) == (
                method, route, status)
            assert event.get("event_outcome") == ("success" if status == 200 else "validation_error")
            missing.remove(request_id)
    assert not missing, "Missing HTTP events"
    return len(expected)


def expected_events(run_id, phase, stage):
    expected = {}
    for cycle in ("first", "recreated", "restored"):
        for step in ("start", "restart"):
            expected.update(request_checks(run_id, cycle, step))
            if (cycle, step) == (phase, stage):
                return expected
    raise ValueError("Invalid probe stage")


def check_logs(run_id, phase, stage, logs=Path("/data/logs")):
    expected = expected_events(run_id, phase, stage)
    files = {}
    with ExitStack() as stack:
        streams = []
        for name in ("app.log", "localrag.log"):
            path = logs / name
            if path.is_symlink():
                raise AssertionError("Unexpected symlink in log volume")
            if path.exists():
                files[name] = private_metadata(path.lstat())
                streams.append(stack.enter_context(path.open(encoding="utf-8")))
        count = verify_log_events(streams, expected, PRIVATE_VALUES)
        with (logs / "runtime-stdout.log").open(encoding="utf-8", errors="replace") as output:
            for line in output:
                if any(value in line for value in PRIVATE_VALUES):
                    raise AssertionError("Private fixture value in process output")
    return {"files": files, "events": count}


PRIVATE_QUESTION = "PRIVATE_INVALID_QUESTION"
PRIVATE_PROMPT = "PRIVATE_NONROOT_ROLE_INSTRUCTION"
PRIVATE_WEB_STATE = "PRIVATE_WEB_PREFERENCE"
WEB_STATE_FIXTURE = json.dumps({"docs_path_display": "/data/" + PRIVATE_WEB_STATE,
                                "embedding_model": "web-only", "prepared_embedding_models": ["web-only"]}).encode()
PRIVATE_VALUES = (PRIVATE_QUESTION, PRIVATE_PROMPT, PRIVATE_WEB_STATE,
                  "query-fixture-token-", "admin-fixture-token-") + tuple(
    hashlib.sha256(f"{role}-fixture-token-{version:016d}".encode()).hexdigest()
    for role, version in (("query", 1), ("admin", 2), ("query", 3), ("admin", 4),
                          ("query", 5), ("admin", 6))
)


@contextmanager
def temporary_secret(directory, mode):
    # Never chmod the staged credential. Use distinct test keys in the private tmpfs.
    records = [{"id": role, "role": role, "sha256": hashlib.sha256(
        f"{role}-fixture-token-{version:016d}".encode()).hexdigest()}
        for role, version in (("query", 5), ("admin", 6))]
    with tempfile.TemporaryDirectory(dir=directory) as folder:
        path = Path(folder) / "fixture.json"
        private_metadata(path.parent.lstat(), directory=True)
        with path.open("x", encoding="utf-8") as file:
            json.dump({"keys": records}, file)
        path.chmod(mode)
        info = path.lstat()
        assert stat.S_ISREG(info.st_mode) and info.st_uid == info.st_gid == 10001
        assert stat.S_IMODE(info.st_mode) == mode
        yield path, {"uid": info.st_uid, "gid": info.st_gid, "mode": f"{stat.S_IMODE(info.st_mode):04o}"}


def check_process(pid):
    lines = Path(f"/proc/{pid}/status").read_text().splitlines()
    for label in ("Uid:", "Gid:"):
        assert next(line for line in lines if line.startswith(label)).split()[1:] == ["10001"] * 4
    assert int(next(line for line in lines if line.startswith("CapEff:")).split()[1], 16) == 0
    assert next(line for line in lines if line.startswith("NoNewPrivs:")).split()[1] == "1"


def rejected_secret_modes(directory, env):
    results = []
    for mode in (0o444, 0o644, 0o620, 0o602, 0o000):
        with temporary_secret(directory, mode) as (path, metadata):
            readable = os.access(path, os.R_OK)
            assert readable == (mode != 0)
            # Direct startup as the service UID, in the network-isolated test image.
            response = subprocess.run(
                [sys.executable, "-B", "main.py"],
                env={**env, "LOCALRAG_API_KEYS_FILE": str(path), "LOCALRAG_SKIP_STARTUP": "1",
                     "SKIP_INDEX_BOOTSTRAP": "1", "PORT": "0", "LOCALRAG_HOST": "127.0.0.1"},
                capture_output=True, timeout=20,
            )
            if (response.returncode != 1 or response.stdout or response.stderr.splitlines() !=
                    [b"LocalRAG startup failed. Invalid or inaccessible API key secret file."]):
                raise AssertionError("Unexpected secret rejection diagnostic or exit")
            results.append({**metadata, "readable": readable, "exit": response.returncode})
    return results


def create_fixture_profile(link, profile):
    assert link.is_symlink() and link.resolve() == profile
    # Exclusive creation must address the missing target, not the existing link.
    with profile.open("x", encoding="utf-8") as file:
        json.dump({"custom_roles": [{"id": "custom-nonroot", "name": "Nonroot persistence",
                   "prompt": PRIVATE_PROMPT, "answer_language": "en", "default_model": "fixture:tiny",
                   "default_style": "balanced"}]}, file)
    return hashlib.sha256(profile.read_bytes()).hexdigest()


def check_profile(link, profile, expected_digest, role_data):
    assert link.is_symlink() and link.resolve(strict=True) == profile
    metadata = private_metadata(profile.lstat())
    assert hashlib.sha256(profile.read_bytes()).hexdigest() == expected_digest
    custom = [row for row in role_data["roles"] if row["id"] == "custom-nonroot"]
    assert custom == [{"id": "custom-nonroot", "name": "Nonroot persistence", "custom": True}]
    assert PRIVATE_PROMPT not in json.dumps(role_data)
    return metadata


def check_web_state(index, phase):
    path = index / "app_state.json"
    if phase == "restored":
        try:
            path.lstat()
        except FileNotFoundError:
            return "absent"
        raise AssertionError("Unexpected Web preferences in restored volume")
    assert phase in {"first", "recreated"}
    private_metadata(path.lstat())
    assert path.read_bytes() == WEB_STATE_FIXTURE, "Server changed Web preferences"
    return "preserved"


def fixture_paths(index, roles):
    # Fixed paths only. Copy the commit marker last, never keys or caches.
    return (index / "index.faiss", index / "index.pkl",
            roles / "server_profile.json", index / "index.meta.json")


def read_fixture(index, roles, corpus):
    # This fixture is tiny. Verify all bytes before writing anything to a new volume.
    for directory in {index, roles}:
        private_metadata(directory.lstat(), directory=True)
    files = {}
    for path in fixture_paths(index, roles):
        private_metadata(path.lstat())
        files[path.name] = path.read_bytes()
        assert files[path.name]
    documents = list(corpus.iterdir())
    assert len(documents) == 1 and documents[0].suffix == ".txt"
    document = documents[0]
    assert stat.S_ISREG(document.lstat().st_mode)
    digests = {name: hashlib.sha256(data).hexdigest() for name, data in files.items()}
    digests[document.name] = hashlib.sha256(document.read_bytes()).hexdigest()
    revision = json.loads(files["index.meta.json"])["index_revision"]
    assert isinstance(revision, str) and revision
    return files, {"revision": revision,
                   "sha256": hashlib.sha256(json.dumps(digests, sort_keys=True).encode()).hexdigest()}


def write_fixture(index, roles, files):
    for path in fixture_paths(index, roles):
        with path.open("xb") as stream:
            stream.write(files[path.name])
        private_metadata(path.lstat())


def save_fixture(index, roles, corpus, backup, revision):
    files, snapshot = read_fixture(index, roles, corpus)
    assert snapshot["revision"] == revision
    backup.mkdir(mode=0o700)
    write_fixture(backup, backup, files)
    assert read_fixture(backup, backup, corpus)[1] == snapshot
    return snapshot


def restore_fixture(index, roles, corpus, backup, snapshot):
    for directory in (index, roles):
        private_metadata(directory.lstat(), directory=True)
        assert not any(directory.iterdir()), "Restore requires empty fixture volumes"
    files, actual = read_fixture(backup, backup, corpus)
    assert actual == snapshot, "Inconsistent fixture backup or corpus"
    write_fixture(index, roles, files)
    assert read_fixture(index, roles, corpus)[1] == snapshot


def check_loaded(index, revision):
    assert index["ready"] and index["status"] == "ready_loaded" and not index["needs_reindex"]
    assert index["index_revision"] == revision and index["indexed_file_count"] == 1


def stop_service(process, output):
    """Require a graceful stop of this launch before restart or backup."""
    if process.poll() is not None:
        raise AssertionError("Service exited before the stop request")
    # All three containers append to the same log. A previous successful
    # shutdown, even with a recycled PID, must not qualify this process.
    offset = output.stat().st_size
    process.terminate()
    try:
        code = process.wait(timeout=30)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait(timeout=5)
        raise AssertionError("Service required forced cleanup") from None
    # Uvicorn can re-raise SIGTERM after completing application shutdown.
    if code not in (0, -signal.SIGTERM) or Path(f"/proc/{process.pid}").exists():
        raise AssertionError("Unexpected service exit")

    # Uvicorn 0.41.0, single worker, default non-TTY logging. Do not copy
    # process output into diagnostics. Other INFO lines can include access logs.
    sequence = []
    with output.open("rb") as stream:
        stream.seek(offset)
        for line in stream:
            if line.startswith((b"ERROR:", b"CRITICAL:")):
                raise AssertionError("Service reported a shutdown error")
            if line.startswith(b"INFO:"):
                message = line[5:].strip()
                if message.startswith((b"Shutting down", b"Waiting for application shutdown",
                                       b"Application shutdown", b"ASGI 'lifespan'", b"Finished server process")):
                    sequence.append(message)
    if sequence != [b"Shutting down", b"Waiting for application shutdown.",
                    b"Application shutdown complete.", f"Finished server process [{process.pid}]".encode()]:
        raise AssertionError("Missing or invalid shutdown sequence for this service PID")
    return {"pid": process.pid, "method": "SIGTERM", "exit_code": code, "application_shutdown": "complete"}


def run(phase, run_id):
    if not __debug__:
        raise RuntimeError("Probe requires assertions")
    assert phase in {"first", "recreated", "restored"}
    assert not Path("/backend").exists() and "/backend" not in sys.path
    assert Path.cwd() == Path("/app")
    assert os.getuid() == os.geteuid() == os.getgid() == os.getegid() == 10001
    assert os.getgroups() == []
    check_process(os.getpid())
    application = application_inputs(Path("/app"))
    try:
        os.setuid(0)
        raise AssertionError("Service regained root")
    except PermissionError:
        pass
    secret = Path(os.environ["LOCALRAG_API_KEYS_FILE"])
    assert secret.parent == Path("/run/localrag")
    check_mounts(Path("/proc/self/mountinfo").read_text())
    private_metadata(secret.parent.lstat(), directory=True)
    assert not secret.is_symlink()
    with secret.open("rb") as stream:
        staged = private_metadata(os.fstat(stream.fileno()))
        staged["readable"] = stream.readable()
    corpus = Path(os.environ["LOCALRAG_DOCS_ROOT"])
    assert corpus == Path("/data/documents")
    with (corpus / "contract.txt").open("rb") as stream:
        corpus_readonly = bool(os.fstatvfs(stream.fileno()).f_flag & os.ST_RDONLY)
        assert corpus_readonly and stream.read(1)
    try:
        with Path("/run/secrets/localrag_api_keys").open("rb"):
            pass
        raise AssertionError("Service could read root-only provider secret")
    except PermissionError:
        pass
    for name in ("vectorstore", "hf_cache", "profile", "logs", "home"):
        path = Path("/data") / name
        private_metadata(path.lstat(), directory=True)
        if name not in ("vectorstore", "profile"):
            (path / "nonroot-owned-marker").touch()
    model = Path("/data/hf_cache/nonroot-bow")
    store = Path("/data/vectorstore")
    profile = Path("/data/profile/server_profile.json")
    link = Path("/app/server_profile.json")
    state = Path("/data/home/nonroot-state.json")
    backup = state.parent / "nonroot-backup"
    if phase == "first":
        with (store / "app_state.json").open("xb") as stream:
            stream.write(WEB_STATE_FIXTURE)
        profile_digest = create_fixture_profile(link, profile)
        subprocess.run([sys.executable, "-c", "from sentence_transformers import SentenceTransformer, models; "
                        "SentenceTransformer(modules=[models.BoW(vocab=['cedar','vault','contract','fixture'])], device='cpu').save('/data/hf_cache/nonroot-bow')"], check=True,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    else:
        assert model.is_dir() and state.is_file()
        private_metadata(state.lstat())
        previous = json.loads(state.read_text())
        profile_digest = previous["profile_sha256"]
        if phase == "restored":
            restore_fixture(store, profile.parent, corpus, backup, previous["snapshot"])
        else:
            assert read_fixture(store, profile.parent, corpus)[1] == previous["snapshot"]

    web_state = [check_web_state(store, phase)]
    inventory = ThreadingHTTPServer(("127.0.0.1", 0), Inventory)
    threading.Thread(target=inventory.serve_forever, daemon=True).start()
    with socket.socket() as probe_socket:
        probe_socket.bind(("127.0.0.1", 0))
        port = probe_socket.getsockname()[1]
    env = os.environ.copy()
    env.update({"EMBED_MODEL": str(model),
                "OLLAMA_BASE_URL": f"http://127.0.0.1:{inventory.server_port}", "SKIP_INDEX_BOOTSTRAP": "0",
                "LOCALRAG_SKIP_STARTUP": "0", "HF_HUB_OFFLINE": "1", "TRANSFORMERS_OFFLINE": "1"})
    version = "0000000000000001" if phase == "first" else "0000000000000003"
    query_key = "query-fixture-token-" + version
    admin_key = "admin-fixture-token-" + ("0000000000000002" if phase == "first" else "0000000000000004")
    admission = []
    shutdown = []
    rejected = []

    def call(method, path, key=None, data=None, *, request_id=None):
        headers = {"Content-Type": "application/json"}
        if request_id:
            headers["X-Request-ID"] = request_id
        if key:
            headers["Authorization"] = "Bearer " + key
        req = request.Request(f"http://127.0.0.1:{port}" + path, headers=headers, method=method,
                              data=None if data is None else json.dumps(data).encode())
        try:
            with request.urlopen(req, timeout=10) as response:
                if request_id:
                    assert response.headers["X-Request-ID"] == request_id
                return response.status, json.load(response)
        except error.HTTPError as exc:
            with exc:
                if request_id:
                    assert exc.headers["X-Request-ID"] == request_id
                return exc.code, json.load(exc)

    def wait_ready():
        deadline = time.monotonic() + 90
        while time.monotonic() < deadline:
            if process.poll() is not None:
                raise AssertionError("Runtime exited before readiness; inspect private probe log")
            try:
                if call("GET", "/health/ready")[0] == 200:
                    return
            except OSError:
                pass
            time.sleep(0.2)
        raise AssertionError("Runtime readiness deadline exceeded")

    process = None

    def start(stage, key_file, file_info):
        nonlocal process
        process = subprocess.Popen(["localrag", "serve", "--mode", os.environ["LOCALRAG_MODE"], "--host", "127.0.0.1", "--port", str(port)],
                                   env={**env, "LOCALRAG_API_KEYS_FILE": str(key_file)}, stdout=log, stderr=log)
        wait_ready()
        check_process(process.pid)
        anonymous = call("GET", "/api/v1/index")[0]
        assert anonymous == 401
        authorized, role_data = call("GET", "/api/v1/roles", query_key)
        assert authorized == 200
        metadata = check_profile(link, profile, profile_digest, role_data)
        live = None
        for request_id, (method, path, expected) in request_checks(run_id, phase, stage).items():
            if method == "GET":
                live = call(method, path, request_id=request_id)[0]
                assert live == expected
            else:
                body = {"question": PRIVATE_QUESTION, "top_k": 0}
                status, response = call(method, path, query_key, body, request_id=request_id)
                assert status == expected and response["error"]["code"] == "validation_error"
                assert not any(value in json.dumps(response) for value in PRIVATE_VALUES)
        assert live == 200
        admission.append({**file_info, "pid": process.pid, "live": live,
                          "anonymous": anonymous, "roles": authorized})
        return metadata

    output = Path("/data/logs/runtime-stdout.log")
    with output.open("ab") as log, ExitStack() as credentials:
        try:
            if phase == "first":
                rejected = rejected_secret_modes(secret.parent, env)
            profile_metadata = start("start", secret, staged)
            assert call("GET", "/api/v1/admin/config", query_key)[0] == 403
            assert call("GET", "/api/v1/index", query_key)[0] == 200
            config_status, config = call("GET", "/api/v1/admin/config", admin_key)
            assert config_status == 200 and config["mode"] == os.environ["LOCALRAG_MODE"]
            assert config["default_model"] == "fixture:tiny" and config["allowed_models"] == ["fixture:tiny"]
            assert config["ui_enabled"] is (phase == "first")
            assert config["max_body_bytes"] == 4096 and config["max_question_chars"] == 250 and config["max_top_k"] == 3
            assert call("POST", "/api/v1/query", query_key, {"question": "x" * 4096})[0] == 413
            assert call("POST", "/api/v1/query", query_key, {"question": "x" * 251})[0] == 422
            assert call("POST", "/api/v1/query", query_key, {"question": "fixture", "top_k": 4})[0] == 422
            children = Path(f"/proc/{process.pid}/task/{process.pid}/children").read_text().split()
            assert children == []
            assert b"uvicorn" in Path(f"/proc/{process.pid}/cmdline").read_bytes().split(b"\0")
            index = call("GET", "/api/v1/index", query_key)[1]
            assert index["ready"] and index["indexed_file_count"] == 1
            if phase == "first":
                code, job = call("POST", "/api/v1/index/rebuild", admin_key, {})
                assert code == 202
                deadline = time.monotonic() + 30
                while time.monotonic() < deadline:
                    current = call("GET", "/api/v1/jobs/" + job["job_id"], admin_key)[1]
                    if current["status"] in {"succeeded", "failed"}:
                        assert current["status"] == "succeeded"
                        break
                    time.sleep(0.1)
                else:
                    raise AssertionError("Reindex job did not complete")
                revision = call("GET", "/api/v1/index", query_key)[1]["index_revision"]
                assert revision != index["index_revision"]
                models = ["fixture:tiny", "fixture:transient"]
                status, patched = call("PATCH", "/api/v1/admin/config", admin_key, {"allowed_models": models})
                assert status == 200 and patched["allowed_models"] == models
                assert call("GET", "/api/v1/admin/config", admin_key)[1]["allowed_models"] == models
                previous = {"revision": revision, "profile_sha256": profile_digest, "job_id": job["job_id"]}
            else:
                check_loaded(index, previous["revision"])
                assert call("GET", "/api/v1/index", "query-fixture-token-0000000000000001")[0] == 401
                assert call("GET", "/api/v1/admin/config", "admin-fixture-token-0000000000000002")[0] == 401
                assert call("GET", "/api/v1/index", "query-fixture-token-0000000000000005")[0] == 401
                assert call("GET", "/api/v1/admin/config", "admin-fixture-token-0000000000000006")[0] == 401
                assert call("GET", "/api/v1/jobs/" + previous["job_id"], admin_key)[0] == 404
            previous_pid = process.pid
            shutdown.append(stop_service(process, output))
            web_state.append(check_web_state(store, phase))
            check_logs(run_id, phase, "start")
            restart_file, restart_info = secret, staged
            if phase == "first":
                restart_file, restart_info = credentials.enter_context(temporary_secret(secret.parent, 0o440))
                with restart_file.open("rb") as stream:
                    restart_info["readable"] = stream.readable()
                old_query, old_admin = query_key, admin_key
                query_key = "query-fixture-token-0000000000000005"
                admin_key = "admin-fixture-token-0000000000000006"
            restarted_profile = start("restart", restart_file, restart_info)
            if phase == "first":
                assert call("GET", "/api/v1/index", old_query)[0] == 401
                assert call("GET", "/api/v1/admin/config", old_admin)[0] == 401
                private_metadata(secret.lstat())
                assert call("GET", "/api/v1/admin/config", query_key)[0] == 403
            assert restarted_profile == profile_metadata
            assert process.pid != previous_pid
            assert call("GET", "/api/v1/admin/config", admin_key)[1]["allowed_models"] == ["fixture:tiny"]
            check_loaded(call("GET", "/api/v1/index", query_key)[1], previous["revision"])
            status, missing = call("GET", "/api/v1/jobs/" + previous["job_id"], admin_key)
            assert status == 404 and missing["error"]["code"] == "not_found"
            shutdown.append(stop_service(process, output))
            web_state.append(check_web_state(store, phase))
        finally:
            try:
                if process is not None and process.poll() is None:
                    stop_service(process, output)
            finally:
                inventory.shutdown()
    if phase == "first":
        previous["snapshot"] = save_fixture(store, profile.parent, corpus, backup, previous["revision"])
        with state.open("x") as stream:
            json.dump(previous, stream)
    else:
        assert read_fixture(store, profile.parent, corpus)[1] == previous["snapshot"]
    memory_limit = Path("/sys/fs/cgroup/memory.max").read_text().strip()
    print(json.dumps({"phase": phase, "service_uid": os.geteuid(), "service_gid": os.getegid(), "caps": 0,
                      "application_inputs": application,
                      "snapshot": previous["snapshot"], "restored": phase == "restored",
                      "web_state": web_state,
                      "mode": config["mode"], "job_lost_on_restart": True,
                      "admission": admission, "shutdown": shutdown, "rejected": rejected,
                      "source_private": True, "staged_mode": staged["mode"], "staged": staged,
                      "state_owned": True, "corpus_readonly": corpus_readonly, "logs": check_logs(run_id, phase, "restart"),
                      "profile": profile_metadata, "profile_sha256": profile_digest,
                      "readiness": True, "restart": True, "persistence": True, "rotation": phase == "recreated",
                      "reindex": phase == "first", "real_llm": False,
                      "memory_peak_bytes": int(Path('/sys/fs/cgroup/memory.peak').read_text()),
                      "memory_limit_bytes": None if memory_limit == "max" else int(memory_limit),
                      "cpu_max": Path('/sys/fs/cgroup/cpu.max').read_text().strip()}))


if __name__ == "__main__":
    if sys.argv[1] == "rejected":
        # A bad state volume must fail in the entrypoint, before any probe code.
        raise SystemExit("UNEXPECTED_START")
    run(sys.argv[1], sys.argv[2])
