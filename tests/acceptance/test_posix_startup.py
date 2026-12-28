"""Configuration rejection in fresh interpreters and POSIX file admission."""
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

import pytest


ROOT = Path(__file__).resolve().parents[2]
SECRET_ERROR = "Invalid or inaccessible API key secret file."
MODEL_ERROR = "Invalid model name in the default or allowed models."
AUTH_ERROR = "Server modes require authentication."

# Fail even if a future regression catches the exception and continues.
GUARD = """
import os, runpy, sys

def guard(event, args):
    if event == 'import' and args[0].split('.')[0] in {
        'app', 'torch', 'sentence_transformers', 'transformers', 'langchain_community', 'faiss'
    }:
        os._exit(90)
    if event in ('socket.bind', 'socket.connect'):
        os._exit(91)

sys.addaudithook(guard)
"""


def check_rejection(secret, reason, *, asgi=False, mode="server", **settings):
    env = {k: v for k, v in os.environ.items() if not k.startswith("LOCALRAG_")}
    env.update({"LOCALRAG_MODE": mode, "LLM_MODEL": "fixture:tiny", "WEB_CONCURRENCY": "1",
                "LOCALRAG_API_KEYS_FILE": str(secret), "PYTHONIOENCODING": "utf-8", **settings})
    if asgi:
        # Exercise the actual Uvicorn import path without starting its listener.
        code = 'import uvicorn\nuvicorn.Config("main:app", log_config=None, ws="none").load()'
        expected = "Error loading ASGI app. " + reason
    else:
        code = 'runpy.run_path("main.py", run_name="__main__")'
        expected = "LocalRAG startup failed. " + reason
    result = subprocess.run([sys.executable, "-B", "-c", GUARD + code], cwd=ROOT, env=env,
                            capture_output=True, text=True, timeout=20)
    # Do not echo arbitrary subprocess output, even in a failing JUnit report.
    if result.returncode != 1 or result.stdout or result.stderr.splitlines() != [expected]:
        pytest.fail(f"Expected a single safe startup diagnostic, exit={result.returncode}")


@pytest.mark.parametrize("asgi", [False, True], ids=["direct", "asgi"])
@pytest.mark.parametrize("fault", [
    "missing", "malformed", "raw_key", "invalid_hash", "duplicate", "oversize",
    "auth_disabled", "invalid_model", "invalid_allowlist", "invalid_limit",
])
def test_bad_configuration_exits_before_backend_or_listener(tmp_path, fault, asgi):
    secret = tmp_path / "PRIVATE_FILENAME.json"
    key = "PRIVATE_PAYLOAD_SENTINEL"
    entry = {"id": "PRIVATE_LABEL", "role": "query", "sha256": hashlib.sha256(key.encode()).hexdigest()}
    settings = {}
    reason = SECRET_ERROR
    if fault == "raw_key":
        entry.pop("sha256")
        entry["key"] = key
    elif fault == "invalid_hash":
        entry["sha256"] = key
    elif fault == "auth_disabled":
        settings["LOCALRAG_AUTH_ENABLED"] = "0"
        reason = AUTH_ERROR
    elif fault in ("invalid_model", "invalid_allowlist"):
        settings["LLM_MODEL" if fault == "invalid_model" else "LOCALRAG_ALLOWED_MODELS"] = "PRIVATE_MODEL bad"
        reason = MODEL_ERROR
    elif fault == "invalid_limit":
        settings["LOCALRAG_MAX_TOP_K"] = "PRIVATE_LIMIT"
        reason = "Invalid LOCALRAG_MAX_TOP_K."
    content = json.dumps({"keys": [entry]})
    if fault == "duplicate":
        content = content.replace('"role": "query"', '"role": "admin", "role": "query"')
    elif fault == "malformed":
        content = key
    elif fault == "oversize":
        content = content.ljust(65537)
    if fault != "missing":
        secret.write_bytes(content.encode())
        secret.chmod(0o600)
    check_rejection(secret, reason, asgi=asgi, mode="api-only" if asgi else "server", **settings)


@pytest.mark.skipif(os.name != "posix", reason="actual POSIX permission semantics required")
@pytest.mark.parametrize("mode", [0o444, 0o644, 0o620, 0o602])
def test_insecure_secret_is_rejected_before_models(mode, tmp_path):
    secret = tmp_path / "server.json"
    secret.write_text(json.dumps({"keys": [{"id": "fixture", "role": "query", "sha256": hashlib.sha256(b"synthetic-startup-token").hexdigest()}]}))
    secret.chmod(mode)
    assert secret.stat().st_mode & 0o777 == mode
    check_rejection(secret, SECRET_ERROR)


@pytest.mark.skipif(os.name != "posix", reason="actual POSIX permission semantics required")
@pytest.mark.parametrize("mode", [0o600, 0o440])
def test_readable_private_secret_is_accepted_by_real_validator(mode, tmp_path):
    from localrag.runtime.auth import KeyStore
    secret = tmp_path / "private.json"
    secret.write_text(json.dumps({"keys": [{"id": "fixture", "role": "query", "sha256": hashlib.sha256(b"synthetic-startup-token").hexdigest()}]}))
    secret.chmod(mode)
    assert secret.stat().st_mode & 0o777 == mode
    store = KeyStore.load(str(secret))
    assert store.authorize("Bearer synthetic-startup-token", "query") == "query"


@pytest.mark.skipif(os.name != "posix" or not hasattr(os, "getuid") or os.getuid() != 0,
                    reason="requires root only to launch disposable unprivileged validator")
@pytest.mark.parametrize("mode,owner,group,accepted", [
    (0o440, 0, 65534, True), (0o440, 0, 0, False),
    (0o600, 0, 0, False), (0o600, 65534, 65534, True),
])
def test_actual_unprivileged_validator_observes_owner_and_group(mode, owner, group, accepted):
    with tempfile.TemporaryDirectory(prefix="localrag-private-permission-") as directory:
        parent = Path(directory)
        parent.chmod(0o755)
        secret = parent / "secret.json"
        secret.write_text(json.dumps({"keys": [{"id": "fixture", "role": "query", "sha256":
            hashlib.sha256(b"synthetic-startup-token").hexdigest()}]}))
        os.chown(secret, owner, group)
        secret.chmod(mode)
        observed = secret.stat()
        assert (observed.st_mode & 0o777, observed.st_uid, observed.st_gid) == (mode, owner, group)
        code = ("import os,sys; from localrag.runtime.auth import KeyStore; "
                "os.setgroups([]); os.setgid(65534); os.setuid(65534); "
                "assert os.geteuid()==65534\n"
                "try:\n KeyStore.load(sys.argv[1])\n"
                "except ValueError:\n print('REJECTED')\n"
                "else:\n print('ACCEPTED')")
        result = subprocess.run([sys.executable, "-c", code, str(secret)],
                                cwd=Path(__file__).resolve().parents[2], capture_output=True, text=True, timeout=20)
        assert result.returncode == 0
        assert result.stdout.strip() == ("ACCEPTED" if accepted else "REJECTED")
