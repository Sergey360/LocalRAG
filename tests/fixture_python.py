"""Start a Python fixture whose Popen handle belongs to the interpreter itself."""
import os
import subprocess
import sys


def start_python(*args, env, **options):
    executable = sys.executable
    if os.name == "nt" and sys.prefix != sys.base_prefix:
        # Match CPython multiprocessing on Windows. The venv redirector otherwise
        # owns the PID and can exit while the interpreter keeps its socket open.
        executable = sys._base_executable
        env = {**env, "__PYVENV_LAUNCHER__": sys.executable}
    return subprocess.Popen([executable, *args], env=env, **options)
