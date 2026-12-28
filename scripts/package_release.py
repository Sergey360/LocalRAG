#!/usr/bin/env python3
"""Create a public release archive for LocalRAG from a git ref."""

from __future__ import annotations

import argparse
import fnmatch
import hashlib
import json
import re
import stat
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo


ROOT_DIR = Path(__file__).resolve().parent.parent
DEFAULT_DIST_DIR = ROOT_DIR / "dist"
FILTER_POLICY_PATH = ".public-mirrorignore"
SAFETY_POLICY = "public-v1"
EXCLUDE_DIR_NAMES = {
    ".git",
    ".pytest_cache",
    ".vscode",
    "__pycache__",
    "venv",
    "temp",
    "hf_cache",
    "dist",
    "vectorstore",
    ".venv",
    "tmp",
    "secrets",
    "logs",
    "artifacts",
    ".localrag",
    ".cache",
    ".codex",
    ".agents",
}
EXCLUDE_FILE_NAMES = {".env", ".gitlab-ci.yml", ".public-mirrorignore", ".netrc", "id_rsa", "id_ed25519",
                      "server_profile.json", "localrag-api-keys.json", "server-keys.json", "credentials.json",
                      "api-key", "client.json", "client-keys.json"}
EXCLUDE_SUFFIXES = {".pyc", ".pyo", ".log", ".key", ".pem", ".p12", ".pfx", ".kdbx", ".token", ".secret"}
PRIVATE_DOCUMENT_PATTERNS = {
    "docs/server/orchestration-*.md", "docs/server/completion-plan-*.md", "docs/server/integration-*.md",
    "docs/server/lifecycle-acceptance.md", "docs/server/*-progress.md", "docs/server/*-plan-*.md",
    "docs/server/*-evidence*.md", "docs/internal/*", "docs/private/*",
}
WINDOWS_DEVICE_NAMES = {"CON", "PRN", "AUX", "NUL", "CONIN$", "CONOUT$"} | {
    prefix + number for prefix in ("COM", "LPT") for number in "123456789¹²³"
}


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Package LocalRAG into a public release zip archive")
    parser.add_argument(
        "--dist-dir",
        type=Path,
        default=DEFAULT_DIST_DIR,
        help="Output directory for release artifacts",
    )
    parser.add_argument(
        "--source-ref",
        default="HEAD",
        help="Git ref to package, for example HEAD, origin/main, or v0.11.0",
    )
    return parser.parse_args()


def validate_public_path(value: str, *, pattern: bool = False) -> PurePosixPath:
    """Portable archive paths; policy supports ASCII root-relative '*' globs."""
    value = value.removesuffix("/")
    if (not value or value.startswith("/") or any(ord(c) < 32 or ord(c) == 127 for c in value)
            or any(c in value for c in '\\:"<>|') or any(p in {"", ".", ".."} for p in value.split("/"))
            or (not pattern and (".git" in value.lower().split("/") or any(c in value for c in "*?")))):
        raise ValueError("Unsafe public archive/policy path.")
    if pattern and (not value.isascii() or any(c in value for c in "?[]")):
        raise ValueError("Unsupported public policy pattern; only ASCII '*' globs are supported.")
    for component in value.split("/"):
        # Reject aliases; never trim/normalize them into apparently safe names.
        device = component.partition(".")[0].rstrip(" ").upper()
        if (component.endswith((".", " ")) or device in WINDOWS_DEVICE_NAMES
                or re.search(r"~[0-9]", component)):
            raise ValueError("Non-portable Windows archive/policy component.")
    return PurePosixPath(value)


def git_blob(source_sha: str, path: str, *, optional: bool = False) -> bytes:
    name = f"{source_sha}:{path}"
    if optional and subprocess.run(["git", "cat-file", "-e", name], cwd=ROOT_DIR,
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode:
        return b""
    return subprocess.check_output(["git", "show", name], cwd=ROOT_DIR)


def read_public_mirror_excludes(source_sha: str, policy: bytes | None = None) -> set[str]:
    if policy is None:
        policy = git_blob(source_sha, FILTER_POLICY_PATH, optional=True)
    if len(policy) > 65536:
        raise ValueError("Public filter policy exceeds the limit.")
    excludes: set[str] = set()
    for raw_line in policy.decode("utf-8").split("\n"):
        line = raw_line.strip(" \t\r\v\f")
        if not line or line.startswith("#"):
            continue
        validate_public_path(line, pattern=True)
        excludes.add(line.removesuffix("/"))
    return excludes


def should_exclude_relative(relative: Path, public_excludes: set[str]) -> bool:
    normalized = relative.as_posix()
    lower = normalized.lower()
    name = relative.name.lower()
    if any(part.lower() in EXCLUDE_DIR_NAMES for part in relative.parts):
        return True
    # Root runtime data is private; localrag/runtime is shipped product code.
    if relative.parts[0].lower() in {"runtime", "files"}:
        return True
    if any(fnmatch.fnmatchcase(normalized, pattern) for pattern in PRIVATE_DOCUMENT_PATTERNS):
        return True
    if name in EXCLUDE_FILE_NAMES or name.endswith("-client.json") or name.startswith(".coverage"):
        return True
    if ((name.startswith(".env.") or name.endswith(".env")) and not name.endswith(".example")):
        return True
    if relative.suffix.lower() in EXCLUDE_SUFFIXES:
        return True
    for exclude in public_excludes:
        if fnmatch.fnmatchcase(normalized, exclude) or any(
                fnmatch.fnmatchcase(parent.as_posix(), exclude) for parent in relative.parents if parent.as_posix() != "."):
            return True
    return False


def git_sha(source_ref: str) -> str:
    value = subprocess.check_output(
        ["git", "rev-parse", "--verify", "--end-of-options", f"{source_ref}^{{commit}}"],
        cwd=ROOT_DIR, text=True, encoding="utf-8", stderr=subprocess.DEVNULL,
    ).strip()
    if not re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", value):
        raise ValueError("Expected a full immutable commit SHA.")
    return value


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def build_manifest(
    version: str,
    archive_name: str,
    archive_sha256: str,
    files_added: list[str],
    source_ref: str,
    source_sha: str,
    policy: bytes,
) -> dict[str, object]:
    return {
        "name": "LocalRAG",
        "version": version,
        "archive": archive_name,
        "sha256": archive_sha256,
        "git_sha": source_sha,
        # git archive contains committed data only, even with a dirty checkout.
        "git_dirty": False,
        "source_ref": source_ref,
        "filter_policy": {"source_path": FILTER_POLICY_PATH, "sha256": hashlib.sha256(policy).hexdigest(),
                          "mandatory_safety_policy": SAFETY_POLICY},
        "created_at_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "files": files_added,
    }


def create_release_archive(archive_path: Path, source_ref: str, public_excludes: set[str]) -> list[str]:
    files_added: list[str] = []
    temp_archive_path: Path | None = None

    try:
        with tempfile.NamedTemporaryFile(suffix=".zip", delete=False) as handle:
            temp_archive_path = Path(handle.name)

        # Fix fallback text checkout policy; committed eol/-text rules still win.
        subprocess.run(
            ["git", "-c", "core.autocrlf=false", "-c", "core.eol=lf",
             "archive", "--format=zip", f"--output={temp_archive_path}", source_ref],
            cwd=ROOT_DIR,
            check=True,
        )

        with ZipFile(temp_archive_path, "r") as source_zip:
            members = sorted(source_zip.infolist(), key=lambda item: item.filename)
            for member in members:
                # zipfile normalizes separators and truncates NUL filenames on
                # Windows; inspect the original central-directory name first.
                validate_public_path(member.orig_filename)
                validate_public_path(member.filename)
                if stat.S_ISLNK(member.external_attr >> 16):
                    raise ValueError("Symbolic links are not supported in public release archives.")
            # Validate every member before creating the destination archive.
            with ZipFile(archive_path, "w", compression=ZIP_DEFLATED) as release_zip:
                for member in members:
                    if member.is_dir():
                        continue
                    relative = PurePosixPath(member.filename)
                    if should_exclude_relative(relative, public_excludes):
                        continue
                    # A filename alone makes zipfile emit 0600, which can leave
                    # root-owned application code unreadable after the UID drop.
                    # Git ZIPs may omit Unix attributes for non-executable files.
                    exported = ZipInfo(member.filename, member.date_time)
                    exported.create_system = 3  # Unix, including on Windows builders.
                    mode = 0o755 if (member.external_attr >> 16) & stat.S_IXUSR else 0o644
                    exported.external_attr = (stat.S_IFREG | mode) << 16
                    release_zip.writestr(exported, source_zip.read(member), compress_type=ZIP_DEFLATED)
                    files_added.append(member.filename)
    finally:
        if temp_archive_path is not None and temp_archive_path.exists():
            temp_archive_path.unlink()

    return files_added


def main() -> int:
    args = parse_args()
    source_ref = args.source_ref
    # Resolve once: later branch movement and working files cannot replace data.
    source_sha = git_sha(source_ref)
    version = git_blob(source_sha, "VERSION").decode("utf-8").strip()
    if not re.fullmatch(r"\d+\.\d+\.\d+(?:[-+][0-9A-Za-z.-]+)?", version):
        raise ValueError("Invalid release VERSION in selected commit.")
    policy = git_blob(source_sha, FILTER_POLICY_PATH, optional=True)
    dist_dir = args.dist_dir.resolve()
    dist_dir.mkdir(parents=True, exist_ok=True)
    public_excludes = read_public_mirror_excludes(source_sha, policy)

    archive_name = f"LocalRAG-v{version}.zip"
    archive_path = dist_dir / archive_name
    files_added = create_release_archive(archive_path, source_sha, public_excludes)

    archive_sha256 = sha256_file(archive_path)
    sha_path = dist_dir / f"{archive_name}.sha256"
    sha_path.write_text(f"{archive_sha256}  {archive_name}\n", encoding="utf-8")

    manifest = build_manifest(version, archive_name, archive_sha256, files_added, source_ref, source_sha, policy)
    manifest_path = dist_dir / "release-manifest.json"
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    payload = json.dumps(manifest, ensure_ascii=False, indent=2) + "\n"
    if hasattr(sys.stdout, "buffer"):
        sys.stdout.buffer.write(payload.encode("utf-8", errors="replace"))
    else:
        sys.stdout.write(payload)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
