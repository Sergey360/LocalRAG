"""Verify the delivery inputs without starting Docker, the API or model code."""
import base64
import hashlib
import io
from importlib.util import module_from_spec, spec_from_file_location
import json
import os
from pathlib import Path, PurePosixPath, PureWindowsPath
import shutil
import stat
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import Mock
from zipfile import ZipFile

import pytest


ROOT = Path(__file__).resolve().parents[1]
spec = spec_from_file_location("verify_candidate", ROOT / "docker/verify_candidate.py")
verify = module_from_spec(spec)
spec.loader.exec_module(verify)


def test_compares_the_entire_local_source_without_matching_by_suffix():
    win = PureWindowsPath("D:/fixture/files")
    for source in (r"D:\fixture\files", "d:/fixture/files", "/run/desktop/mnt/host/d/fixture/files",
                   "/host_mnt/D/fixture/files"):
        assert verify.matches_source(source, win)
    for source in (None, "/host_mnt/c/fixture/files", "/other/d/fixture/files", "D:/elsewhere/fixture/files"):
        assert not verify.matches_source(source, win)
    posix = PurePosixPath("/fixture/files")
    assert verify.matches_source("/fixture/files", posix)
    assert not verify.matches_source("/Fixture/files", posix)


@pytest.fixture
def restore_inspect(monkeypatch, capsys):
    """Run the operator check with synthetic inspect data and an independent inventory."""
    project, backup = "nas-test", "dec24"
    cid, image = "a" * 64, "sha256:" + "b" * 64
    corpus, keys = "/private/Books", "/private/current.json"
    monkeypatch.delenv("RESTORE_EXPECTED_BIND_ADDRESS", raising=False)
    monkeypatch.delenv("RESTORE_EXPECTED_PORT", raising=False)
    monkeypatch.delenv("RESTORE_EXPECTED_E5_CACHE", raising=False)
    monkeypatch.delenv("RESTORE_EXPECTED_MODEL_CHANGES_ENABLED", raising=False)
    monkeypatch.delenv("RESTORE_EXPECTED_PDF_OCR", raising=False)
    for name, value in {"COMPOSE_PROJECT_NAME": project, "LOCALRAG_RESTORE_SET": backup,
                        "LOCALRAG_RESTORE_IMAGE_ID": image, "RESTORE_EXPECTED_DOCUMENTS": corpus,
                        "RESTORE_EXPECTED_MODE": "server", "RESTORE_EXPECTED_UI_ENABLED": "0",
                        "RESTORE_EXPECTED_ADMIN_ENABLED": "1", "RESTORE_EXPECTED_DOCS_ENABLED": "0",
                        "RESTORE_EXPECTED_METRICS_ENABLED": "0",
                        "RESTORE_EXPECTED_LLM_MODEL": "private/qa:latest",
                        "RESTORE_EXPECTED_ALLOWED_MODELS": "private/qa:latest,private/second",
                        "RESTORE_EXPECTED_EMBED_MODEL": "private/embedding",
                        "RESTORE_EXPECTED_KEYS_FILE": keys}.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(sys, "argv", ["verify_candidate.py", "--restore-container", cid])
    mounts = [{"Type": "bind", "Source": corpus, "Destination": "/data/documents", "RW": False},
              {"Type": "bind", "Source": keys, "Destination": "/run/secrets/localrag_api_keys", "RW": False}]
    for name in ("logs", "home", "hf_cache", "profile", "vectorstore"):
        prefix = "nas-test_restore_dec24" if name in ("profile", "vectorstore") else "nas-test"
        mounts.append({"Type": "volume", "Name": f"{prefix}_{name}", "Destination": f"/data/{name}", "RW": True})
    info = {
        "Id": cid, "Image": image, "Mounts": mounts, "RestartCount": 0,
        "State": {"Status": "created", "Error": "", "OOMKilled": False},
        "HostConfig": {"RestartPolicy": {"Name": "no"}, "Tmpfs": {"/run/localrag": "rw,noexec,nosuid,nodev"},
                       "Privileged": False, "SecurityOpt": ["no-new-privileges:true"], "CapDrop": ["ALL"],
                       "CapAdd": ["CHOWN", "DAC_OVERRIDE", "FOWNER", "SETGID", "SETUID"],
                       "NetworkMode": f"{project}_backend", "PublishAllPorts": False,
                       "PortBindings": {"7860/tcp": [{"HostIp": "127.0.0.1", "HostPort": "7860"}]}},
        "Config": {"WorkingDir": "/app", "Labels": {"com.docker.compose.project": project, "com.docker.compose.service": "localrag"},
                   "Entrypoint": ["python", "/app/docker/server-nonroot-entrypoint.py"],
                   "Cmd": ["localrag", "serve", "--mode", "server", "--host", "0.0.0.0", "--port", "7860"],
                   "Env": ["LOCALRAG_API_KEYS_FILE=/run/secrets/localrag_api_keys", "LOCALRAG_MODE=server",
                           "LOCALRAG_AUTH_ENABLED=1", "LOCALRAG_UI_ENABLED=0", "LOCALRAG_ADMIN_ENABLED=1",
                           "LOCALRAG_DOCS_ENABLED=0", "LOCALRAG_METRICS_ENABLED=0",
                           "INDEX_PATH=/data/vectorstore", "HF_HOME=/data/hf_cache",
                           "OLLAMA_BASE_URL=http://ollama:11434",
                           "LLM_MODEL=private/qa:latest", "EMBED_MODEL=private/embedding",
                           "LOCALRAG_ALLOWED_MODELS=private/qa:latest,private/second",
                           "LOCALRAG_DOCS_ROOT=/data/documents", "PRIVATE_MARKER=never-print"]},
    }

    def run(raw=None):
        body = json.dumps([info]).encode() if raw is None else raw
        monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(body)))
        try:
            verify.main()
            status = 0
        except SystemExit as exc:
            status = exc.code
        captured = capsys.readouterr()
        assert not captured.err
        assert not any(token in captured.out for token in ("private", "never-print", "nas-test", backup))
        data = json.loads(captured.out)
        assert status == (0 if data["ok"] else 1)
        return data

    return info, run


@pytest.mark.parametrize("change", [
    lambda h: h.update(Privileged=True),
    lambda h: h.pop("Privileged"),
    lambda h: h.update(SecurityOpt=None),
    lambda h: h.update(SecurityOpt=["no-new-privileges=false"]),
    lambda h: h["SecurityOpt"].append("no-new-privileges:false"),
    lambda h: h.update(SecurityOpt=["label=type:never-print"]),
    lambda h: h.update(CapDrop=[]),
    lambda h: h.update(CapDrop=["SETUID"]),
    lambda h: h.update(CapAdd=None),
    lambda h: h["CapAdd"].remove("SETGID"),
    lambda h: h["CapAdd"].append("SYS_ADMIN"),
])
def test_restore_rejects_changed_bootstrap_privileges(restore_inspect, change):
    info, run = restore_inspect
    change(info["HostConfig"])
    assert run() == {"ok": False, "error": "privilege_mismatch"}


@pytest.mark.parametrize("option", ["no-new-privileges", "no-new-privileges=true", "no-new-privileges:true"])
def test_restore_recognizes_equivalent_bootstrap_privileges(restore_inspect, option):
    info, run = restore_inspect
    host = info["HostConfig"]
    host["SecurityOpt"] = ["label=type:never-print", option]
    host["CapAdd"] = ["CAP_" + c for c in reversed(host["CapAdd"])]
    assert run() == {"ok": True, "container_id": info["Id"], "image_id": info["Image"]}


@pytest.mark.parametrize("address,port", [
    ("0.0.0.0", "7860"), ("::", "7860"), ("", "7860"), ("192.0.2.1", "7860"),
    ("127.0.0.1", ""), ("127.0.0.1", "17860"), ("127.0.0.2", "7860"),
])
def test_restore_does_not_trust_compose_overrides(restore_inspect, monkeypatch, address, port):
    info, run = restore_inspect
    monkeypatch.setenv("LOCALRAG_BIND_ADDRESS", address)
    monkeypatch.setenv("LOCALRAG_PORT", port)
    info["HostConfig"]["PortBindings"]["7860/tcp"][0].update(HostIp=address, HostPort=port)
    assert run() == {"ok": False, "error": "network_mismatch"}


@pytest.mark.parametrize("change", [
    lambda h: h.update(NetworkMode="host"),
    lambda h: h.update(NetworkMode="other_backend"),
    lambda h: h.update(PublishAllPorts=True),
    lambda h: h.pop("PublishAllPorts"),
    lambda h: h.pop("PortBindings"),
    lambda h: h["PortBindings"].update({"11434/tcp": [{"HostIp": "0.0.0.0", "HostPort": "11434"}]}),
    lambda h: h["PortBindings"]["7860/tcp"].append({"HostIp": "::", "HostPort": "7860"}),
    lambda h: h["PortBindings"].update({"7860/udp": h["PortBindings"].pop("7860/tcp")}),
])
def test_restore_requires_one_tcp_binding_on_the_project_network(restore_inspect, change):
    info, run = restore_inspect
    change(info["HostConfig"])
    assert run() == {"ok": False, "error": "network_mismatch"}


@pytest.mark.parametrize("urls", [
    ["http://other-provider.invalid:11434"], ["http://ollama:11435"], ["http://ollama:11434/private"],
    [], [""], ["http://ollama:11434", "http://other-provider.invalid:11434"],
])
def test_restore_checks_the_service_endpoint_independently_of_the_host(restore_inspect, monkeypatch, urls):
    info, run = restore_inspect
    monkeypatch.setenv("OLLAMA_BASE_URL", "http://other-provider.invalid:11434")
    env = info["Config"]["Env"]
    env.remove("OLLAMA_BASE_URL=http://ollama:11434")
    env.extend("OLLAMA_BASE_URL=" + url for url in urls)
    assert run() == {"ok": False, "error": "network_mismatch"}


@pytest.mark.parametrize("role", ["ANSWER", "EMBEDDING"])
def test_restore_requires_explicit_model_api_destination(restore_inspect, monkeypatch, role):
    info, run = restore_inspect
    url = "https://private.example.test/v1"
    name = role + "_API_BASE_URL"
    monkeypatch.delenv("RESTORE_EXPECTED_" + name, raising=False)
    monkeypatch.setenv("LOCALRAG_" + name, url)
    info["Config"]["Env"].append("LOCALRAG_" + name + "=" + url)
    assert run() == {"ok": False, "error": "network_mismatch"}
    monkeypatch.setenv("RESTORE_EXPECTED_" + name, url + "/")
    assert run()["ok"]
    info["Config"]["Env"].pop()
    assert run() == {"ok": False, "error": "network_mismatch"}


def test_restore_accepts_the_same_service_with_a_trailing_slash(restore_inspect):
    info, run = restore_inspect
    env = info["Config"]["Env"]
    env.remove("OLLAMA_BASE_URL=http://ollama:11434")
    env.append("OLLAMA_BASE_URL=http://ollama:11434/")
    assert run() == {"ok": True, "container_id": info["Id"], "image_id": info["Image"]}


@pytest.mark.parametrize("address", ["::1", "127.0.0.2"])
def test_restore_compares_custom_loopback_to_inventory(restore_inspect, monkeypatch, address):
    info, run = restore_inspect
    monkeypatch.setenv("RESTORE_EXPECTED_BIND_ADDRESS", address)
    monkeypatch.setenv("RESTORE_EXPECTED_PORT", "17860")
    binding = info["HostConfig"]["PortBindings"]["7860/tcp"][0]
    binding.update(HostIp=address)
    assert run() == {"ok": False, "error": "network_mismatch"}
    binding.update(HostPort="17860")
    assert run() == {"ok": True, "container_id": info["Id"], "image_id": info["Image"]}


@pytest.mark.parametrize("target,change", [
    ("/data/documents", {"Source": "/private/other"}),
    ("/run/secrets/localrag_api_keys", {"Source": "/private/old.json"}),
    ("/data/documents", {"RW": True}),
    ("/run/secrets/localrag_api_keys", {"RW": True}),
    ("/data/profile", {"Name": "nas-test_restore_dec23_profile"}),
    ("/data/vectorstore", {"Name": "nas-test_vectorstore"}),
    ("/data/logs", {"Name": "other_logs"}),
    ("/data/home", {"RW": False}),
    ("/data/hf_cache", {"Type": "bind"}),
])
def test_restore_container_compares_inventory_before_start(restore_inspect, target, change):
    info, run = restore_inspect
    next(m for m in info["Mounts"] if m["Destination"] == target).update(change)
    assert run() == {"ok": False, "error": "mount_mismatch"}


@pytest.mark.parametrize("mode", ["server", "api-only"])
def test_restore_container_reports_only_verified_ids(restore_inspect, monkeypatch, mode):
    info, run = restore_inspect
    monkeypatch.setenv("RESTORE_EXPECTED_MODE", mode)
    info["Config"]["Env"][1] = "LOCALRAG_MODE=" + mode
    info["Config"]["Cmd"][3] = mode
    assert run() == {"ok": True, "container_id": info["Id"], "image_id": info["Image"]}


def test_restore_catches_shell_mode_override_even_when_command_and_env_agree(restore_inspect, monkeypatch):
    info, run = restore_inspect
    monkeypatch.setenv("RESTORE_EXPECTED_MODE", "api-only")
    monkeypatch.setenv("RESTORE_EXPECTED_UI_ENABLED", "true")
    monkeypatch.setenv("LOCALRAG_MODE", "server")
    env = info["Config"]["Env"]
    env[env.index("LOCALRAG_UI_ENABLED=0")] = "LOCALRAG_UI_ENABLED=1"
    assert run() == {"ok": False, "error": "access_mismatch"}
    info["Config"]["Cmd"][3] = "api-only"
    env[env.index("LOCALRAG_MODE=server")] = "LOCALRAG_MODE=api-only"
    assert run()["ok"]


@pytest.mark.parametrize("feature,original", [("UI", "0"), ("ADMIN", "1"), ("DOCS", "0"), ("METRICS", "0")])
def test_restore_requires_independent_access_flags(restore_inspect, monkeypatch, feature, original):
    info, run = restore_inspect
    name = f"LOCALRAG_{feature}_ENABLED"
    value = "0" if original == "1" else "1"
    monkeypatch.setenv(name, value)
    env = info["Config"]["Env"]
    env[env.index(f"{name}={original}")] = f"{name}={value}"
    assert run() == {"ok": False, "error": "access_mismatch"}
    monkeypatch.setenv(f"RESTORE_EXPECTED_{feature}_ENABLED", "False" if value == "0" else "TRUE")
    assert run()["ok"]


@pytest.mark.parametrize("name", ["AUTH", "UI", "ADMIN", "DOCS", "METRICS"])
@pytest.mark.parametrize("fault", ["absent", "duplicate", "malformed"])
def test_restore_rejects_ambiguous_access_flags(restore_inspect, name, fault):
    info, run = restore_inspect
    env = info["Config"]["Env"]
    key = f"LOCALRAG_{name}_ENABLED"
    entry = next(item for item in env if item.startswith(key + "="))
    if fault == "absent":
        env.remove(entry)
    elif fault == "duplicate":
        env.append(entry)
    else:
        env[env.index(entry)] = key + "=never-print"
    assert run() == {"ok": False, "error": "access_mismatch"}


@pytest.mark.parametrize("name,value", [
    ("LLM_MODEL", "private/second"),
    ("EMBED_MODEL", "private/other"),
    ("LOCALRAG_ALLOWED_MODELS", "private/qa:latest,private/second,private/other"),
    ("LOCALRAG_ALLOWED_MODELS", "private/qa:latest"),
    ("LOCALRAG_ALLOWED_MODELS", "private/qa:latest,private/second:latest"),
    ("LOCALRAG_ALLOWED_MODELS", "private/qa:latest,private/Second"),
    ("LOCALRAG_ALLOWED_MODELS", "private/second,private/qa:latest"),
])
def test_restore_model_settings_ignore_shell_overrides(restore_inspect, monkeypatch, name, value):
    info, run = restore_inspect
    env = info["Config"]["Env"]
    old = next(item for item in env if item.startswith(name + "="))
    monkeypatch.setenv(name, value)
    env[env.index(old)] = f"{name}={value}"
    assert run() == {"ok": False, "error": "model_mismatch"}
    monkeypatch.setenv("RESTORE_EXPECTED_" + name.removeprefix("LOCALRAG_"), value)
    assert run()["ok"]


@pytest.mark.parametrize("name", ["LLM_MODEL", "LOCALRAG_ALLOWED_MODELS", "EMBED_MODEL"])
@pytest.mark.parametrize("fault", ["absent", "duplicate", "blank"])
def test_restore_model_settings_require_one_value(restore_inspect, name, fault):
    info, run = restore_inspect
    env = info["Config"]["Env"]
    item = next(s for s in env if s.startswith(name + "="))
    if fault == "duplicate":
        env.append(item)
    elif fault == "absent":
        env.remove(item)
    else:
        env[env.index(item)] = name + "= "
    assert run() == {"ok": False, "error": "model_mismatch"}


def test_restore_keeps_the_pdf_index_mode(restore_inspect, monkeypatch):
    info, run = restore_inspect
    assert run()["ok"]  # Existing backups have no OCR setting.
    info["Config"]["Env"].append("LOCALRAG_PDF_OCR=1")
    assert run() == {"ok": False, "error": "model_mismatch"}
    monkeypatch.setenv("RESTORE_EXPECTED_PDF_OCR", "1")
    assert run()["ok"]
    info["Config"]["Env"].remove("LOCALRAG_PDF_OCR=1")
    assert run() == {"ok": False, "error": "model_mismatch"}


def test_restore_desktop_checks_documents_and_api_before_start(restore_inspect, monkeypatch):
    info, run = restore_inspect
    monkeypatch.setenv("RESTORE_EXPECTED_DOCUMENTS", r"D:\My Books\Архив")
    monkeypatch.setenv("RESTORE_EXPECTED_KEYS_FILE", "D:/keys/current.json")
    info["Mounts"][0]["Source"] = "/run/desktop/mnt/host/d/My Books/Архив"
    info["Mounts"][1]["Source"] = "/host_mnt/D/keys/current.json"
    api = "https://private.invalid/v1"
    monkeypatch.setenv("RESTORE_EXPECTED_ANSWER_API_BASE_URL", api)
    info["Config"]["Env"] += ["LOCALRAG_ANSWER_API_BASE_URL=" + api, "LOCALRAG_ANSWER_API_KEY=never-print"]
    assert run() == {"ok": True, "container_id": info["Id"], "image_id": info["Image"]}
    monkeypatch.setenv("RESTORE_EXPECTED_ANSWER_API_BASE_URL", api + "/wrong")
    assert run() == {"ok": False, "error": "network_mismatch"}
    monkeypatch.setenv("RESTORE_EXPECTED_ANSWER_API_BASE_URL", api)
    info["Mounts"][0]["Source"] = "/run/desktop/mnt/host/e/My Books/Архив"
    assert run() == {"ok": False, "error": "mount_mismatch"}
    for path in ("d:/my books/Архив/key.json", "D:/keys/../file", "/private/current.json"):
        monkeypatch.setenv("RESTORE_EXPECTED_KEYS_FILE", path)
        assert run() == {"ok": False, "error": "invalid_inventory"}


@pytest.mark.parametrize("desktop", [False, True])
def test_restore_with_offline_e5_cache(restore_inspect, monkeypatch, desktop):
    info, run = restore_inspect
    cache = "/private/models/models--intfloat--multilingual-e5-large"
    if desktop:
        monkeypatch.setenv("RESTORE_EXPECTED_DOCUMENTS", "D:/private/Books")
        monkeypatch.setenv("RESTORE_EXPECTED_KEYS_FILE", "D:/private/current.json")
        for mount in info["Mounts"][:2]:
            mount["Source"] = "/host_mnt/d" + mount["Source"]
        cache = "E:" + cache
    monkeypatch.setenv("RESTORE_EXPECTED_E5_CACHE", cache)
    monkeypatch.setenv("RESTORE_EXPECTED_EMBED_MODEL", "intfloat/multilingual-e5-large")
    env = info["Config"]["Env"]
    env[env.index("EMBED_MODEL=private/embedding")] = "EMBED_MODEL=intfloat/multilingual-e5-large"
    env.extend(["HF_HUB_OFFLINE=1", "TRANSFORMERS_OFFLINE=1"])
    target = "/data/hf_cache/hub/models--intfloat--multilingual-e5-large"
    source = "/run/desktop/mnt/host/e" + cache[2:] if desktop else cache
    info["Mounts"].append({"Type": "bind", "Source": source, "Destination": target, "RW": False})
    assert run() == {"ok": True, "container_id": info["Id"], "image_id": info["Image"]}
    monkeypatch.delenv("RESTORE_EXPECTED_E5_CACHE")
    assert run() == {"ok": False, "error": "mount_mismatch"}
    monkeypatch.setenv("RESTORE_EXPECTED_E5_CACHE", cache)
    for flag in ("HF_HUB_OFFLINE=1", "TRANSFORMERS_OFFLINE=1"):
        env.remove(flag)
        assert run() == {"ok": False, "error": "model_mismatch"}
        env.append(flag)
    info["Mounts"][-1]["RW"] = True
    assert run() == {"ok": False, "error": "mount_mismatch"}
    info["Mounts"][-1].update(RW=False, Source="/private/other")
    monkeypatch.setenv("LOCALRAG_E5_CACHE", "/private/other")
    assert run() == {"ok": False, "error": "mount_mismatch"}
    info["Mounts"].pop()
    assert run() == {"ok": False, "error": "mount_mismatch"}


def test_restore_preserves_read_only_ollama_policy(restore_inspect, monkeypatch):
    info, run = restore_inspect
    monkeypatch.setenv("RESTORE_EXPECTED_MODEL_CHANGES_ENABLED", "0")
    monkeypatch.setenv("LOCALRAG_MODEL_CHANGES_ENABLED", "1")
    assert run() == {"ok": False, "error": "access_mismatch"}
    info["Config"]["Env"].append("LOCALRAG_MODEL_CHANGES_ENABLED=0")
    assert run()["ok"]
    info["Config"]["Env"].append("LOCALRAG_MODEL_CHANGES_ENABLED=1")
    assert run() == {"ok": False, "error": "access_mismatch"}


def test_restore_model_settings_follow_server_parsing(restore_inspect, monkeypatch):
    info, run = restore_inspect
    env = info["Config"]["Env"]
    env[env.index("LOCALRAG_ALLOWED_MODELS=private/qa:latest,private/second")] = (
        "LOCALRAG_ALLOWED_MODELS= private/qa:latest, ,private/second, private/qa:latest,")
    env[env.index("EMBED_MODEL=private/embedding")] = "EMBED_MODEL= /private/embeddings/fixture v2 "
    monkeypatch.setenv("RESTORE_EXPECTED_EMBED_MODEL", "/private/embeddings/fixture v2")
    assert run() == {"ok": True, "container_id": info["Id"], "image_id": info["Image"]}


@pytest.mark.parametrize("field,value", [
    ("LLM_MODEL", None), ("LLM_MODEL", ""), ("LLM_MODEL", "private/missing"),
    ("ALLOWED_MODELS", None), ("ALLOWED_MODELS", " , ,"),
    ("ALLOWED_MODELS", "private/qa:latest,never-print bad"),
    ("ALLOWED_MODELS", "private/qa:latest," + "x" * 201),
    ("EMBED_MODEL", None), ("EMBED_MODEL", "  "),
])
def test_restore_model_settings_need_valid_inventory(restore_inspect, monkeypatch, field, value):
    _, run = restore_inspect
    name = "RESTORE_EXPECTED_" + field
    if value is None:
        monkeypatch.delenv(name)
    else:
        monkeypatch.setenv(name, value)
    assert run(b"not inspect JSON") == {"ok": False, "error": "invalid_inventory"}


def test_restore_requires_authentication_even_with_host_override(restore_inspect, monkeypatch):
    info, run = restore_inspect
    monkeypatch.setenv("LOCALRAG_AUTH_ENABLED", "0")
    env = info["Config"]["Env"]
    env[env.index("LOCALRAG_AUTH_ENABLED=1")] = "LOCALRAG_AUTH_ENABLED=false"
    assert run() == {"ok": False, "error": "access_mismatch"}
    env[env.index("LOCALRAG_AUTH_ENABLED=false")] = "LOCALRAG_AUTH_ENABLED=TrUe"
    assert run()["ok"]


@pytest.mark.parametrize("change", [
    lambda v: v.update(Image="sha256:" + "d" * 64),
    lambda v: v.update(Id="c" * 64),
    lambda v: v["Config"]["Labels"].update({"com.docker.compose.project": "different"}),
    lambda v: v["Config"]["Labels"].update({"com.docker.compose.service": "ollama"}),
    lambda v: v["State"].update(Status="running"),
    lambda v: v.update(RestartCount=1),
    lambda v: v["HostConfig"]["RestartPolicy"].update(Name="always"),
    lambda v: v["Config"].update(Entrypoint=[]),
    lambda v: v["Config"]["Cmd"].__setitem__(3, "web"),
    lambda v: v["Config"]["Env"].append("LOCALRAG_MODE=api-only"),
])
def test_restore_container_requires_the_selected_unstarted_service(restore_inspect, change):
    info, run = restore_inspect
    change(info)
    assert run() == {"ok": False, "error": "container_mismatch"}


@pytest.mark.parametrize("change", [
    lambda v: v["Mounts"].pop(),
    lambda v: v["Mounts"].append(v["Mounts"][0]),
    lambda v: v["Mounts"].append(dict(v["Mounts"][0], Destination="/app/main.py")),
    lambda v: v["HostConfig"].pop("Tmpfs"),
    lambda v: v["Config"]["Env"].append("PYTHONPATH=/data/documents"),
    lambda v: v["Config"]["Env"].append("LOCALRAG_API_KEYS_FILE=/old"),
    lambda v: v["Config"]["Env"].remove("LOCALRAG_DOCS_ROOT=/data/documents"),
])
def test_restore_container_forbids_unplanned_mounts_and_redirections(restore_inspect, change):
    info, run = restore_inspect
    change(info)
    assert run() == {"ok": False, "error": "mount_mismatch"}


@pytest.mark.parametrize("field,value", [
    ("WorkingDir", "/data/home"), ("WorkingDir", None),
    ("INDEX_PATH", "/data/home/old-index"), ("HF_HOME", "/data/home/old-cache"),
    ("INDEX_PATH", None), ("HF_HOME", None),
])
def test_restore_container_requires_the_application_and_state_paths(restore_inspect, field, value):
    info, run = restore_inspect
    config = info["Config"]
    if field == "WorkingDir":
        config.pop(field)
        if value is not None:
            config[field] = value
        assert run() == {"ok": False, "error": "container_mismatch"}
    else:
        config["Env"] = [item for item in config["Env"] if not item.startswith(field + "=")]
        if value is not None:
            config["Env"].append(field + "=" + value)
        assert run() == {"ok": False, "error": "mount_mismatch"}


@pytest.mark.parametrize("name,value", [
    ("RESTORE_EXPECTED_DOCUMENTS", None),
    ("RESTORE_EXPECTED_DOCUMENTS", "private/Books"),
    ("RESTORE_EXPECTED_KEYS_FILE", "/private/Books/key.json"),
    ("RESTORE_EXPECTED_KEYS_FILE", "/private/Books/../key.json"),
    ("RESTORE_EXPECTED_BIND_ADDRESS", "0.0.0.0"),
    ("RESTORE_EXPECTED_BIND_ADDRESS", "::"),
    ("RESTORE_EXPECTED_BIND_ADDRESS", "192.0.2.1"),
    ("RESTORE_EXPECTED_BIND_ADDRESS", "localhost"),
    ("RESTORE_EXPECTED_PORT", "0"),
    ("RESTORE_EXPECTED_PORT", "65536"),
    ("RESTORE_EXPECTED_PORT", ""),
    ("RESTORE_EXPECTED_MODE", None),
    ("RESTORE_EXPECTED_MODE", "web"),
    ("RESTORE_EXPECTED_UI_ENABLED", None),
    ("RESTORE_EXPECTED_DOCS_ENABLED", None),
    ("RESTORE_EXPECTED_ADMIN_ENABLED", None),
    ("RESTORE_EXPECTED_METRICS_ENABLED", None),
    ("RESTORE_EXPECTED_MODEL_CHANGES_ENABLED", "invalid"),
    ("RESTORE_EXPECTED_E5_CACHE", "/private/mismatched-model"),
    ("RESTORE_EXPECTED_ADMIN_ENABLED", "never-print"),
    ("RESTORE_EXPECTED_UI_ENABLED", ""),
    ("COMPOSE_PROJECT_NAME", ""),
    ("LOCALRAG_RESTORE_SET", ""),
    ("LOCALRAG_RESTORE_IMAGE_ID", "server:latest"),
])
def test_restore_container_needs_a_separate_inventory(restore_inspect, monkeypatch, name, value):
    _, run = restore_inspect
    if value is None:
        monkeypatch.delenv(name)
    else:
        monkeypatch.setenv(name, value)
    assert run() == {"ok": False, "error": "invalid_inventory"}


@pytest.mark.parametrize("fault", ["empty", "several", "duplicate", "cut", "too_large", "encoding"])
def test_restore_container_requires_one_complete_record(restore_inspect, fault):
    info, run = restore_inspect
    raw = json.dumps([info]).encode()
    broken = {"empty": b"", "several": json.dumps([info, info]).encode(),
              "duplicate": raw.replace(b'"Id":', b'"Id":"never-print","Id":'),
              "cut": raw[:-1], "too_large": raw + b" " * 1048576, "encoding": b"\xff"}[fault]
    assert run(broken) == {"ok": False, "error": "invalid_inspect"}


STATE_LINKS = {"server_profile.json": "/data/profile/server_profile.json",
               "localrag.log": "/data/logs/localrag.log", "app/localrag.log": "/data/logs/app.log"}


@pytest.fixture
def image_link(monkeypatch):
    if os.name == "posix":
        return lambda path, target: path.symlink_to(target)

    # Windows may not allow symlink creation. Simulate only readlink for our
    # marked fixtures. Missing paths and regular files still raise OSError.
    original = os.readlink
    links = set()

    def create(path, target):
        path.write_text(target, encoding="utf-8")
        links.add(path)

    def readlink(path, **kwargs):
        if path in links and path.is_file():
            text = path.read_text(encoding="utf-8")
            if text.startswith("/"):
                return text
        return original(path, **kwargs)

    monkeypatch.setattr(os, "readlink", readlink)
    return create


@pytest.fixture
def candidate(tmp_path, image_link):
    source, image = tmp_path / "source", tmp_path / "image"
    for name in ("main.py", "VERSION", "pyproject.toml", "start_localrag.sh",
                 "docker/server-entrypoint.py", "docker/server-nonroot-entrypoint.py", "docker/verify_candidate.py",
                 "tests/test_first.py", "tests/test_second.py", "pytest.ini", "scripts/check.py",
                 "app/app.py", "app/ui.py", "app/requirements.txt", "app/locales/ru.json",
                 "app/static/style.css", "web/templates/index.html", "web/static/js/main.js",
                 "localrag/__init__.py", "localrag/cli.py", "localrag/runtime/server.py"):
        path = source / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(name, encoding="utf-8")
    (source / "VERSION").write_text("0.10.0\n", encoding="utf-8")
    (source / "app/requirements.txt").write_text("uvicorn[standard]==0.41.0\n", encoding="utf-8-sig")
    shutil.copytree(source, image)
    shutil.copyfile(image / "app/requirements.txt", image / "requirements.txt")
    if os.name == "posix":
        # Model the public image even when pytest inherited a private umask.
        image.chmod(0o755)
        for path in image.rglob("*"):
            path.chmod(0o755 if path.is_dir() else 0o644)
    for name, target in STATE_LINKS.items():
        image_link(image / name, target)
    return source, image


@pytest.mark.parametrize("server,name", [(False, "server_profile.json"), *((True, n) for n in STATE_LINKS)])
@pytest.mark.parametrize("fault", ["absent", "file", "other_volume", "directory"])
def test_image_requires_links_to_the_persistent_state(candidate, image_link, server, name, fault):
    source, image = candidate
    link = image / name
    link.unlink()
    if fault == "file":
        link.write_bytes(b"PRIVATE_STATE")
    elif fault == "other_volume":
        image_link(link, "/data/home/PRIVATE_STATE")
    elif fault == "directory":
        image_link(link, STATE_LINKS[name] + "/")
    with pytest.raises(ValueError) as error:
        verify.verify_image(source, image, server=server)
    assert name in str(error.value)
    assert "PRIVATE_STATE" not in str(error.value)


def test_runtime_accepts_matching_product_files_skipping_generated_state(candidate):
    source, image = candidate
    (source / "app/vectorstore").mkdir()
    (source / "app/vectorstore/index.pkl").write_bytes(b"not an input")
    (image / "app/older.log").write_bytes(b"not an input")
    (image / "localrag/__pycache__").mkdir()
    (image / "localrag/__pycache__/cli.cpython-313.pyc").write_bytes(b"cache")
    product = verify.verify_image(source, image, server=True)
    assert product == {p.relative_to(source).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
                       for p in source.rglob("*") if p.is_file()
                       and p.relative_to(source).as_posix() not in {
                           "app/vectorstore/index.pkl", "docker/verify_candidate.py",
                           "pytest.ini", "tests/test_first.py", "tests/test_second.py", "scripts/check.py"}}
    # The runtime stage, unlike server, does not redirect logs to the service volume.
    for name in ("app/localrag.log", "localrag.log"):
        (image / name).unlink()
    (image / "app/localrag.log").write_bytes(b"runtime log")
    (image / "docker/server-nonroot-entrypoint.py").unlink()
    product.pop("docker/server-nonroot-entrypoint.py")
    assert verify.verify_image(source, image, server=False) == product
    with pytest.raises(ValueError, match="server-nonroot-entrypoint"):
        verify.verify_image(source, image, server=True)


@pytest.mark.parametrize("name", ["localrag/runtime/server.py", "app/ui.py", "web/templates/index.html",
                                  "app/locales/ru.json", "web/static/js/main.js", "app/static/style.css"])
def test_missing_image_member_cannot_pass_checkout_regression(candidate, name):
    source, image = candidate
    (image / name).unlink()
    with pytest.raises(ValueError, match=name):
        verify.verify_image(source, image, server=True)


@pytest.mark.parametrize("name", ["VERSION", "localrag/cli.py", "main.py", "app/app.py", "pyproject.toml",
                                  "docker/server-entrypoint.py", "app/requirements.txt", "requirements.txt"])
def test_distinct_image_bytes_are_rejected(candidate, name):
    source, image = candidate
    (image / name).write_bytes(b"old contents")
    with pytest.raises(ValueError, match=name):
        verify.verify_image(source, image, server=True)


def test_extra_module_in_reused_image_is_rejected(candidate):
    source, image = candidate
    (image / "localrag/obsolete.py").write_bytes(b"old contents")
    with pytest.raises(ValueError, match="obsolete.py"):
        verify.verify_image(source, image, server=True)


@pytest.mark.parametrize("name", ["app/app_new.py", "app/Dockerfile"])
@pytest.mark.parametrize("server", [True, False], ids=["server", "runtime"])
def test_legacy_prototypes_in_checkout_cannot_enter_either_image(candidate, name, server):
    source, image = candidate
    expected = verify.verify_image(source, image, server=server)
    (source / name).write_bytes(b"private prototype")
    assert verify.verify_image(source, image, server=server) == expected
    assert name not in verify.application_files(source)
    (image / name).write_bytes(b"private prototype")
    with pytest.raises(ValueError, match=name):
        verify.verify_image(source, image, server=server)


@pytest.mark.parametrize("name", [
    "main.py", "VERSION", "localrag/cli.py", "app/app.py", "app/locales/ru.json",
    "web/templates/index.html", "web/static/js/main.js", "app/static/style.css",
    ".", "localrag/runtime", "app/locales", "web/static",
])
def test_server_image_rejects_code_inaccessible_after_privilege_drop(candidate, monkeypatch, name):
    source, image = candidate
    target = image / name
    original = Path.stat

    def permissions(path, *args, **kwargs):
        info = original(path, *args, **kwargs)
        if not path.is_relative_to(image):
            return info
        mode = 0o755 if stat.S_ISDIR(info.st_mode) else 0o644
        if path == target:
            mode = 0o700 if stat.S_ISDIR(info.st_mode) else 0o600
        return SimpleNamespace(st_uid=0, st_gid=0, st_mode=stat.S_IFMT(info.st_mode) | mode)

    # Simulate root-owned COPY results even on Windows, where chmod cannot model POSIX classes.
    monkeypatch.setattr(verify, "os", SimpleNamespace(name="posix", walk=os.walk, readlink=os.readlink))
    monkeypatch.setattr(Path, "stat", permissions)
    assert verify.verify_image(source, image, server=False)
    with pytest.raises(ValueError, match="service user") as error:
        verify.verify_image(source, image, server=True)
    assert name in str(error.value)


@pytest.mark.parametrize("uid,gid,directory,source,allowed", [
    (0, 0, 0o755, 0o644, True), (0, 10001, 0o750, 0o640, True),
    (10001, 0, 0o500, 0o400, True), (0, 0, 0o711, 0o644, False),
    (0, 0, 0o744, 0o644, False), (10001, 10001, 0o755, 0o044, False),
    (0, 10001, 0o705, 0o644, False), (0, 10001, 0o755, 0o604, False),
])
def test_service_access_uses_one_permission_class(uid, gid, directory, source, allowed, monkeypatch):
    def metadata(path):
        mode = stat.S_IFREG | source if path.name == "cli.py" else stat.S_IFDIR | directory
        return SimpleNamespace(st_uid=uid, st_gid=gid, st_mode=mode)

    monkeypatch.setattr(Path, "lstat", metadata)
    if allowed:
        verify.verify_service_files(Path("image"), {"localrag/cli.py"})
    else:
        with pytest.raises(ValueError, match="service user"):
            verify.verify_service_files(Path("image"), {"localrag/cli.py"})


def test_version_check_includes_extras_and_bom(candidate, monkeypatch):
    source, _ = candidate
    monkeypatch.setattr(verify.metadata, "version", {"uvicorn": "0.41.0"}.__getitem__)
    verify.verify_dependencies(source)
    monkeypatch.setattr(verify.metadata, "version", {"uvicorn": "0.34.2"}.__getitem__)
    with pytest.raises(ValueError, match="uvicorn"):
        verify.verify_dependencies(source)


def test_runtime_report_binds_wheel_to_verified_image_inputs(candidate, monkeypatch, capsys, tmp_path):
    source, image = candidate
    expected = verify.verify_image(source, image, server=False)
    wheel = make_wheel(source, tmp_path / "localrag-0.10.0-py3-none-any.whl")
    monkeypatch.setattr(verify, "__file__", str(source / "docker/verify_candidate.py"))
    monkeypatch.setattr(verify, "IMAGE_ROOT", image)
    monkeypatch.setattr(verify.metadata, "version", {"uvicorn": "0.41.0"}.__getitem__)
    monkeypatch.setattr(verify.metadata, "distributions", lambda: [])
    installed = Mock(return_value="3" * 64)
    monkeypatch.setattr(verify, "verify_installed", installed)
    monkeypatch.setattr(sys, "argv", ["verify_candidate.py", "--wheel", str(wheel)])
    verify.main()
    installed.assert_called_once_with(source, server=False)
    result = json.loads(capsys.readouterr().out)
    assert result["product_inputs"] == expected
    assert result["wheel_sha256"] == hashlib.sha256(wheel.read_bytes()).hexdigest()
    assert result["launcher_sha256"] == "3" * 64
    assert result["packages"] == []
    assert result["python"] == sys.version.split()[0]


INFO = "localrag-0.10.0.dist-info/"
METADATA = b"Metadata-Version: 2.4\nName: localrag\nVersion: 0.10.0\nRequires-Python: >=3.10\n"
WHEEL = b"Wheel-Version: 1.0\nRoot-Is-Purelib: true\nTag: py3-none-any\n"
ENTRY = b"[console_scripts]\nlocalrag = localrag.cli:main\n"


def make_wheel(source, destination, replace=None, omit=None, extra=None, overrides=None, edit_record=None):
    files = {path.relative_to(source).as_posix(): path.read_bytes()
             for path in (source / "localrag").rglob("*.py")}
    files.update({INFO + "METADATA": METADATA, INFO + "WHEEL": WHEEL,
                  INFO + "entry_points.txt": ENTRY})
    if replace:
        files[replace] = b"older contents"
    if extra:
        files[extra] = b"extra"
    files.update(overrides or {})
    if omit and omit != INFO + "RECORD":
        del files[omit]
    if omit != INFO + "RECORD":
        rows = []
        for name, value in files.items():
            checksum = base64.urlsafe_b64encode(hashlib.sha256(value).digest()).decode().rstrip("=")
            rows.append(f"{name},sha256={checksum},{len(value)}")
        rows.append(INFO + "RECORD,,")
        if edit_record:
            rows = edit_record(rows)
        files[INFO + "RECORD"] = ("\n".join(rows) + "\n").encode()
    with ZipFile(destination, "w") as archive:
        for name, value in files.items():
            archive.writestr(name, value)
    return destination


@pytest.mark.parametrize("member", ["METADATA", "WHEEL", "entry_points.txt", "RECORD"])
def test_wheel_requires_installer_files(candidate, tmp_path, member):
    source, _ = candidate
    wheel = make_wheel(source, tmp_path / "localrag-0.10.0-py3-none-any.whl", omit=INFO + member)
    with pytest.raises(ValueError):
        verify.verify_wheel(source, wheel)


@pytest.mark.parametrize("change", [
    lambda rows: rows[1:],
    lambda rows: rows[:-1],
    lambda rows: [*rows, rows[0]],
    lambda rows: [*rows, "unknown.py,,0"],
    lambda rows: ["localrag/cli.py" if row.startswith("localrag/cli.py,") else row for row in rows],
    lambda rows: [rows[0].split(",")[0] + ",,0", *rows[1:]],
    lambda rows: [rows[0].replace("sha256=", "sha256=stale"), *rows[1:]],
    lambda rows: [rows[0].rsplit(",", 1)[0] + ",99999", *rows[1:]],
    lambda rows: [*rows[:-1], INFO + "RECORD,sha256=stale,7"],
], ids=["missing-file", "missing-self", "duplicate", "not-shipped", "short-row",
        "no-hash", "stale-digest", "stale-size", "self-digest"])
def test_wheel_record_describes_each_shipped_byte(candidate, tmp_path, change):
    source, _ = candidate
    wheel = make_wheel(source, tmp_path / "localrag-0.10.0-py3-none-any.whl", edit_record=change)
    with pytest.raises(ValueError, match="RECORD"):
        verify.verify_wheel(source, wheel)


@pytest.mark.parametrize("member, content", [
    ("METADATA", METADATA + b"Requires-Python: >=3.13\n"),
    ("METADATA", METADATA + b"Version: 0.10.1\n"),
    ("METADATA", METADATA + b"Requires-Dist: server-only\n"),
    ("WHEEL", WHEEL.replace(b"1.0", b"2.0")),
    ("WHEEL", WHEEL.replace(b"true", b"false")),
    ("WHEEL", WHEEL.replace(b"py3-none-any", b"cp313-cp313-win_amd64")),
])
def test_wheel_metadata_agrees_with_pure_client(candidate, tmp_path, member, content):
    source, _ = candidate
    wheel = make_wheel(source, tmp_path / "localrag-0.10.0-py3-none-any.whl", overrides={INFO + member: content})
    with pytest.raises(ValueError):
        verify.verify_wheel(source, wheel)


def test_same_version_wheel_is_checked_against_exact_code(candidate, tmp_path):
    source, _ = candidate
    wheel = tmp_path / "localrag-0.10.0-py3-none-any.whl"
    make_wheel(source, wheel)
    assert verify.verify_wheel(source, wheel) == hashlib.sha256(wheel.read_bytes()).hexdigest()
    for kind, name in (("replace", "localrag/cli.py"), ("omit", "localrag/runtime/server.py"),
                       ("extra", "localrag/legacy.py"), ("extra", "tools/debug.py"),
                       ("replace", "localrag-0.10.0.dist-info/entry_points.txt"),
                       ("replace", "localrag-0.10.0.dist-info/METADATA")):
        make_wheel(source, wheel, **{kind: name})
        with pytest.raises(ValueError):
            verify.verify_wheel(source, wheel)


def test_server_build_sets_workdir_even_with_an_external_runtime():
    recipe = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    server = recipe.split(" AS server\n", 1)[1].split("\nFROM ", 1)[0]
    assert server.index("WORKDIR /app\n") < server.index("pip install --no-deps .")


def test_build_checks_delivery_after_install():
    recipe = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    server = recipe.split(" AS server\n", 1)[1].split("\nFROM ", 1)[0]
    assert server.index("pip install --no-deps .") < server.index("/candidate/docker/verify_candidate.py")
    assert "--mount=type=bind,from=server-source,target=/candidate" in server
    assert "--server" in server
    exclusions = set((ROOT / ".dockerignore").read_text(encoding="utf-8").splitlines())
    assert {"files/", "server_profile.json", "**/*.log", "secrets/", ".env.server"} <= exclusions


@pytest.fixture
def installation(candidate, monkeypatch, tmp_path):
    source, installed = candidate
    info = installed / "localrag-0.10.0.dist-info"
    info.mkdir()
    (info / "METADATA").write_bytes(METADATA)
    (info / "entry_points.txt").write_bytes(ENTRY)
    (info / "direct_url.json").write_text(json.dumps({"archive_info": {"hashes": {"sha256": "1" * 64}}}))
    scripts = tmp_path / "bin"
    scripts.mkdir()
    launcher = scripts / ("localrag.exe" if os.name == "nt" else "localrag")
    launcher.write_bytes(b"synthetic console script")
    launcher.chmod(0o755)
    data = launcher.read_bytes()
    checksum = base64.urlsafe_b64encode(hashlib.sha256(data).digest()).decode().rstrip("=")
    record = info / "RECORD"
    record.write_text(f"../bin/{launcher.name},sha256={checksum},{len(data)}\n{INFO}RECORD,,\n", encoding="utf-8")
    monkeypatch.setenv("PATH", str(scripts))
    monkeypatch.setattr("sysconfig.get_path", lambda name: {"scripts": str(scripts)}[name])
    dist = verify.metadata.PathDistribution(info)
    monkeypatch.setattr(verify.metadata, "distribution", {"localrag": dist}.__getitem__)
    return source, installed, info, launcher


def test_installed_package_is_checked_outside_the_checkout(installation):
    source, installed, info, _ = installation
    verify.verify_installed(source)
    info_path = info / "direct_url.json"
    info_path.unlink()
    with pytest.raises(ValueError, match="SHA-256"):
        verify.verify_installed(source, wheel_sha256="1" * 64)
    info_path.write_text(json.dumps({"archive_info": {"hashes": {"sha256": "1" * 64}}}), encoding="utf-8")
    verify.verify_installed(source, wheel_sha256="1" * 64)
    with pytest.raises(ValueError, match="SHA-256"):
        verify.verify_installed(source, wheel_sha256="2" * 64)
    (info / "METADATA").write_bytes(METADATA.replace(b"3.10", b"3.13"))
    with pytest.raises(ValueError, match="metadata"):
        verify.verify_installed(source)
    (info / "METADATA").write_bytes(METADATA)
    module = installed / "localrag/runtime/server.py"
    module.write_bytes(b"old")
    with pytest.raises(ValueError, match="Installed LocalRAG.*server.py"):
        verify.verify_installed(source)
    module.unlink()
    with pytest.raises(ValueError, match="Installed LocalRAG.*server.py"):
        verify.verify_installed(source)


def test_server_build_checks_installed_modules_as_service(installation, monkeypatch):
    source, installed, _, _ = installation
    target = installed / "localrag/cli.py"
    original = Path.lstat

    def permissions(path):
        info = original(path)
        if path.is_relative_to(installed):
            mode = 0o600 if path == target else 0o755
            return SimpleNamespace(st_uid=0, st_gid=0, st_mode=stat.S_IFMT(info.st_mode) | mode)
        return info

    monkeypatch.setattr(verify, "os", SimpleNamespace(name="posix"))
    monkeypatch.setattr(Path, "lstat", permissions)
    with pytest.raises(ValueError, match="service user.*localrag/cli.py"):
        verify.verify_installed(source, server=True)


@pytest.mark.parametrize("sha", [None, "1" * 64], ids=["image", "client"])
@pytest.mark.parametrize("damage", ["missing", "content", "size", "no-record", "duplicate", "other-path"])
def test_installed_launcher_must_match_pip_record(installation, damage, sha):
    source, _, info, launcher = installation
    record = info / "RECORD"
    original = record.read_text(encoding="utf-8")
    if damage == "missing":
        launcher.unlink()
    elif damage == "content":
        launcher.write_bytes(b"x" * launcher.stat().st_size)
    elif damage == "size":
        record.write_text(original.replace(f",{launcher.stat().st_size}\n", ",1\n"), encoding="utf-8")
    elif damage == "no-record":
        record.unlink()
    elif damage == "duplicate":
        record.write_text(original + original.splitlines()[0] + "\n", encoding="utf-8")
    elif damage == "other-path":
        record.write_text(original.replace("../bin/", "../old/"), encoding="utf-8")
    with pytest.raises(ValueError, match="launcher"):
        verify.verify_installed(source, wheel_sha256=sha)


def test_image_uses_command_on_path_and_client_uses_its_own_scripts(installation, monkeypatch, tmp_path):
    source, _, _, launcher = installation
    digest = hashlib.sha256(launcher.read_bytes()).hexdigest()
    assert verify.verify_installed(source) == digest
    shadow = tmp_path / "old"
    shadow.mkdir()
    shutil.copy2(launcher, shadow / launcher.name)
    monkeypatch.setenv("PATH", os.pathsep.join((str(shadow), str(launcher.parent))))
    with pytest.raises(ValueError, match="launcher"):
        verify.verify_installed(source)
    assert verify.verify_installed(source, wheel_sha256="1" * 64) == digest


@pytest.mark.parametrize(("uid", "gid", "mode", "allowed"), [
    (0, 0, 0o755, True), (0, 0, 0o700, False), (0, 0, 0o711, False),
    (0, 10001, 0o750, True), (10001, 0, 0o500, True), (10001, 10001, 0o455, False),
])
def test_server_launcher_permissions_after_privilege_drop(uid, gid, mode, allowed):
    info = SimpleNamespace(st_uid=uid, st_gid=gid, st_mode=mode)
    assert verify.service_can_run(info) is allowed


@pytest.fixture
def suite(candidate):
    spec = spec_from_file_location("container_suite", ROOT / "tests/acceptance/container_suite.py")
    runner = module_from_spec(spec)
    spec.loader.exec_module(runner)
    runner.subprocess = Mock()
    runner.subprocess.PIPE = subprocess.PIPE
    runner.venv = Mock()
    source, _ = candidate
    for name in runner.SUITE_DATA:
        path = source / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(name, encoding="utf-8")
    return runner


def test_mismatch_stops_regression_before_copy_or_install(candidate, suite, tmp_path):
    source, _ = candidate
    wheel = tmp_path / "old.whl"
    owned = tmp_path / "owned"
    suite.subprocess.run.side_effect = subprocess.CalledProcessError(1, "verify_candidate")
    with pytest.raises(subprocess.CalledProcessError):
        suite.run_suite(source, wheel, owned, tmp_path)
    suite.subprocess.run.assert_called_once_with(
        [sys.executable, "-I", "-B", str(source / "docker/verify_candidate.py"), "--wheel", str(wheel)],
        check=True, stdout=subprocess.PIPE,
    )
    assert not owned.exists()
    suite.venv.create.assert_not_called()
    suite.subprocess.call.assert_not_called()


def inventory(packages, sha256="1" * 64):
    return {"python": "3.13.8", "wheel_sha256": sha256, "launcher_sha256": "3" * 64, "packages": packages}


def report(data):
    return subprocess.CompletedProcess([], 0, stdout=json.dumps(data).encode())


def regression_reports():
    runtime = inventory([{"name": "uvicorn", "version": "0.41.0"},
                         {"name": "h11", "version": "0.16.0"},
                         {"name": "huggingface_hub", "version": "1.7.1"}])
    client = inventory([{"name": "localrag", "version": "0.10.0"}])
    client["launcher_sha256"] = "4" * 64  # The separate venv has a different interpreter path.
    regression = inventory([*runtime["packages"], {"name": "pytest", "version": "9.1.1"},
                            {"name": "pluggy", "version": "1.6.0"}])
    runtime["product_inputs"] = {"web/static/js/main.js": hashlib.sha256(b"web/static/js/main.js").hexdigest()}
    regression["product_inputs"] = dict(runtime["product_inputs"])
    return runtime, client, regression


@pytest.mark.parametrize("reason", ["missing", "changed", "shadow", "wheel", "launcher", "python", "pytest", "image", "asset"])
def test_drift_after_tool_install_stops_before_pytest(candidate, suite, tmp_path, reason):
    source, _ = candidate
    runtime, client, regression = regression_reports()
    packages = regression["packages"]
    if reason == "missing":
        packages.pop(1)
    if reason == "changed":
        packages[1] = {"name": "h11", "version": "0.17.0"}
    if reason == "shadow":
        packages.append({"name": "HuggingFace-Hub", "version": "2.0.0"})
    if reason == "wheel":
        regression["wheel_sha256"] = "2" * 64
    if reason == "launcher":
        regression["launcher_sha256"] = "5" * 64
    if reason == "python":
        regression["python"] = "3.13.9"
    if reason == "pytest":
        packages[3] = {"name": "pytest", "version": "9.2.0"}
    if reason == "asset":
        regression["product_inputs"]["web/static/js/main.js"] = "0" * 64
    last = subprocess.CalledProcessError(1, "verify") if reason == "image" else report(regression)
    suite.subprocess.run.side_effect = [report(runtime), None, report(client), None, last]
    with pytest.raises(subprocess.CalledProcessError if reason == "image" else ValueError):
        suite.run_suite(source, tmp_path / "input.whl", tmp_path / "owned", tmp_path)
    suite.subprocess.call.assert_not_called()
    assert not (tmp_path / "linux-junit.xml").exists()
    assert json.loads((tmp_path / "runtime-packages.json").read_bytes())["packages"] == runtime["packages"]
    if reason != "image":
        assert json.loads((tmp_path / "regression-packages.json").read_bytes())["packages"] == packages


@pytest.mark.parametrize("name", [
    "tests/test_second.py", "tests/test_extra.py", "scripts/check.py", "docker/verify_candidate.py", "pytest.ini",
    "eval/rag_eval_extended.json", "eval/benchmarks/rag_eval_extended.v2.json",
    "eval/benchmarks/rag_eval_extended.v2.manifest.json", ".gitlab-ci.yml", ".gitattributes",
    ".env.example", ".env.qwen4.example", "docker-compose.yml", "docker-compose.web.gpu.yml", "docker-compose.dev.yml",
    "Dockerfile", ".gitignore", ".dockerignore", "docker-compose.server.yml", "docker-compose.server.gpu.yml",
    "docker-compose.server.restore.yml",
    ".env.server.example", ".public-mirrorignore", "docs/server/linux-nas.ru.md", "Readme.md",
    "Readme.ru.md", "docs/server/web-v2-evaluation.md", "docs/server/server-v1-evaluation.md",
    "config/client.example.json", "deploy/platform-delivery/platform-delivery-baseline.json",
    "artifacts/ops-observability/setup/fixtures/2026-06-06-expected-gitlab-issue.json",
])
def test_changed_test_inputs_stop_before_copied_verifier(candidate, suite, tmp_path, name):
    source, _ = candidate
    owned = tmp_path / "owned"
    runtime, client, regression = regression_reports()
    if name != "tests/test_extra.py":
        (source / name).parent.mkdir(parents=True, exist_ok=True)
        (source / name).write_bytes(b"fixture")

    def operations():
        yield report(runtime)
        yield None
        yield report(client)
        if name == "tests/test_second.py":
            (owned / name).unlink()
        else:
            (owned / name).write_bytes(b"changed")
        yield None
        yield report(regression)

    suite.subprocess.run.side_effect = operations()
    with pytest.raises(ValueError, match=name):
        suite.run_suite(source, tmp_path / "input.whl", owned, tmp_path)
    assert suite.subprocess.run.call_count == 4
    suite.subprocess.call.assert_not_called()


def test_regression_copies_only_verified_code_and_test_inputs(candidate, suite, tmp_path):
    source, _ = candidate
    owned = tmp_path / "owned"
    private = (".env.local", "config/alice-client.json", "artifacts/raw-results.json", "docs/private/log.md",
               "eval/unpublished-answers.json", "tests/secrets/fixture.py", "scripts/credentials.json",
               "openspec/changes/private/tasks.md", ".agents/skills/internal/SKILL.md")
    for name in private:
        path = source / name
        path.parent.mkdir(exist_ok=True, parents=True)
        path.write_bytes(b"private fixture")
    runtime, client, regression = regression_reports()
    suite.subprocess.run.side_effect = [report(runtime), None, report(client), None, report(regression)]
    suite.subprocess.call.return_value = 0
    assert suite.run_suite(source, tmp_path / "input.whl", owned, tmp_path) == 0
    data = json.loads((tmp_path / "runtime-packages.json").read_bytes())
    expected = data["product_inputs"].keys() | data["suite_inputs"].keys()
    assert set(private).isdisjoint(expected)
    assert {"web/static/js/main.js", "tests/test_first.py", "docker/verify_candidate.py",
            "eval/benchmarks/rag_eval_extended.v2.manifest.json", ".env.server.example",
            "eval/benchmarks/rag_eval_extended.v3.json", "eval/benchmarks/rag_eval_extended.v3.manifest.json"} <= expected
    assert {p.relative_to(owned).as_posix() for p in owned.rglob("*") if p.is_file()} == expected
    assert all((source / name).read_bytes() == b"private fixture" for name in private)


def test_shared_entrypoint_must_match_both_inventories(candidate, suite, tmp_path):
    source, _ = candidate
    runtime, _, _ = regression_reports()
    runtime["product_inputs"]["docker/server-entrypoint.py"] = "0" * 64
    suite.subprocess.run.return_value = report(runtime)
    owned = tmp_path / "owned"
    with pytest.raises(ValueError, match="docker/server-entrypoint.py"):
        suite.run_suite(source, tmp_path / "input.whl", owned, tmp_path)
    assert not owned.exists()
    suite.venv.create.assert_not_called()
    suite.subprocess.call.assert_not_called()


def test_copy_stops_before_install_if_input_changed_during_copy(candidate, suite, tmp_path, monkeypatch):
    source, _ = candidate
    runtime, _, _ = regression_reports()
    suite.subprocess.run.return_value = report(runtime)
    original = shutil.copy2

    def change_file(src, dest):
        original(src, dest)
        if dest.name == "docker-compose.server.yml":
            dest.write_bytes(b"fixture changed while copying")

    monkeypatch.setattr(shutil, "copy2", change_file)
    with pytest.raises(ValueError, match="docker-compose.server.yml"):
        suite.run_suite(source, tmp_path / "input.whl", tmp_path / "owned", tmp_path)
    suite.venv.create.assert_not_called()
    suite.subprocess.run.assert_called_once()
    suite.subprocess.call.assert_not_called()


def test_copy_refuses_inputs_outside_source(candidate, suite, tmp_path):
    source, _ = candidate
    foreign = tmp_path / "unrelated.txt"
    foreign.write_bytes(b"untouched")
    for i, name in enumerate(("../unrelated.txt", str(foreign))):
        owned = tmp_path / f"owned-{i}"
        with pytest.raises(ValueError, match="Expected regular regression input"):
            suite.copy_inputs(source, owned, {"product_inputs": {name: "fixture"}, "suite_inputs": {}})
        assert not list(owned.iterdir())
    assert foreign.read_bytes() == b"untouched"


@pytest.mark.parametrize("name", ["eval/benchmarks/rag_eval_extended.v2.manifest.json", "docker/verify_candidate.py"])
def test_missing_regression_input_stops_before_verification_or_copy(candidate, suite, tmp_path, name):
    source, _ = candidate
    (source / name).unlink()
    runtime, _, _ = regression_reports()
    suite.subprocess.run.return_value = report(runtime)
    owned = tmp_path / "owned"
    with pytest.raises(FileNotFoundError, match=Path(name).name):
        suite.run_suite(source, tmp_path / "input.whl", owned, tmp_path)
    assert not owned.exists()
    suite.venv.create.assert_not_called()
    suite.subprocess.run.assert_not_called()
    suite.subprocess.call.assert_not_called()


@pytest.mark.parametrize("stage", ["image-check", "client-install"])
def test_changed_verifier_stops_before_client_report(candidate, suite, tmp_path, stage):
    source, _ = candidate
    owned = tmp_path / "owned"
    runtime, client, regression = regression_reports()

    def operations():
        if stage == "image-check":
            (source / "docker/verify_candidate.py").write_bytes(b"second revision")
        yield report(runtime)
        if stage == "client-install":
            (owned / "docker/verify_candidate.py").write_bytes(b"changed after copy")
        yield None
        yield report(client)
        yield None
        yield report(regression)

    suite.subprocess.run.side_effect = operations()
    with pytest.raises(ValueError, match="docker/verify_candidate.py"):
        suite.run_suite(source, tmp_path / "input.whl", owned, tmp_path)
    assert suite.subprocess.run.call_count == (1 if stage == "image-check" else 2)
    assert not (tmp_path / "client-packages.json").exists()
    suite.subprocess.call.assert_not_called()


def test_installed_client_ignores_host_edits_after_copy(candidate, suite, tmp_path):
    source, _ = candidate
    owned = tmp_path / "owned"
    runtime, client, regression = regression_reports()
    module = "localrag/cli.py"
    digest = hashlib.sha256((source / module).read_bytes()).hexdigest()
    runtime["product_inputs"][module] = regression["product_inputs"][module] = digest

    def operations():
        yield report(runtime)
        (source / "docker/verify_candidate.py").unlink()
        (source / module).write_bytes(b"next release")
        yield None
        yield report(client)
        yield None
        yield report(regression)

    suite.subprocess.run.side_effect = operations()
    suite.subprocess.call.return_value = 0
    assert suite.run_suite(source, tmp_path / "input.whl", owned, tmp_path) == 0
    installed = Path(suite.subprocess.run.call_args_list[2].args[0][3])
    assert installed == owned / "docker/verify_candidate.py"
    assert installed.read_bytes() == b"docker/verify_candidate.py"
    assert (installed.parents[1] / module).read_bytes() == b"localrag/cli.py"


def test_existing_client_directory_is_neither_reused_nor_cleared(candidate, suite, tmp_path):
    source, _ = candidate
    old = tmp_path / "localrag-client"
    old.mkdir()
    (old / "sentinel").write_bytes(b"keep")
    suite.subprocess.run.return_value = report({**inventory([]), "product_inputs": {}})
    with pytest.raises(FileExistsError):
        suite.run_suite(source, tmp_path / "input.whl", tmp_path / "owned", tmp_path)
    assert (old / "sentinel").read_bytes() == b"keep"
    suite.venv.create.assert_not_called()
    suite.subprocess.run.assert_called_once()
    suite.subprocess.call.assert_not_called()


@pytest.mark.parametrize("reason", ["install", "origin", "report"])
def test_stale_client_stops_before_test_dependencies_or_regression(candidate, suite, tmp_path, reason):
    source, _ = candidate
    error = subprocess.CalledProcessError(1, "install" if reason == "install" else "verify")
    calls = [report({**inventory([]), "product_inputs": {}}), error if reason == "install" else None,
             error if reason == "origin" else report(inventory([], "2" * 64))]
    suite.subprocess.run.side_effect = calls
    with pytest.raises(ValueError if reason == "report" else subprocess.CalledProcessError):
        suite.run_suite(source, tmp_path / "input.whl", tmp_path / "owned", tmp_path)
    baseline = json.loads((tmp_path / "runtime-packages.json").read_bytes())
    assert baseline.pop("suite_inputs") == suite.suite_inputs(source)
    assert baseline == {**inventory([]), "product_inputs": {}}
    assert not (tmp_path / "client-packages.json").exists()
    assert not any("pytest==9.1.1" in call.args[0] for call in suite.subprocess.run.call_args_list)
    suite.subprocess.call.assert_not_called()


@pytest.mark.parametrize("old", ["localrag-tests", "regression-packages.json", "linux-junit.xml"])
def test_previous_regression_evidence_is_never_replaced(candidate, suite, tmp_path, old):
    source, _ = candidate
    sentinel = tmp_path / old
    if old == "localrag-tests":
        sentinel.mkdir()
        sentinel = sentinel / "keep"
    sentinel.write_bytes(b"previous")
    runtime, client, regression = regression_reports()
    suite.subprocess.run.side_effect = [report(runtime), None, report(client), None, report(regression)]
    with pytest.raises(FileExistsError):
        suite.run_suite(source, tmp_path / "input.whl", tmp_path / "owned", tmp_path)
    assert sentinel.read_bytes() == b"previous"
    suite.subprocess.call.assert_not_called()


def test_regression_uses_verified_wheel_and_empty_corpus(candidate, suite, tmp_path, monkeypatch):
    source, _ = candidate
    wheel = tmp_path / "current.whl"
    owned = tmp_path / "owned"
    for name in ("files/private.txt", "secrets/keys.json", ".env.server", "server_profile.json", ".env.server.example"):
        path = source / name
        path.parent.mkdir(exist_ok=True)
        path.write_bytes(b"fixture")
    monkeypatch.setenv("LOCALRAG_NONROOT_DELIVERY_TEST", "1")
    monkeypatch.setenv("PYTHONPATH", "/backend")
    monkeypatch.setenv("PYTEST_ADDOPTS", "-k test_first")
    monkeypatch.setenv("PYTEST_PLUGINS", "unrelated")
    monkeypatch.setenv("PIP_TARGET", "/old-target")
    monkeypatch.setenv("PIP_PREFIX", "/old-root")
    suite.subprocess.call.return_value = 7
    runtime, client, regression = regression_reports()
    suite.subprocess.run.side_effect = [report(runtime), None, report(client), None, report(regression)]
    assert suite.run_suite(source, wheel, owned, tmp_path) == 7
    baseline = json.loads((tmp_path / "runtime-packages.json").read_bytes())
    actual = json.loads((tmp_path / "regression-packages.json").read_bytes())
    files = baseline.pop("suite_inputs")
    assert actual.pop("suite_inputs") == files
    assert files["tests/test_first.py"] == hashlib.sha256((source / "tests/test_first.py").read_bytes()).hexdigest()
    assert baseline == runtime and actual == regression
    assert json.loads((tmp_path / "client-packages.json").read_bytes()) == client
    assert list((owned / "files").iterdir()) == []
    assert not any((owned / p).exists() for p in ("secrets", ".env.server", "server_profile.json"))
    assert (owned / ".env.server.example").exists() and (source / "files/private.txt").exists()
    check, install, installed, tooling, recheck = suite.subprocess.run.call_args_list
    client_dir = tmp_path / "localrag-client"
    test_dir = tmp_path / "localrag-tests"
    test_python = str(test_dir / "bin/python")
    assert list(client_dir.iterdir()) == []
    assert suite.venv.create.call_count == 2
    suite.venv.create.assert_any_call(client_dir, with_pip=True, system_site_packages=False)
    suite.venv.create.assert_any_call(test_dir, with_pip=False, system_site_packages=True)
    assert install.args[0][:6] == [str(client_dir / "bin/python"), "-I", "-m", "pip", "--isolated", "install"]
    assert check.args[0][-2:] == ["--wheel", str(wheel)]
    assert install.args[0][-3:] == ["--no-index", "--no-deps", wheel.as_uri() + "#sha256=" + "1" * 64]
    assert installed.args[0] == [install.args[0][0], "-I", "-B", str(owned / "docker/verify_candidate.py"),
                                 "--installed-client-sha256", "1" * 64]
    assert tooling.args[0][-1] == "pytest==9.1.1"
    assert tooling.args[0][:4] == [test_python, "-I", "-m", "pip"]
    assert "--require-virtualenv" in tooling.args[0]
    assert "PIP_TARGET" not in tooling.kwargs["env"] and "PIP_PREFIX" not in tooling.kwargs["env"]
    assert recheck.args[0] == [test_python, "-I", "-B", str(owned / "docker/verify_candidate.py"),
                               "--wheel", str(wheel)]
    invocation = suite.subprocess.call.call_args
    assert invocation.args[0][:4] == [test_python, "-I", "-m", "pytest"]
    assert f"--junitxml={tmp_path / 'linux-junit.xml'}" in invocation.args[0]
    assert invocation.kwargs["cwd"] == owned
    assert f"--basetemp={owned / 'temp/regression'}" in invocation.args[0]
    env = invocation.kwargs["env"]
    assert env["INDEX_PATH"] == str(owned / "temp/regression-index")
    assert "PYTEST_ADDOPTS" not in env and "PYTEST_PLUGINS" not in env
    assert env["PYTEST_DISABLE_PLUGIN_AUTOLOAD"] == "1"
    assert "LOCALRAG_NONROOT_DELIVERY_TEST" not in env and "PYTHONPATH" not in env
    assert env["LOCALRAG_MODE"] == "web" and env["LOCALRAG_RUN_MANAGED_ACCEPTANCE"] == "1"
    assert env["LOCALRAG_DOCS_ROOT"] == env["DOCS_PATH"] == str(owned / "files")
    assert env["LOCALRAG_INSTALLED_CLIENT_PYTHON"] == install.args[0][0]
    assert env["LOCALRAG_TEST_INSTALLED_CLI"] == str(client_dir / "bin/localrag")
