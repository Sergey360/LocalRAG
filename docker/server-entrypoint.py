"""Stage provider-mounted server hashes privately before enforcing KeyStore policy.

Local Compose file secrets can ignore mode on host bind mounts. The mounted
source is shielded by /run/secrets (0700 in the image). Only a 0600 tmpfs copy is
passed to the unchanged backend validator. Raw client keys never enter here.
"""
import os
from pathlib import Path
import sys
import tempfile


def main():
    if len(sys.argv) < 2:
        print("LocalRAG startup requires a command.", file=sys.stderr)
        return 78
    env = os.environ.copy()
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
            env["LOCALRAG_API_KEYS_FILE"] = staged
        except (OSError, ValueError, ImportError):
            if staged:
                Path(staged).unlink(missing_ok=True)
            print("LocalRAG startup rejected an invalid or inaccessible server secret.", file=sys.stderr)
            return 78
    os.execvpe(sys.argv[1], sys.argv[1:], env)


if __name__ == "__main__":
    raise SystemExit(main())
