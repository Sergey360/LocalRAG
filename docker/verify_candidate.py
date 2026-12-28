"""Check the code actually delivered, without importing LocalRAG or its ML stack."""
import argparse
import base64
import configparser
import csv
from email.parser import BytesParser
import hashlib
from importlib import metadata
import io
import ipaddress
import json
import os
from pathlib import Path, PurePosixPath, PureWindowsPath
import re
import shutil
import stat
import sys
import sysconfig
from zipfile import ZipFile


IMAGE_ROOT = Path("/app")
APP_ROOT_FILES = {"main.py", "VERSION"}
CHECKOUT_ONLY = {"app/Dockerfile", "app/app_new.py"}
KEY_FILE = "/run/secrets/localrag_api_keys"
E5_MODEL = "intfloat/multilingual-e5-large"
E5_MOUNT = "/data/hf_cache/hub/models--intfloat--multilingual-e5-large"
BOOTSTRAP_CAPABILITIES = {"CHOWN", "DAC_OVERRIDE", "FOWNER", "SETGID", "SETUID"}


def verify_server_privileges(host):
    """Check the bootstrap policy before any process gets access to the volumes."""
    added, options = host.get("CapAdd"), host.get("SecurityOpt")
    if (host.get("Privileged") is not False or host.get("CapDrop") != ["ALL"]
            or not isinstance(added, list) or not isinstance(options, list)
            or not all(isinstance(item, str) for item in added + options)):
        raise ValueError("Unexpected server privileges")

    # Engine can normalize capability names. Compose and inspect may use ':' or '='.
    caps = {name.upper().removeprefix("CAP_") for name in added}
    flags = [opt for opt in options if opt.startswith("no-new-privileges")]
    if (caps != BOOTSTRAP_CAPABILITIES or len(flags) != 1
            or flags[0] not in {"no-new-privileges", "no-new-privileges:true", "no-new-privileges=true"}):
        raise ValueError("Unexpected server privileges")


def matches_source(source, expected):
    """Compare local paths without opening any path supplied by inspect."""
    if not isinstance(source, str) or not expected.is_absolute():
        return False
    if isinstance(expected, PureWindowsPath):
        # A local Desktop engine can expose the drive through a Linux path.
        mapped = re.fullmatch(r"/(?:run/desktop/mnt/host|host_mnt)/([A-Za-z])/(.+)", source)
        if mapped:
            source = f"{mapped[1]}:/{mapped[2]}"
        return PureWindowsPath(source) == expected
    return source == str(expected)


def verify_server_mounts(info, project, recovery_prefix, documents, keys, *, script=None, e5_cache=None):
    """Check both the disposable probes and the operator's restored container."""
    mounts = {m["Destination"]: m for m in info["Mounts"]}
    if len(mounts) != len(info["Mounts"]):
        raise ValueError("Duplicate mount destination")
    for name in ("home", "profile", "vectorstore", "logs", "hf_cache"):
        prefix = recovery_prefix if name in ("profile", "vectorstore") else ""
        mount = mounts.pop("/data/" + name, {})
        if (mount.get("Type") != "volume" or mount.get("RW") is not True
                or mount.get("Name") != f"{project}_{prefix}{name}"):
            raise ValueError(f"Unexpected volume for {name}")

    binds = {"/data/documents": documents, KEY_FILE: keys}
    if e5_cache is not None:
        binds[E5_MOUNT] = e5_cache
    if script is not None:
        destination, source = script
        binds[destination] = source
    for destination, source in binds.items():
        mount = mounts.pop(destination, {})
        if (mount.get("Type") != "bind" or mount.get("RW") is not False
                or not matches_source(mount.get("Source"), source)):
            raise ValueError(f"Expected read-only bind at {destination}")

    # Docker can list tmpfs separately. Kernel flags are checked inside the probe.
    staging = "/run/localrag"
    tmpfs = info["HostConfig"].get("Tmpfs") or {}
    entry = mounts.pop(staging, None)
    if (mounts or set(tmpfs) - {staging} or (not tmpfs and entry is None)
            or (entry is not None and (entry.get("Type") != "tmpfs" or entry.get("RW") is not True))):
        raise ValueError("Unexpected mounts or missing staging tmpfs")

    env = info["Config"]["Env"]
    if any(item.partition("=")[0] == "PYTHONPATH" for item in env):
        raise ValueError("Unexpected PYTHONPATH")
    for name, path in (("LOCALRAG_API_KEYS_FILE", KEY_FILE), ("LOCALRAG_DOCS_ROOT", "/data/documents"),
                       ("INDEX_PATH", "/data/vectorstore"), ("HF_HOME", "/data/hf_cache")):
        if [item for item in env if item.partition("=")[0] == name] != [f"{name}={path}"]:
            raise ValueError(f"Expected one mounted path for {name}")


def access_flag(value):
    # Match localrag.runtime.settings.boolean without importing the application.
    return {"1": True, "0": False, "true": True, "false": False}[value.lower()]


def restore_model_settings(default, allowed, embedding):
    # Mirror ServerSettings.from_env and ModelOperation without importing LocalRAG.
    # Preserve the order and exact aliases visible through /api/v1/models.
    names = tuple(dict.fromkeys(name.strip() for name in allowed.split(",") if name.strip()))
    if default not in names or any(
        not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,199}", name) for name in names
    ):
        raise ValueError
    # The index may refer to a local embedding path, not an Ollama tag.
    embedding = embedding.strip()
    if not embedding:
        raise ValueError
    return default, names, embedding


def check_restore_container(container, stream, env):
    """Compare one Docker inspect record with the operator's recovery inventory."""
    def unique_fields(pairs):
        obj = dict(pairs)
        if len(obj) != len(pairs):
            raise ValueError
        return obj

    error = "invalid_inventory"
    try:
        image = env["LOCALRAG_RESTORE_IMAGE_ID"]
        project, backup = env["COMPOSE_PROJECT_NAME"], env["LOCALRAG_RESTORE_SET"]
        # Select the host path format from the inventory, never from inspect.
        # All paths use the same format so containment checks remain meaningful.
        desktop = bool(re.match(r"^[A-Za-z]:[\\/]", env["RESTORE_EXPECTED_DOCUMENTS"]))

        def host_path(name):
            raw = env["RESTORE_EXPECTED_" + name]
            path = PureWindowsPath(raw) if desktop else PurePosixPath(raw)
            if not path.is_absolute() or ".." in path.parts:
                raise ValueError
            if desktop and not re.fullmatch(r"[A-Za-z]:", path.drive):
                raise ValueError
            return path

        documents = host_path("DOCUMENTS")
        keys = host_path("KEYS_FILE")
        # Compose overrides are inputs to the container being checked, not the inventory.
        address = ipaddress.ip_address(env.get("RESTORE_EXPECTED_BIND_ADDRESS", "127.0.0.1"))
        port = env.get("RESTORE_EXPECTED_PORT", "7860")
        expected_mode = env["RESTORE_EXPECTED_MODE"]
        if expected_mode not in {"server", "api-only"}:
            raise ValueError
        access = {f"LOCALRAG_{name}_ENABLED": access_flag(env[f"RESTORE_EXPECTED_{name}_ENABLED"])
                  for name in ("UI", "ADMIN", "DOCS", "METRICS")}
        access["LOCALRAG_AUTH_ENABLED"] = True
        # The stock service allows model changes. The read-only Ollama
        # overlay disables them independently of other admin operations.
        model_changes = access_flag(env.get("RESTORE_EXPECTED_MODEL_CHANGES_ENABLED", "1"))
        expected_ocr = env.get("RESTORE_EXPECTED_PDF_OCR", "0")
        if expected_ocr not in ("0", "1"):
            raise ValueError
        expected_models = restore_model_settings(
            env["RESTORE_EXPECTED_LLM_MODEL"], env["RESTORE_EXPECTED_ALLOWED_MODELS"],
            env["RESTORE_EXPECTED_EMBED_MODEL"])
        e5_cache = None
        if "RESTORE_EXPECTED_E5_CACHE" in env:
            e5_cache = host_path("E5_CACHE")
            if keys.is_relative_to(e5_cache) or expected_models[2] != E5_MODEL:
                raise ValueError
        if (not address.is_loopback or (address.version == 6 and address != ipaddress.IPv6Address("::1"))
                or not re.fullmatch(r"[1-9][0-9]{0,4}", port) or int(port) > 65535):
            raise ValueError
        if (not re.fullmatch(r"[a-f0-9]{64}", container) or not re.fullmatch(r"sha256:[a-f0-9]{64}", image)
                or not project or not backup or keys.is_relative_to(documents)):
            raise ValueError

        error = "invalid_inspect"
        data = stream.read(1024 * 1024 + 1)
        if len(data) > 1024 * 1024:
            raise ValueError
        records = json.loads(data.decode("utf-8"), object_pairs_hook=unique_fields)
        if not isinstance(records, list) or len(records) != 1:
            raise ValueError
        info = records[0]
        config, state, host = info["Config"], info["State"], info["HostConfig"]
        labels = config["Labels"]
        error = "container_mismatch"
        if (info["Id"] != container or info["Image"] != image
                or labels["com.docker.compose.project"] != project or labels["com.docker.compose.service"] != "localrag"
                or host["RestartPolicy"]["Name"] != "no" or info["RestartCount"] != 0
                or state["Status"] != "created" or state["Error"] or state["OOMKilled"]):
            raise ValueError

        def setting(key, *, default=None):
            entries = [item for item in config["Env"] if item.partition("=")[0] == key]
            if not entries and default is not None:
                return default
            (entry,) = entries
            return entry.partition("=")[2]

        mode = setting("LOCALRAG_MODE")
        if mode not in {"server", "api-only"}:
            raise ValueError
        if (config.get("WorkingDir") != "/app"
                or config["Entrypoint"] != ["python", "/app/docker/server-nonroot-entrypoint.py"]
                or config["Cmd"] != ["localrag", "serve", "--mode", mode, "--host", "0.0.0.0", "--port", "7860"]):
            raise ValueError

        # A shell override changes both Cmd and Env. Neither establishes the saved policy.
        error = "access_mismatch"
        if mode != expected_mode:
            raise ValueError
        for key, expected in access.items():
            if access_flag(setting(key)) != expected:
                raise ValueError
        if access_flag(setting("LOCALRAG_MODEL_CHANGES_ENABLED", default="1")) != model_changes:
            raise ValueError

        error = "model_mismatch"
        models = restore_model_settings(
            setting("LLM_MODEL"), setting("LOCALRAG_ALLOWED_MODELS"), setting("EMBED_MODEL"))
        if models != expected_models or setting("LOCALRAG_PDF_OCR", default="0") != expected_ocr:
            raise ValueError
        if e5_cache is not None and (setting("HF_HUB_OFFLINE") != "1" or setting("TRANSFORMERS_OFFLINE") != "1"):
            raise ValueError

        error = "privilege_mismatch"
        verify_server_privileges(host)

        # Before start, NetworkSettings.Ports may still be empty.
        error = "network_mismatch"
        binding = {"HostIp": str(address), "HostPort": port}
        # A Compose override can change where prompts go without changing the
        # network or port bindings. Ignore trailing slashes as the app does.
        if (host.get("NetworkMode") != f"{project}_backend"
                or host.get("PublishAllPorts") is not False
                or host.get("PortBindings") != {"7860/tcp": [binding]}
                or setting("OLLAMA_BASE_URL").rstrip("/") != "http://ollama:11434"):
            raise ValueError

        # Absent recovery inventory entries describe the original local providers.
        # Neither an API URL nor a credential from inspect is safe to print.
        for role in ("ANSWER", "EMBEDDING"):
            name = role + "_API_BASE_URL"
            actual = setting("LOCALRAG_" + name, default="")
            expected = env.get("RESTORE_EXPECTED_" + name, "")
            if actual.rstrip("/") != expected.rstrip("/") or bool(actual) != bool(expected):
                raise ValueError

        error = "mount_mismatch"
        verify_server_mounts(info, project, f"restore_{backup}_", documents, keys, e5_cache=e5_cache)
    except (AttributeError, KeyError, OSError, RecursionError, TypeError, ValueError):
        # Raw inspect data can include credentials, absolute paths and model settings.
        return {"ok": False, "error": error}
    return {"ok": True, "container_id": container, "image_id": image}


def unreadable_directory(error):
    raise error


def product_files(root):
    """Include shipped code and UI assets, never visit the index or model cache."""
    for package in ("localrag", "app", "web"):
        for folder, dirs, names in os.walk(root / package, onerror=unreadable_directory):
            dirs[:] = [d for d in dirs if d not in {"__pycache__", "vectorstore", "hf_cache"}]
            for name in names:
                path = Path(folder, name)
                relative = path.relative_to(root)
                if path.suffix == ".py" or relative.parts[1] in {"locales", "static", "templates"}:
                    yield relative.as_posix()


def application_files(source):
    # A full test checkout includes legacy files omitted by the root Docker build.
    return (set(product_files(source)) - CHECKOUT_ONLY) | APP_ROOT_FILES


def compare_files(expected, actual, read_expected, read_actual, label):
    for name in sorted(expected | actual):
        if name not in actual or name not in expected or read_expected(name) != read_actual(name):
            raise ValueError(f"{label} differs from candidate at {name}")


def verify_image(source, image, *, server):
    """Return hashes of the candidate bytes actually compared with the image."""
    verified = {}

    def candidate_bytes(name):
        data = (source / name).read_bytes()
        verified[name] = hashlib.sha256(data).hexdigest()
        return data

    fixed = ["pyproject.toml", "start_localrag.sh",
             "app/requirements.txt", "docker/server-entrypoint.py"]
    if server:
        fixed.append("docker/server-nonroot-entrypoint.py")
    for name in sorted(CHECKOUT_ONLY):
        if (image / name).is_symlink() or (image / name).exists():
            raise ValueError(f"Image contains checkout-only file at {name}")
    application = application_files(source)
    expected = application | set(fixed)
    actual = set(product_files(image)) | {n for n in (*fixed, *APP_ROOT_FILES) if (image / n).is_file()}
    compare_files(expected, actual, candidate_bytes, lambda n: (image / n).read_bytes(), "Image")
    requirements = image / "requirements.txt"
    if (not requirements.is_file()
            or hashlib.sha256(requirements.read_bytes()).hexdigest() != verified["app/requirements.txt"]):
        raise ValueError("Image differs from candidate at requirements.txt")
    if server and os.name == "posix":
        verify_service_files(image, application)

    # State files live on volumes and may not exist when the image is built.
    # Check only the links supplied by the image, never read their targets.
    links = {"server_profile.json": "/data/profile/server_profile.json"}
    if server:
        links.update({"localrag.log": "/data/logs/localrag.log", "app/localrag.log": "/data/logs/app.log"})
    for name, target in links.items():
        try:
            # Path.readlink normalizes away a trailing slash, which requires a directory.
            actual_target = os.readlink(image / name)
        except OSError:
            raise ValueError(f"Missing image symlink at {name}") from None
        if actual_target != target:
            raise ValueError(f"Unexpected image symlink at {name}")
    return verified


def verify_dependencies(source):
    for line in (source / "app/requirements.txt").read_text(encoding="utf-8-sig").splitlines():
        line = line.partition("#")[0].strip()
        if not line:
            continue
        requirement, operator, version = line.partition("==")
        name = requirement.partition("[")[0]
        try:
            installed = metadata.version(name)
        except metadata.PackageNotFoundError:
            installed = None
        if not operator or installed != version:
            raise ValueError(f"Server dependency differs from candidate at {name}")


def package_files(root):
    files = {path.relative_to(root).as_posix() for path in (root / "localrag").rglob("*.py")}
    if "localrag/cli.py" not in files:
        raise ValueError("Missing localrag/cli.py")
    return files


def check_metadata(info, version):
    if (info.get_all("Name") != ["localrag"] or info.get_all("Version") != [version]
            or info.get_all("Requires-Python") != [">=3.10"] or info.get_all("Requires-Dist")):
        raise ValueError("Unexpected LocalRAG metadata")


def service_permissions(info):
    # server-nonroot-entrypoint drops supplementary groups and runs as 10001:10001.
    shift = 6 if info.st_uid == 10001 else 3 if info.st_gid == 10001 else 0
    return (info.st_mode >> shift) & 0o7


def service_can_run(info):
    # Read and execute for a pip script, list and search for a directory.
    return service_permissions(info) & 0o5 == 0o5


def verify_service_files(root, files):
    # The build runs as root. Its successful read says nothing about UID 10001.
    directories = set()
    for name in sorted(files):
        relative = Path(name)
        for parent in reversed(relative.parents):
            if parent in directories:
                continue
            info = (root / parent).lstat()
            # Python's module finder also needs to list package directories.
            if not stat.S_ISDIR(info.st_mode) or not service_can_run(info):
                raise ValueError(f"Image directory unavailable to service user at {parent.as_posix()}")
            directories.add(parent)
        info = (root / relative).lstat()
        if not stat.S_ISREG(info.st_mode) or not (service_permissions(info) & 0o4):
            raise ValueError(f"Image file unavailable to service user at {name}")


def verify_launcher(dist, *, client):
    # pip generates this file at install time, outside the wheel. Compose
    # searches PATH, while the independent client tests use an absolute path.
    name = "localrag.exe" if os.name == "nt" else "localrag"
    command = Path(sysconfig.get_path("scripts")) / name if client else shutil.which(name)
    if not command:
        raise ValueError("Installed LocalRAG launcher missing from PATH")
    path = Path(command).absolute()
    if path.is_symlink() or not path.is_file() or not os.access(path, os.X_OK):
        raise ValueError("Missing or unusable installed LocalRAG launcher")
    if not client and os.name == "posix" and not service_can_run(path.stat()):
        raise ValueError("Installed LocalRAG launcher unavailable to service user")
    data = path.read_bytes()
    digest = hashlib.sha256(data)
    checksum = "sha256=" + base64.urlsafe_b64encode(digest.digest()).decode("ascii").rstrip("=")
    # Compare paths lexically. Never open a file chosen by a RECORD row.
    try:
        rows = csv.reader(io.StringIO(dist.read_text("RECORD") or "", newline=""), strict=True)
        matches = [row[1:] for row in rows if row and Path(row[0]).name == name
                   and Path(os.path.normpath(dist.locate_file(row[0]))) == path]
    except (csv.Error, UnicodeDecodeError):
        raise ValueError("Invalid installed LocalRAG launcher RECORD") from None
    if matches != [[checksum, str(len(data))]]:
        raise ValueError("Installed LocalRAG launcher differs from RECORD")
    return digest.hexdigest()


def verify_installed(source, *, wheel_sha256=None, server=False):
    # Run with python -I so the source checkout cannot mask the installation.
    dist = metadata.distribution("localrag")
    check_metadata(dist.metadata, (source / "VERSION").read_text().strip())
    scripts = [(ep.group, ep.name, ep.value) for ep in dist.entry_points]
    if scripts != [("console_scripts", "localrag", "localrag.cli:main")]:
        raise ValueError("Unexpected installed LocalRAG entry point")
    actual = dist.locate_file("")
    modules = package_files(source)
    compare_files(modules, package_files(actual),
                  lambda n: (source / n).read_bytes(), lambda n: (actual / n).read_bytes(), "Installed LocalRAG")
    if server and os.name == "posix":
        verify_service_files(actual, modules)
    if wheel_sha256 is not None:
        # Only the standalone client is installed from a wheel. Docker builds
        # the runtime package from a directory, with no archive hash.
        origin = json.loads(dist.read_text("direct_url.json") or "{}")
        archive = origin.get("archive_info", {})
        recorded = archive.get("hashes", {}).get("sha256")
        if recorded != wheel_sha256 or archive.get("hash", "sha256=" + recorded) != "sha256=" + recorded:
            raise ValueError("Installed LocalRAG wheel SHA-256 differs from verified input")
    return verify_launcher(dist, client=wheel_sha256 is not None)


def verify_record(archive, record):
    expected = set(archive.namelist())
    try:
        rows = csv.reader(io.StringIO(archive.read(record).decode("utf-8"), newline=""), strict=True)
        for row in rows:
            if len(row) != 3 or row[0] not in expected:
                raise ValueError("Invalid LocalRAG RECORD entry")
            name, checksum, size = row
            expected.remove(name)
            if name == record:
                if checksum or size:
                    raise ValueError("Invalid LocalRAG RECORD self entry")
                continue
            content = archive.read(name)
            encoded = base64.urlsafe_b64encode(hashlib.sha256(content).digest()).decode("ascii").rstrip("=")
            if checksum != "sha256=" + encoded or size != str(len(content)):
                raise ValueError(f"LocalRAG RECORD differs at {name}")
    except (csv.Error, UnicodeDecodeError):
        raise ValueError("Invalid LocalRAG RECORD data") from None
    if expected:
        raise ValueError("Incomplete LocalRAG RECORD")


def verify_wheel(source, wheel):
    version = (source / "VERSION").read_text().strip()
    if wheel.name != f"localrag-{version}-py3-none-any.whl":
        raise ValueError("Unexpected LocalRAG wheel filename")
    prefix = f"localrag-{version}.dist-info/"
    required = {prefix + name for name in ("METADATA", "WHEEL", "entry_points.txt", "RECORD")}
    allowed = required | {prefix + "top_level.txt"}
    # Hash exactly the bytes inspected here. pip will check this digest again.
    content = wheel.read_bytes()
    with ZipFile(io.BytesIO(content)) as archive:
        names = archive.namelist()
        if len(set(names)) != len(names) or not required <= set(names):
            raise ValueError("Invalid LocalRAG wheel inventory")
        compare_files(package_files(source), set(names) - allowed,
                      lambda n: (source / n).read_bytes(), archive.read, "Wheel")
        check_metadata(BytesParser().parsebytes(archive.read(prefix + "METADATA")), version)
        info = BytesParser().parsebytes(archive.read(prefix + "WHEEL"))
        if (info.get_all("Wheel-Version") != ["1.0"] or info.get_all("Root-Is-Purelib") != ["true"]
                or info.get_all("Tag") != ["py3-none-any"]):
            raise ValueError("Unexpected LocalRAG wheel format")
        entries = configparser.ConfigParser(interpolation=None)
        entries.optionxform = str
        try:
            entries.read_string(archive.read(prefix + "entry_points.txt").decode("utf-8"))
        except (configparser.Error, UnicodeDecodeError):
            raise ValueError("Invalid LocalRAG wheel entry point") from None
        if entries.sections() != ["console_scripts"] or dict(entries["console_scripts"]) != {"localrag": "localrag.cli:main"}:
            raise ValueError("Unexpected LocalRAG wheel entry point")
        verify_record(archive, prefix + "RECORD")
    return hashlib.sha256(content).hexdigest()


def environment_report(wheel_sha256, launcher_sha256):
    # Exclude package origins and pip settings, which can include private URLs.
    packages = sorted((dist.metadata["Name"], dist.version) for dist in metadata.distributions())
    return {"python": sys.version.split()[0], "wheel_sha256": wheel_sha256,
            "launcher_sha256": launcher_sha256,
            "packages": [{"name": name, "version": version} for name, version in packages]}


def main():
    parser = argparse.ArgumentParser()
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--server", action="store_true", help="Also check the nonroot image entrypoint")
    mode.add_argument("--wheel", type=Path, help="Verify the runtime and emit its pre-test inventory")
    mode.add_argument("--installed-client-sha256", help="Check the isolated client against the verified wheel")
    mode.add_argument("--restore-container", metavar="ID", help="Compare inspect JSON on stdin with the recovery inventory")
    args = parser.parse_args()
    if args.restore_container is not None:
        result = check_restore_container(args.restore_container, sys.stdin.buffer, os.environ)
        print(json.dumps(result))
        if not result["ok"]:
            raise SystemExit(1)
        return
    source = Path(__file__).resolve().parents[1]
    if args.installed_client_sha256 is not None:
        launcher = verify_installed(source, wheel_sha256=args.installed_client_sha256)
        print(json.dumps(environment_report(args.installed_client_sha256, launcher)))
        return
    product = verify_image(source, IMAGE_ROOT, server=args.server)
    verify_dependencies(source)
    launcher = verify_installed(source, server=args.server)
    if args.wheel:
        report = environment_report(verify_wheel(source, args.wheel), launcher)
        report["product_inputs"] = product
        print(json.dumps(report))


if __name__ == "__main__":
    main()
