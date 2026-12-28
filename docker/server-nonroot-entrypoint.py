"""Stage provider-mounted server hashes privately before enforcing KeyStore policy.

Local Compose file secrets can ignore mode on host bind mounts. The mounted
source is shielded by /run/secrets (0700 in the image). Only a 0600 tmpfs copy is
passed to the unchanged backend validator. Raw client keys never enter here.
"""
import os
from pathlib import Path
import stat
import sys
import tempfile


SERVICE_UID = SERVICE_GID = 10001
STATE_DIRECTORIES = ("/data/vectorstore", "/data/hf_cache", "/data/profile", "/data/logs", "/data/home")


def prepare_service_directories():
    # Only fixed image paths. Never recursively chown an existing corpus/cache.
    if os.environ.get("INDEX_PATH", "/data/vectorstore") != "/data/vectorstore" or os.environ.get("HF_HOME", "/data/hf_cache") != "/data/hf_cache":
        raise ValueError("Server image requires its fixed state mount paths.")
    for name in STATE_DIRECTORIES:
        path = Path(name)
        path.mkdir(mode=0o700, exist_ok=True)
        info = path.lstat()
        if path.is_symlink() or not path.is_dir():
            raise ValueError("State path must be a directory.")
        if info.st_uid == 0 and next(path.iterdir(), None) is None:
            os.chown(path, SERVICE_UID, SERVICE_GID)
            path.chmod(0o700)
            info = path.stat()
        # A write probe alone also succeeds for 0300, which prevents listing
        # a restored directory. Never silently change an existing volume.
        if info.st_uid != SERVICE_UID or info.st_gid != SERVICE_GID or stat.S_IMODE(info.st_mode) != 0o700:
            raise ValueError("Existing state needs an explicit ownership migration.")


def drop_service_privileges(directory, staged, env):
    if os.getuid() != 0:
        raise ValueError("Server bootstrap requires root before dropping privileges.")
    prepare_service_directories()
    os.chown(staged, SERVICE_UID, SERVICE_GID)
    os.chown(directory, SERVICE_UID, SERVICE_GID)
    os.setgroups([])
    os.setgid(SERVICE_GID)
    os.setuid(SERVICE_UID)
    os.umask(0o077)
    env["HOME"] = "/data/home"
    env["XDG_CACHE_HOME"] = "/data/home/.cache"
    # Test writes as the actual service UID, not as the bootstrap root.
    for name in STATE_DIRECTORIES:
        fd, probe = tempfile.mkstemp(prefix=".localrag-write-check-", dir=name)
        os.close(fd)
        os.unlink(probe)


def main():
    command = sys.argv[1:]
    if not command:
        print("LocalRAG startup requires a command.", file=sys.stderr)
        return 78
    env = os.environ.copy()
    if env.get("LOCALRAG_MODE", "web") not in {"server", "api-only"}:
        print("Use the Web image for web mode.", file=sys.stderr)
        return 78
    if env.get("LOCALRAG_MODE", "web") in {"server", "api-only"}:
        staged = None
        try:
            source = env.get("LOCALRAG_API_KEYS_FILE")
            if not source:
                raise ValueError()
            # Bound the input before reading or parsing any provider content.
            with open(source, "rb") as stream:
                content = stream.read(65537)
            if len(content) > 65536:
                raise ValueError()
            directory = Path("/run/localrag")
            directory.mkdir(mode=0o700, exist_ok=True)
            directory.chmod(0o700)
            fd, staged = tempfile.mkstemp(prefix="api-keys-", suffix=".json", dir=directory)
            with os.fdopen(fd, "wb") as stream:
                os.fchmod(stream.fileno(), 0o600)
                stream.write(content)
            from localrag.runtime.auth import KeyStore
            KeyStore.load(staged)
            drop_service_privileges(directory, staged, env)
            KeyStore.load(staged)
            env["LOCALRAG_API_KEYS_FILE"] = staged
        except (OSError, ValueError, ImportError):
            if staged:
                try:
                    Path(staged).unlink(missing_ok=True)
                except OSError:
                    pass
            print("LocalRAG startup rejected an invalid or inaccessible server secret or state; check private state ownership and migration instructions.", file=sys.stderr)
            return 78
    os.execvpe(command[0], command, env)


if __name__ == "__main__":
    raise SystemExit(main())
