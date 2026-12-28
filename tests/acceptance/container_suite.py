"""Run independent acceptance in the final runtime image, with a clean CLI venv.

Mount this checkout read-only at /workspace and an owned output dir at /evidence.
This runner changes neither the runtime image nor the repository's CI gates.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import venv


PYTEST_VERSION = "9.1.1"
VERIFIER = "docker/verify_candidate.py"
# Non-code inputs read by the offline suite. Keep the list explicit: eval/,
# artifacts/ and config/ can also contain private answers and operator files.
SUITE_DATA = (
    "pytest.ini", ".gitattributes", ".gitlab-ci.yml", ".gitignore", ".dockerignore", ".public-mirrorignore",
    ".env.example", ".env.qwen4.example", "docker-compose.yml", "docker-compose.web.gpu.yml", "docker-compose.dev.yml",
    "Dockerfile", ".env.server.example", "docker-compose.server.yml", "docker-compose.server.gpu.yml",
    "docker-compose.server.pc.yml", "docker-compose.server.subnet.yml", "docker-compose.server.restore.yml",
    "docker-compose.server.ollama-models.yml", "docker-compose.server.e5.yml",
    "eval/rag_eval_extended.json", "eval/benchmarks/rag_eval_extended.v2.json",
    "eval/benchmarks/rag_eval_extended.v2.manifest.json",
    "eval/benchmarks/rag_eval_extended.v3.json", "eval/benchmarks/rag_eval_extended.v3.manifest.json",
    "Readme.md", "Readme.ru.md", "Readme.nl.md", "Readme.he.md", "Readme.zh.md", "RELEASE.md",
    "RELEASE_NOTES_v0.11.1.md", "assets/screenshots/localrag-home-en.png", "config/client.example.json",
    "docs/server-api-cli-concept.ru.md", "docs/server/api-v1-contract.md", "docs/server/linux-nas.ru.md",
    "docs/server/server-v1-evaluation.md", "docs/server/web-v2-evaluation.md",
    "docs/server/benchmark-v2-contract.md", "docs/server/publication-readiness.md",
    "deploy/coolify/localrag.env.example", "deploy/platform-delivery/platform-delivery-baseline.json",
    "tests/kiwi_sync_mapping.json",
    "artifacts/ops-observability/setup/2026-06-06-uptime-kuma-monitor-plan.json",
    "artifacts/ops-observability/setup/2026-06-06-graylog-event-definitions.json",
    "artifacts/ops-observability/setup/2026-06-06-mayalerts-gitlab-routing.json",
    "artifacts/ops-observability/setup/fixtures/2026-06-06-mayalerts-dry-run-event.json",
    "artifacts/ops-observability/setup/fixtures/2026-06-06-expected-gitlab-issue.json",
)
IGNORE = shutil.ignore_patterns(
    ".git", "temp", "build", "dist", "__pycache__", "*.egg-info", ".venv*",
    ".pytest_cache", "vectorstore", "hf_cache", "*.log", "files", "secrets",
    ".env", ".env.server", "*.key", "server_profile.json",
)


def input_file(root, name):
    relative = Path(name)
    path = root / relative
    if (relative.anchor or ".." in relative.parts or path.resolve(strict=True) != path or not path.is_file()):
        raise ValueError(f"Expected regular regression input at {name}")
    return path


def suite_inputs(root):
    """Track test collection, helpers and data separately from the verified product."""
    root = root.resolve(strict=True)
    paths = {*SUITE_DATA, VERIFIER}
    for folder in ("tests", "scripts", "docker"):
        for directory, dirs, names in os.walk(root / folder, onerror=raise_walk_error):
            ignored = IGNORE(directory, dirs + names)
            dirs[:] = [name for name in dirs if name not in ignored]
            paths.update((Path(directory) / name).relative_to(root).as_posix() for name in names
                         if name not in ignored and name.endswith((".py", ".sh", ".ps1", ".yml", ".yaml")))
    return {name: hashlib.sha256(input_file(root, name).read_bytes()).hexdigest() for name in sorted(paths)}


def copy_inputs(root, owned, runtime):
    """Never copy the entire host checkout into the writable test environment."""
    root = root.resolve(strict=True)
    expected = runtime["product_inputs"] | runtime["suite_inputs"]
    for name in runtime["product_inputs"].keys() & runtime["suite_inputs"].keys():
        if expected[name] != runtime["product_inputs"][name]:
            raise ValueError(f"Regression inputs differ from candidate at {name}")
    owned.mkdir(mode=0o700)
    for name in sorted(expected):
        src = input_file(root, name)
        dest = owned / name
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dest)
        check_file(dest, name, expected[name])


def check_file(path, name, digest):
    if hashlib.sha256(path.read_bytes()).hexdigest() != digest:
        raise ValueError(f"Regression inputs differ from candidate at {name}")


def raise_walk_error(error):
    raise error


def package_versions(report):
    versions = {}
    for package in report["packages"]:
        name = re.sub(r"[-_.]+", "-", package["name"]).lower()
        if name in versions:
            raise ValueError(f"Multiple distributions for {name}")
        versions[name] = package["version"]
    return versions


def check_regression_environment(runtime, regression):
    for field in ("python", "wheel_sha256", "launcher_sha256"):
        if runtime[field] != regression[field]:
            raise ValueError(f"Regression differs from runtime at {field}")
    check_inputs(runtime["product_inputs"], regression["product_inputs"])
    actual = package_versions(regression)
    for name, version in package_versions(runtime).items():
        if actual.get(name) != version:
            raise ValueError(f"Regression differs from runtime at package {name}")
    if actual.get("pytest") != PYTEST_VERSION:
        raise ValueError("Unexpected pytest version")


def check_inputs(expected, copied):
    for name in sorted(copied.keys() | expected.keys()):
        if copied.get(name) != expected.get(name):
            raise ValueError(f"Regression inputs differ from candidate at {name}")


def runtime_report(python, root, wheel):
    check = subprocess.run([python, "-I", "-B", str(root / VERIFIER),
                            "--wheel", str(wheel)], check=True, stdout=subprocess.PIPE)
    return json.loads(check.stdout)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--wheel", required=True, type=Path)
    args = parser.parse_args()
    root = Path(__file__).resolve().parents[2]
    return run_suite(root, args.wheel.resolve(strict=True), Path("/tmp/localrag-checkout"))


def run_suite(root, wheel, owned, evidence=Path("/evidence")):
    junit = evidence / "linux-junit.xml"
    if junit.exists() or junit.is_symlink():
        raise FileExistsError(junit)
    # Compare the copy against the verifier recorded before its first use.
    inputs = suite_inputs(root)
    runtime = runtime_report(sys.executable, root, wheel)
    digest = runtime["wheel_sha256"]
    runtime["suite_inputs"] = inputs
    # Keep the pre-test environment separate from pytest's dependencies.
    with (evidence / "runtime-packages.json").open("x", encoding="utf-8") as file:
        json.dump(runtime, file, indent=2)
    # Legacy subprocess startup configures an app/localrag.log FileHandler.
    # Keep the host mount immutable and give those processes an owned clone.
    copy_inputs(root, owned, runtime)
    root = owned
    # venv.create reuses existing directories, including old site-packages.
    client_dir = owned.parent / "localrag-client"
    client_dir.mkdir(mode=0o700)
    venv.create(client_dir, with_pip=True, system_site_packages=False)
    client = str(client_dir / "bin/python")
    subprocess.run([client, "-I", "-m", "pip", "--isolated", "install", "--no-index", "--no-deps",
                    wheel.as_uri() + "#sha256=" + digest], check=True)
    # The verifier resolves VERSION and localrag/ relative to its own path.
    # Use the same snapshot as pytest, even if the host checkout has moved on.
    verifier = input_file(root, VERIFIER)
    check_file(verifier, VERIFIER, inputs[VERIFIER])
    installed = subprocess.run([client, "-I", "-B", str(verifier), "--installed-client-sha256", digest],
                               check=True, stdout=subprocess.PIPE)
    report = json.loads(installed.stdout)
    if report["wheel_sha256"] != digest:
        raise ValueError("Client installation does not match the pre-test wheel")
    with (evidence / "client-packages.json").open("x", encoding="utf-8") as file:
        json.dump(report, file, indent=2)
    # Expose image packages without replacing them. Reuse its pip to avoid a
    # second pip distribution taking precedence over the runtime installation.
    test_dir = owned.parent / "localrag-tests"
    test_dir.mkdir(mode=0o700)
    venv.create(test_dir, with_pip=False, system_site_packages=True)
    test_python = str(test_dir / "bin/python")
    env = {k: v for k, v in os.environ.items() if not k.startswith(("LOCALRAG_", "PYTEST_"))
           and k not in {"PYTHONPATH", "PIP_TARGET", "PIP_PREFIX", "PIP_ROOT", "PIP_USER", "PIP_PYTHON"}}
    env["PYTHONNOUSERSITE"] = "1"
    env["PYTEST_DISABLE_PLUGIN_AUTOLOAD"] = "1"
    subprocess.run([test_python, "-I", "-m", "pip", "--require-virtualenv", "install",
                    "--no-user", f"pytest=={PYTEST_VERSION}"],
                   env=env, check=True)
    copied = suite_inputs(root)
    check_inputs(runtime["suite_inputs"], copied)
    # Recheck the exact copy, interpreter, installed application and wheel
    # used by the suite, including any transitive dependency shadowed by pip.
    regression = runtime_report(test_python, root, wheel)
    regression["suite_inputs"] = copied
    with (evidence / "regression-packages.json").open("x", encoding="utf-8") as file:
        json.dump(regression, file, indent=2)
    check_regression_environment(runtime, regression)
    # pytest clears --basetemp. Use a new private parent under the owned copy.
    scratch = root / "temp"
    scratch.mkdir(mode=0o700)
    corpus = root / "files"
    corpus.mkdir()
    env.update({
        "LOCALRAG_MODE": "web",
        "DOCS_PATH": str(corpus), "PDF_PATH": str(corpus), "HOST_DOCS_PATH": str(corpus),
        "LOCALRAG_DOCS_ROOT": str(corpus),
        "LOCALRAG_RUN_MANAGED_ACCEPTANCE": "1",
        "LOCALRAG_INSTALLED_CLIENT_PYTHON": client,
        "LOCALRAG_TEST_INSTALLED_CLI": str(client_dir / "bin/localrag"),
        "SKIP_INDEX_BOOTSTRAP": "1", "LOCALRAG_SKIP_STARTUP": "1",
        "OLLAMA_BASE_URL": "http://127.0.0.1:9",
        "INDEX_PATH": str(scratch / "regression-index"),
        "PYTHONIOENCODING": "utf-8", "GRADIO_ANALYTICS_ENABLED": "False",
        "HF_HUB_OFFLINE": "1", "TRANSFORMERS_OFFLINE": "1",
    })
    return subprocess.call([
        test_python, "-I", "-m", "pytest", "-q", "-rs", "-p", "no:cacheprovider",
        f"--basetemp={scratch / 'regression'}", f"--junitxml={junit}",
    ], cwd=root, env=env)


if __name__ == "__main__":
    raise SystemExit(main())
