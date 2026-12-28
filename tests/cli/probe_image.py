"""Host-side checks shared by the two opt-in server Compose probes."""
import json
import os
from pathlib import Path
import re
import runpy
import subprocess


ROOT = Path(__file__).resolve().parents[2]
checks = runpy.run_path(str(ROOT / "docker/verify_candidate.py"))
verify_server_mounts = checks["verify_server_mounts"]
verify_server_privileges = checks["verify_server_privileges"]
FIXTURES = {
    "compose-nonroot-probe.yml": ("/probe/nonroot-probe.py", "nonroot-probe.py"),
    "compose-launcher-probe.yml": ("/app/main.py", "launcher-fixture.py"),
}


class ServerProbe:
    """Check the container actually created by Compose before starting it."""

    def __init__(self, project, overlay, env):
        self.image = env.get("LOCALRAG_TEST_SERVER_IMAGE_ID", "")
        if not re.fullmatch(r"sha256:[0-9a-f]{64}", self.image):
            raise ValueError("LOCALRAG_TEST_SERVER_IMAGE_ID must be a full local image ID")
        self.project = project
        self.fixture = FIXTURES[overlay]
        # Isolate application settings. A shared host can still cap either
        # resource with the same variables as the server Compose file.
        self.env = {k: v for k, v in os.environ.items() if not k.startswith(("LOCALRAG_", "OLLAMA_"))}
        for key in ("LOCALRAG_CPUS", "LOCALRAG_MEMORY"):
            self.env[key] = os.environ.get(key) or "0"
        self.env.update(env)
        self.compose = ["docker", "compose", "-p", project, "--env-file", str(ROOT / ".env.server.example"),
                        "-f", str(ROOT / "docker-compose.server.yml"), "-f", str(Path(__file__).with_name(overlay))]

    def run(self, *args, timeout=30, check=True):
        return subprocess.run(list(args), cwd=ROOT, env=self.env, check=check, timeout=timeout,
                              capture_output=True, text=True)

    def inspect(self, container, status):
        info, = json.loads(self.run("docker", "container", "inspect", container).stdout)
        labels = info["Config"]["Labels"]
        if (info["Id"] != container or info["Image"] != self.image
                or info["Config"].get("WorkingDir") != "/app"
                or labels.get("com.docker.compose.project") != self.project
                or labels.get("com.docker.compose.service") != "localrag"):
            raise AssertionError("Container does not match the selected server image, working directory or probe project")
        host = info["HostConfig"]
        if (host["NetworkMode"] != "none" or host["PortBindings"] or host.get("PublishAllPorts") is not False
                or host["RestartPolicy"]["Name"] != "no" or info["RestartCount"] != 0):
            raise AssertionError("Expected an isolated container without automatic restarts")
        prefix = "restored_" if self.env.get("LOCALRAG_PROBE_PHASE") == "restored" else ""
        target, script = self.fixture
        try:
            verify_server_privileges(host)
            verify_server_mounts(info, self.project, prefix, Path(self.env["LOCALRAG_DOCUMENTS_PATH"]),
                                 Path(self.env["LOCALRAG_KEYS_PATH"]), script=(target, ROOT / "tests" / "cli" / script))
        except ValueError as exc:
            raise AssertionError(str(exc)) from None
        state = info["State"]
        if state["Status"] != status or state["OOMKilled"] or state["Error"]:
            raise AssertionError(f"Expected clean container state: {status}")
        return info

    def create(self, command):
        self.run(*self.compose, "up", "--no-start", "--no-build", "--no-deps",
                 "--pull", "never", "--force-recreate", "localrag")
        container = self.run(*self.compose, "ps", "--all", "--quiet", "--no-trunc", "localrag").stdout.strip()
        if not re.fullmatch(r"[0-9a-f]{64}", container):
            raise AssertionError("Expected exactly one full server container ID")
        info = self.inspect(container, "created")
        if (info["Config"]["Cmd"] != command
                or info["Config"]["Entrypoint"] != ["python", "/app/docker/server-nonroot-entrypoint.py"]):
            raise AssertionError("Unexpected server command or entrypoint")
        return container

    def run_phase(self, phase):
        self.env["LOCALRAG_PROBE_PHASE"] = phase
        self.env["LOCALRAG_PROBE_PREFIX"] = "restored_" if phase == "restored" else ""
        container = self.create(["python", "/probe/nonroot-probe.py", phase, self.project])
        result = self.run("docker", "start", "--attach", container,
                          timeout={"first": 420, "rejected": 45}.get(phase, 300), check=False)
        info = self.inspect(container, "exited")
        expected = 78 if phase == "rejected" else 0
        if result.returncode != expected or info["State"]["ExitCode"] != expected:
            raise AssertionError("Unexpected exit during the nonroot probe")
        if phase == "rejected":
            if result.stdout or "rejected an invalid or inaccessible server secret or state" not in result.stderr:
                raise AssertionError("Expected rejection by the server entrypoint")
            return
        data = json.loads(result.stdout)
        volumes = {m["Destination"]: m["Name"] for m in info["Mounts"] if m["Type"] == "volume"}
        data.update(image_id=info["Image"], container_id=container, volumes=volumes)
        return data

    def down(self):
        self.run(*self.compose, "down", "--volumes", "--timeout", "5")
