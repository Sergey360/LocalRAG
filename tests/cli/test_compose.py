"""Validate the rendered deployment contract without starting the stack."""
import json
import os
from pathlib import Path
import runpy
import shutil
import stat
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch


ROOT = Path(__file__).resolve().parents[2]
ServerProbe = runpy.run_path(str(Path(__file__).with_name("probe_image.py")))["ServerProbe"]


class ImageCommandTests(unittest.TestCase):
    def test_existing_state_requires_private_readable_service_directories(self):
        # Exercise only the entrypoint's validation with synthetic stat results.
        prepare = runpy.run_path(str(ROOT / "docker/server-nonroot-entrypoint.py"))["prepare_service_directories"]
        path = Mock()
        path.is_symlink.return_value = False
        path.is_dir.return_value = True
        path.iterdir.side_effect = lambda: iter(["existing-state"])
        chown = Mock()
        with patch.dict(prepare.__globals__, Path=Mock(return_value=path), STATE_DIRECTORIES=("/data/logs",),
                        os=SimpleNamespace(environ={}, chown=chown)):
            for mode, uid, gid in [(0o700, 10001, 10001), (0o300, 10001, 10001), (0o500, 10001, 10001),
                                   (0o750, 10001, 10001), (0o2700, 10001, 10001),
                                   (0o700, 0, 0), (0o700, 10001, 0)]:
                with self.subTest(mode=oct(mode), uid=uid, gid=gid):
                    path.lstat.return_value = SimpleNamespace(st_mode=stat.S_IFDIR | mode, st_uid=uid, st_gid=gid)
                    if (mode, uid, gid) == (0o700, 10001, 10001):
                        prepare()
                    else:
                        with self.assertRaisesRegex(ValueError, "migration"):
                            prepare()
            path.is_symlink.return_value = True
            with self.assertRaisesRegex(ValueError, "directory"):
                prepare()
        path.chmod.assert_not_called()
        chown.assert_not_called()

    def test_overridden_state_paths_stop_before_preparing_volumes(self):
        prepare = runpy.run_path(str(ROOT / "docker/server-nonroot-entrypoint.py"))["prepare_service_directories"]
        for name in ("INDEX_PATH", "HF_HOME"):
            with self.subTest(name=name), patch.dict(prepare.__globals__, Path=Mock(),
                                                     os=SimpleNamespace(environ={name: "/data/home"})):
                with self.assertRaisesRegex(ValueError, "fixed state mount paths"):
                    prepare()
                prepare.__globals__["Path"].assert_not_called()

    def test_only_empty_root_volume_is_initialized_and_rechecked(self):
        prepare = runpy.run_path(str(ROOT / "docker/server-nonroot-entrypoint.py"))["prepare_service_directories"]
        path = Mock()
        path.is_symlink.return_value = False
        path.is_dir.return_value = True
        path.iterdir.side_effect = lambda: iter(())
        path.lstat.return_value = SimpleNamespace(st_mode=stat.S_IFDIR | 0o755, st_uid=0, st_gid=0)
        chown = Mock()
        with patch.dict(prepare.__globals__, Path=Mock(return_value=path), STATE_DIRECTORIES=("/data/logs",),
                        os=SimpleNamespace(environ={}, chown=chown)):
            path.stat.return_value = SimpleNamespace(st_mode=stat.S_IFDIR | 0o700, st_uid=10001, st_gid=10001)
            prepare()
            chown.assert_called_once_with(path, 10001, 10001)
            path.chmod.assert_called_once_with(0o700)
            path.stat.return_value = path.lstat.return_value
            with self.assertRaisesRegex(ValueError, "migration"):
                prepare()

    def test_server_supplies_a_default_command_after_changing_entrypoint(self):
        # A new ENTRYPOINT clears the parent image's CMD. Keep mode selection
        # in LOCALRAG_MODE when no Compose command was supplied.
        dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")
        server = dockerfile.split(" AS server\n", 1)[1].split("\nFROM ", 1)[0]
        command = [json.loads(line[4:]) for line in server.splitlines() if line.startswith("CMD ")]
        self.assertEqual(command, [["python", "-m", "uvicorn", "main:app",
                                    "--host", "0.0.0.0", "--port", "7860", "--workers", "1"]])
        self.assertIn('ENTRYPOINT ["python", "/app/docker/server-nonroot-entrypoint.py"]', server)
        self.assertTrue(dockerfile.rstrip().endswith("FROM runtime AS web"))


class ImageIdentityTests(unittest.TestCase):
    """Simulated Docker results. No daemon or configured host project is used."""

    image = "sha256:" + "a" * 64
    container = "c" * 64
    project = "localrag-probe-test"
    corpus = ROOT / "probe-state" / "files"
    secret = ROOT / "probe-state" / "keys.json"

    def probe(self, launcher=False):
        overlay = "compose-launcher-probe.yml" if launcher else "compose-nonroot-probe.yml"
        probe = ServerProbe(self.project, overlay, {"LOCALRAG_TEST_SERVER_IMAGE_ID": self.image,
                                                  "LOCALRAG_DOCUMENTS_PATH": str(self.corpus),
                                                  "LOCALRAG_KEYS_PATH": str(self.secret)})
        probe.run = Mock()
        return probe

    def info(self, phase="first", status="created", launcher=False):
        mounts = []
        for name in ("vectorstore", "profile", "home", "logs", "hf_cache"):
            prefix = "restored_" if phase == "restored" and name in ("profile", "vectorstore") else ""
            mounts.append({"Type": "volume", "Name": f"{self.project}_{prefix}{name}",
                           "Destination": "/data/" + name, "RW": True})
        if launcher:
            fixture = ROOT / "tests/cli/launcher-fixture.py", "/app/main.py"
            command = ["localrag", "serve", "--mode", "server", "--host", "0.0.0.0", "--port", "7860"]
        else:
            fixture = ROOT / "tests/cli/nonroot-probe.py", "/probe/nonroot-probe.py"
            command = ["python", "/probe/nonroot-probe.py", phase, self.project]
        for source, target in (fixture, (self.corpus, "/data/documents"), (self.secret, "/run/secrets/localrag_api_keys")):
            mounts.append({"Type": "bind", "Source": str(source), "Destination": target, "RW": False})
        return {
            "Id": self.container, "Image": self.image, "RestartCount": 0, "Mounts": mounts,
            "Config": {"Cmd": command, "WorkingDir": "/app",
                       "Env": ["LOCALRAG_MODE=server", "LOCALRAG_API_KEYS_FILE=/run/secrets/localrag_api_keys",
                               "LOCALRAG_DOCS_ROOT=/data/documents", "INDEX_PATH=/data/vectorstore",
                               "HF_HOME=/data/hf_cache"],
                       "Entrypoint": ["python", "/app/docker/server-nonroot-entrypoint.py"],
                       "Labels": {"com.docker.compose.project": self.project, "com.docker.compose.service": "localrag"}},
            "HostConfig": {"PortBindings": {}, "NetworkMode": "none", "RestartPolicy": {"Name": "no"},
                           "Privileged": False, "CapDrop": ["ALL"], "SecurityOpt": ["no-new-privileges:true"],
                           "CapAdd": ["CHOWN", "DAC_OVERRIDE", "FOWNER", "SETGID", "SETUID"],
                           "PublishAllPorts": False,
                           "Tmpfs": {"/run/localrag": "rw,noexec,nosuid,nodev,size=1m,mode=0700"}},
            "State": {"Status": status, "ExitCode": 78 if phase == "rejected" and status == "exited" else 0,
                      "OOMKilled": False, "Error": ""},
        }

    def responses(self, created, *, exited=None, result=None, ids=None):
        replies = [Mock(), Mock(stdout=self.container if ids is None else ids), Mock(stdout=json.dumps([created]))]
        if exited is not None:
            replies.extend((result or Mock(stdout="{}", returncode=0), Mock(stdout=json.dumps([exited]))))
        return replies

    def test_requires_full_id_before_docker(self):
        for value in ("", "server:acceptance", "sha256:123", self.image[7:], self.image + "\n"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                ServerProbe(self.project, "compose-launcher-probe.yml", {"LOCALRAG_TEST_SERVER_IMAGE_ID": value})

    def test_one_new_container_and_only_its_id_may_be_started(self):
        for ids in ("", self.container[:12], self.container + "\n" + "d" * 64):
            probe = self.probe()
            probe.run.side_effect = self.responses(self.info(), ids=ids)
            with self.subTest(ids=ids), self.assertRaises(AssertionError):
                probe.run_phase("first")
            self.assertEqual(probe.run.call_count, 2)

    def test_mismatch_refused_before_start_for_both_probes(self):
        for launcher in (False, True):
            for change in ("image", "id", "project", "service", "command", "entrypoint", "network",
                           "port", "publish_all", "missing_publish", "policy", "started", "home", "profile", "vectorstore"):
                probe = self.probe(launcher)
                info = self.info(launcher=launcher)
                command = info["Config"]["Cmd"]
                if change == "image":
                    info["Image"] = "sha256:" + "b" * 64
                elif change == "id":
                    info["Id"] = "d" * 64
                elif change in ("project", "service"):
                    info["Config"]["Labels"]["com.docker.compose." + change] = "other"
                elif change == "command":
                    info["Config"]["Cmd"] = ["other"]
                elif change == "entrypoint":
                    info["Config"]["Entrypoint"] = []
                elif change == "network":
                    info["HostConfig"]["NetworkMode"] = "bridge"
                elif change == "port":
                    info["HostConfig"]["PortBindings"] = {"7860/tcp": [{}]}
                elif change == "publish_all":
                    info["HostConfig"]["PublishAllPorts"] = True
                elif change == "missing_publish":
                    info["HostConfig"].pop("PublishAllPorts")
                elif change == "policy":
                    info["HostConfig"]["RestartPolicy"]["Name"] = "unless-stopped"
                elif change == "started":
                    info["State"]["Status"] = "running"
                else:
                    next(m for m in info["Mounts"] if m["Destination"] == "/data/" + change)["Name"] = "other"
                probe.run.side_effect = self.responses(info)
                with self.subTest(launcher=launcher, change=change), self.assertRaises(AssertionError):
                    if launcher:
                        probe.create(command)
                    else:
                        probe.run_phase("first")
                self.assertEqual(probe.run.call_count, 3)
                self.assertFalse(any("start" in call.args for call in probe.run.call_args_list))

    def test_both_probes_refuse_changed_privileges_before_start(self):
        for launcher in (False, True):
            for change in (dict(Privileged=True), dict(CapDrop=None), dict(CapAdd=["ALL"]), dict(SecurityOpt=[])):
                with self.subTest(launcher=launcher, change=change):
                    probe = self.probe(launcher)
                    info = self.info(launcher=launcher)
                    info["HostConfig"].update(change)
                    probe.run.side_effect = self.responses(info)
                    with self.assertRaisesRegex(AssertionError, "privileges"):
                        probe.create(info["Config"]["Cmd"])
                    self.assertEqual(probe.run.call_count, 3)
                    self.assertFalse(any("start" in call.args for call in probe.run.call_args_list))

    def test_wrong_workdir_and_state_paths_stop_both_probes_before_start(self):
        for launcher in (False, True):
            for field in ("WorkingDir", "INDEX_PATH", "HF_HOME"):
                with self.subTest(launcher=launcher, field=field):
                    probe = self.probe(launcher)
                    info = self.info(launcher=launcher)
                    config = info["Config"]
                    if field == "WorkingDir":
                        config[field] = "/data/home"
                    else:
                        config["Env"].append(field + "=/private")
                    probe.run.side_effect = self.responses(info)
                    with self.assertRaises(AssertionError) as error:
                        probe.create(config["Cmd"])
                    self.assertNotIn("/private", str(error.exception))
                    self.assertEqual(probe.run.call_count, 3)

    def test_mount_substitutions_refused_before_start_for_both_probes(self):
        for launcher in (False, True):
            fixture = "/app/main.py" if launcher else "/probe/nonroot-probe.py"
            for target, change in (
                ("/data/logs", {"Name": "other_logs"}),
                ("/data/hf_cache", {"Name": "other_hf_cache"}),
                ("/data/profile", {"RW": False}),
                ("/data/documents", {"RW": True}),
                ("/data/documents", {"Source": str(self.corpus.parent / "other")}),
                ("/run/secrets/localrag_api_keys", {"RW": True}),
                ("/run/secrets/localrag_api_keys", {"Source": str(self.corpus / "keys.json")}),
                (fixture, {"Source": str(self.corpus / "fixture.py")}),
            ):
                with self.subTest(launcher=launcher, target=target, field=next(iter(change))):
                    probe = self.probe(launcher)
                    info = self.info(launcher=launcher)
                    next(m for m in info["Mounts"] if m["Destination"] == target).update(change)
                    probe.run.side_effect = self.responses(info)
                    with self.assertRaises(AssertionError) as error:
                        probe.create(info["Config"]["Cmd"])
                    self.assertNotIn(str(self.corpus), str(error.exception))
                    self.assertEqual(probe.run.call_count, 3)
                    self.assertFalse(any("start" in call.args for call in probe.run.call_args_list))

    def test_only_the_expected_probe_script_and_tmpfs_are_allowed(self):
        for launcher in (False, True):
            for change in ("missing", "extra", "duplicate", "other_script", "writable_script",
                           "missing_rw", "no_tmpfs", "extra_tmpfs", "staging_bind", "pythonpath",
                           "redirect_secret", "duplicate_secret"):
                with self.subTest(launcher=launcher, change=change):
                    probe = self.probe(launcher)
                    info = self.info(launcher=launcher)
                    mounts = info["Mounts"]
                    script = next(m for m in mounts if m["Destination"].endswith(".py"))
                    if change == "missing":
                        mounts.remove(script)
                    elif change == "extra":
                        mounts.append(dict(script, Destination="/app"))
                    elif change == "duplicate":
                        mounts.append(script)
                    elif change == "other_script":
                        info["Mounts"] = self.info(launcher=not launcher)["Mounts"]
                    elif change == "writable_script":
                        script["RW"] = True
                    elif change == "missing_rw":
                        del script["RW"]
                    elif change == "no_tmpfs":
                        del info["HostConfig"]["Tmpfs"]
                    elif change == "extra_tmpfs":
                        info["HostConfig"]["Tmpfs"]["/app"] = "rw"
                    elif change == "staging_bind":
                        mounts.append(dict(script, Destination="/run/localrag"))
                    elif change == "pythonpath":
                        info["Config"]["Env"].append("PYTHONPATH=/data/documents")
                    elif change == "redirect_secret":
                        info["Config"]["Env"][1] = "LOCALRAG_API_KEYS_FILE=/data/documents/keys.json"
                    elif change == "duplicate_secret":
                        info["Config"]["Env"].append("LOCALRAG_API_KEYS_FILE=/data/documents/keys.json")
                    probe.run.side_effect = self.responses(info)
                    with self.assertRaises(AssertionError):
                        probe.create(info["Config"]["Cmd"])
                    self.assertEqual(probe.run.call_count, 3)

    def test_launcher_accepts_its_own_fixture_and_staging_tmpfs(self):
        for listing in ("host", "mounts", "both"):
            probe = self.probe(launcher=True)
            info = self.info(launcher=True)
            if listing != "host":
                info["Mounts"].append({"Type": "tmpfs", "Destination": "/run/localrag", "RW": True})
            if listing == "mounts":
                info["HostConfig"]["Tmpfs"] = None
            probe.run.side_effect = self.responses(info)
            self.assertEqual(probe.create(info["Config"]["Cmd"]), self.container)

    def test_volumes_are_checked_again_after_attach(self):
        probe = self.probe()
        exited = self.info("restored", "exited")
        logs = next(m for m in exited["Mounts"] if m["Destination"] == "/data/logs")
        logs["Name"] = self.project + "_restored_logs"
        probe.run.side_effect = self.responses(self.info("restored"), exited=exited)
        with self.assertRaisesRegex(AssertionError, "volume for logs"):
            probe.run_phase("restored")
        self.assertEqual(probe.run.call_count, 5)

    def test_only_restored_volumes_can_pass_the_restore_step(self):
        probe = self.probe()
        created = self.info("restored")
        created["Mounts"] = self.info()["Mounts"]
        probe.run.side_effect = self.responses(created)
        with self.assertRaisesRegex(AssertionError, "volume"):
            probe.run_phase("restored")

    def test_image_and_container_ids_come_from_inspect(self):
        for phase in ("first", "recreated", "restored"):
            probe = self.probe()
            result = Mock(returncode=0, stdout=json.dumps({"image_id": "untrusted", "container_id": "ignored"}))
            probe.run.side_effect = self.responses(self.info(phase), exited=self.info(phase, "exited"), result=result) + [Mock()]
            data = probe.run_phase(phase)
            self.assertEqual(data["image_id"], self.image)
            self.assertEqual(data["container_id"], self.container)
            prefix = "restored_" if phase == "restored" else ""
            self.assertEqual(data["volumes"]["/data/profile"], self.project + "_" + prefix + "profile")
            create, ps, before, start, after = probe.run.call_args_list
            self.assertEqual(create.args, (*probe.compose, "up", "--no-start", "--no-build", "--no-deps",
                                           "--pull", "never", "--force-recreate", "localrag"))
            self.assertEqual(ps.args, (*probe.compose, "ps", "--all", "--quiet", "--no-trunc", "localrag"))
            self.assertEqual(before.args, ("docker", "container", "inspect", self.container))
            self.assertEqual(start.args, ("docker", "start", "--attach", self.container))
            self.assertEqual(after.args, before.args)
            probe.down()
            probe.run.assert_called_with(*probe.compose, "down", "--volumes", "--timeout", "5")

    def test_rejects_replaced_restarted_or_failed_container_after_attach(self):
        for field in ("Image", "RestartCount", "OOMKilled", "Error", "ExitCode", "Status", "transport"):
            probe = self.probe()
            info = self.info(status="exited")
            result = Mock(returncode=0, stdout="{}")
            if field == "Image":
                info["Image"] = "sha256:" + "d" * 64
            elif field == "RestartCount":
                info["RestartCount"] = 1
            elif field == "transport":
                result.returncode = 1
            else:
                info["State"][field] = {"Error": "daemon error", "ExitCode": 1,
                                        "OOMKilled": True, "Status": "running"}[field]
            probe.run.side_effect = self.responses(self.info(), exited=info, result=result)
            with self.subTest(field=field), self.assertRaises(AssertionError):
                probe.run_phase("first")
            self.assertEqual(probe.run.call_count, 5)

    def test_bad_state_requires_entrypoint_rejection(self):
        reason = "LocalRAG startup rejected an invalid or inaccessible server secret or state"
        for code, detail, valid in ((78, reason, True), (78, "different error", False), (1, reason, False)):
            probe = self.probe()
            result = Mock(returncode=code, stdout="", stderr=detail)
            probe.run.side_effect = self.responses(self.info("rejected"), exited=self.info("rejected", "exited"),
                                                   result=result)
            if valid:
                self.assertIsNone(probe.run_phase("rejected"))
            else:
                with self.assertRaises(AssertionError):
                    probe.run_phase("rejected")


@unittest.skipUnless(shutil.which("docker"), "Docker Compose CLI is unavailable")
class ComposeTests(unittest.TestCase):
    def render(self, gpu=False, overlay=None, restore=False, project=None, pc=False, subnet=False,
               ollama_models=False, e5=False, **variables):
        argv = ["docker", "compose", "--env-file", ".env.server.example", "-f", "docker-compose.server.yml"]
        if project:
            argv += ["-p", project]
        if gpu:
            argv += ["-f", "docker-compose.server.gpu.yml"]
        if pc:
            argv += ["-f", "docker-compose.server.pc.yml"]
        if ollama_models:
            argv += ["-f", "docker-compose.server.ollama-models.yml"]
        if e5:
            argv += ["-f", "docker-compose.server.e5.yml"]
        if subnet:
            argv += ["-f", "docker-compose.server.subnet.yml"]
        if overlay:
            argv += ["-f", "tests/cli/" + overlay]
        if restore:
            argv += ["-f", "docker-compose.server.restore.yml"]
        env = {key: value for key, value in os.environ.items() if not key.startswith(("LOCALRAG_", "OLLAMA_"))
               and key not in {"LLM_MODEL", "EMBED_MODEL", "COMPOSE_PROJECT_NAME"}}
        env.update(variables)
        return subprocess.run(argv + ["config", "--format", "json"], cwd=ROOT, env=env,
                              capture_output=True, text=True)

    def config(self, *args, **kwargs):
        result = self.render(*args, **kwargs)
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def assert_bootstrap_privileges(self, app):
        self.assertIs(app.get("privileged", False), False)
        self.assertEqual(app["security_opt"], ["no-new-privileges:true"])
        self.assertEqual(app["cap_drop"], ["ALL"])
        self.assertCountEqual(app["cap_add"], ["CHOWN", "DAC_OVERRIDE", "FOWNER", "SETGID", "SETUID"])

    def test_restore_requires_explicit_image_and_backup_set(self):
        options = dict(LOCALRAG_RESTORE_IMAGE_ID="sha256:" + "e" * 64, LOCALRAG_RESTORE_SET="dec24")
        for field in options:
            for value in (None, ""):
                with self.subTest(field=field, value=value):
                    incomplete = options.copy()
                    if value is None:
                        del incomplete[field]
                    else:
                        incomplete[field] = value
                    result = self.render(restore=True, **incomplete)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn(field, result.stderr)

    def test_restore_selects_only_the_external_index_and_profile_and_local_image(self):
        image_id = "sha256:" + "e" * 64
        for gpu, project, backup in ((False, None, "dec24"), (True, "archive-nas", "dec24"),
                                     (True, "archive-nas", "retry-02")):
            with self.subTest(gpu=gpu, project=project, backup=backup):
                settings = dict(gpu=gpu, project=project, LOCALRAG_MODE="api-only",
                                LOCALRAG_KEYS_PATH="./secrets/current-hashes.json")
                if backup == "retry-02":
                    settings.update(LOCALRAG_BIND_ADDRESS="[::1]", LOCALRAG_PORT="17860",
                                    ollama_models=True, e5=True,
                                    LOCALRAG_OLLAMA_MODELS=str(ROOT / "model files" / "ollama"),
                                    LOCALRAG_E5_CACHE=str(ROOT / "model files" / "e5"))
                base = self.config(**settings)
                options = dict(LOCALRAG_RESTORE_IMAGE_ID=image_id, LOCALRAG_RESTORE_SET=backup)
                self.assertEqual(self.config(**settings, **options), base)
                restored = self.config(restore=True, **settings, **options)
                name = project or "localrag-server"
                self.assertEqual(restored["name"], name)
                service = restored["services"]["localrag"]
                self.assert_bootstrap_privileges(service)
                self.assertEqual(set(service["networks"]), {"backend"})
                self.assertEqual(restored["networks"]["backend"]["name"], name + "_backend")
                self.assertFalse(restored["services"]["ollama"].get("ports"))
                self.assertEqual(service["environment"]["OLLAMA_BASE_URL"], "http://ollama:11434")
                binding, = service["ports"]
                expected = ("::1", "17860") if backup == "retry-02" else ("127.0.0.1", "7860")
                self.assertEqual((binding["host_ip"], binding["published"]), expected)
                self.assertEqual((binding["target"], binding["protocol"]), (7860, "tcp"))
                self.assertEqual(service.get("working_dir", "/app"), "/app")
                self.assertEqual(service["environment"]["INDEX_PATH"], "/data/vectorstore")
                self.assertEqual(service["environment"]["HF_HOME"], "/data/hf_cache")
                if settings.get("e5"):
                    self.assertEqual(service["environment"]["LOCALRAG_MODEL_CHANGES_ENABLED"], "0")
                    self.assertEqual(service["environment"]["HF_HUB_OFFLINE"], "1")
                    self.assertEqual(service["environment"]["TRANSFORMERS_OFFLINE"], "1")
                    cache, = (m for m in service["volumes"]
                              if m["target"] == "/data/hf_cache/hub/models--intfloat--multilingual-e5-large")
                    self.assertEqual((cache["type"], Path(cache["source"]), cache["read_only"]),
                                     ("bind", Path(settings["LOCALRAG_E5_CACHE"]), True))
                # Check the whole model. In particular retain the current keys,
                # read-only corpus, service command, backend and GPU reservations.
                app = base["services"]["localrag"]
                app.pop("build")
                app.update(image=image_id, pull_policy="never", restart="no")
                for volume in ("vectorstore", "profile"):
                    self.assertEqual(base["volumes"][volume]["name"], f"{name}_{volume}")
                    base["volumes"][volume] = dict(external=True, name=f"{name}_restore_{backup}_{volume}")
                self.assertEqual(restored, base)

    def test_only_server_receives_the_hash_file_in_both_profiles(self):
        source = ROOT / "secrets" / "fixture-hashes.json"
        for gpu in (False, True):
            with self.subTest(gpu=gpu):
                config = self.config(gpu=gpu, LOCALRAG_KEYS_PATH=source.as_posix())
                app, backend = (config["services"][name] for name in ("localrag", "ollama"))
                self.assertEqual(set(config["secrets"]), {"localrag_api_keys"})
                self.assertEqual(Path(config["secrets"]["localrag_api_keys"]["file"]).resolve(), source.resolve())
                secret, = app["secrets"]
                self.assertEqual(secret["source"], "localrag_api_keys")
                self.assertEqual(secret["target"], "localrag_api_keys")
                self.assertEqual(app["environment"]["LOCALRAG_API_KEYS_FILE"], "/run/secrets/localrag_api_keys")
                self.assertFalse(backend.get("secrets"))
                self.assertEqual([(v["type"], v["target"]) for v in backend["volumes"]],
                                 [("volume", "/root/.ollama")])
                self.assertNotIn("LOCALRAG_API_KEYS_FILE", backend.get("environment", {}))
                corpus, = [v for v in app["volumes"] if v["type"] == "bind"]
                self.assertEqual(corpus["target"], "/data/documents")
                self.assertEqual(app["environment"]["LOCALRAG_CORPUS_BIND"], "/srv/localrag/documents")
                self.assertNotIn("LOCALRAG_CORPUS_BIND", backend.get("environment", {}))
                self.assertTrue(corpus["read_only"])
                self.assertFalse(source.resolve().is_relative_to(Path(corpus["source"]).resolve()))
                tmpfs, = app["tmpfs"]
                directory, flags = tmpfs.split(":", 1)
                self.assertEqual(directory, "/run/localrag")
                self.assertTrue({"rw", "nodev", "nosuid", "noexec", "mode=0700"} <= set(flags.split(",")))

    def test_lifecycle_overlays_select_one_locked_image(self):
        chosen = "sha256:" + "a" * 64
        for overlay in ("compose-nonroot-probe.yml", "compose-launcher-probe.yml"):
            with self.subTest(overlay=overlay):
                app = self.config(overlay=overlay, LOCALRAG_TEST_SERVER_IMAGE_ID=chosen,
                                  LOCALRAG_TEST_NONROOT_IMAGE="localrag-test:first",
                                  LOCALRAG_TEST_LAUNCHER_IMAGE="localrag-test:second")["services"]["localrag"]
                self.assertEqual(app["image"], chosen)
                self.assert_bootstrap_privileges(app)
                self.assertEqual(app["pull_policy"], "never")
                self.assertNotIn("build", app)
                self.assertFalse(app.get("depends_on"))
                self.assertEqual(app["restart"], "no")

    def test_lifecycle_probes_use_available_resources_unless_the_host_sets_limits(self):
        image = "sha256:" + "a" * 64
        clean = {k: v for k, v in os.environ.items() if not k.startswith(("LOCALRAG_", "OLLAMA_"))}
        for overlay in ("compose-nonroot-probe.yml", "compose-launcher-probe.yml"):
            for limits in ({}, {"LOCALRAG_CPUS": "6", "LOCALRAG_MEMORY": "10g"}):
                with self.subTest(overlay=overlay, limits=limits), patch.dict(os.environ, clean | limits, clear=True):
                    probe = ServerProbe("localrag-probe-test", overlay, {"LOCALRAG_TEST_SERVER_IMAGE_ID": image})
                    result = probe.run(*probe.compose, "config", "--format", "json")
                    app = json.loads(result.stdout)["services"]["localrag"]
                    self.assertEqual(app.get("cpus", 0), 6 if limits else 0)
                    self.assertEqual(int(app.get("mem_limit", 0)), 10 * 1024**3 if limits else 0)

    def test_nonroot_phase_reaches_the_entrypoint_without_shell_expansion(self):
        for phase in ("first", "recreated", "restored", "rejected"):
            with self.subTest(phase=phase):
                config = self.config(overlay="compose-nonroot-probe.yml",
                                     COMPOSE_PROJECT_NAME="localrag-probe-test",
                                     LOCALRAG_TEST_SERVER_IMAGE_ID="sha256:" + "b" * 64,
                                     LOCALRAG_PROBE_PHASE=phase,
                                     LOCALRAG_PROBE_PREFIX="restored_" if phase == "restored" else "")
                app = config["services"]["localrag"]
                self.assertEqual(app["command"], ["python", "/probe/nonroot-probe.py", phase, "localrag-probe-test"])
                self.assertIsNone(app.get("entrypoint"))

    def test_nonroot_probe_uses_the_built_application_and_no_host_code(self):
        image = "sha256:" + "b" * 64
        config = self.config(overlay="compose-nonroot-probe.yml", LOCALRAG_TEST_SERVER_IMAGE_ID=image)
        app = config["services"]["localrag"]
        self.assertEqual(app["image"], image)
        self.assertEqual(app["command"], ["python", "/probe/nonroot-probe.py", "first", config["name"]])
        self.assertEqual(app["pull_policy"], "never")
        self.assertNotIn("build", app)
        self.assertIsNone(app.get("entrypoint"))
        self.assertNotIn("PYTHONPATH", app["environment"])
        self.assertEqual(app["network_mode"], "none")
        self.assertFalse(app.get("ports"))
        binds = {v["target"]: v for v in app["volumes"] if v["type"] == "bind"}
        self.assertEqual(set(binds), {"/data/documents", "/probe/nonroot-probe.py"})
        self.assertTrue(all(v["read_only"] for v in binds.values()))
        self.assertEqual(Path(binds["/probe/nonroot-probe.py"]["source"]).resolve(),
                         (ROOT / "tests/cli/nonroot-probe.py").resolve())
        self.assertEqual(app["environment"]["LOCALRAG_API_KEYS_FILE"], "/run/secrets/localrag_api_keys")
        self.assertEqual(app["secrets"][0]["source"], "localrag_api_keys")

    def test_recovery_replaces_only_the_two_disposable_state_volumes(self):
        def render(prefix):
            config = self.config(overlay="compose-nonroot-probe.yml",
                                 LOCALRAG_TEST_SERVER_IMAGE_ID="sha256:" + "b" * 64,
                                 LOCALRAG_PROBE_PREFIX=prefix)
            app = config["services"]["localrag"]
            mounts = {m["target"]: m for m in app["volumes"]}
            self.assertEqual(len(mounts), len(app["volumes"]))
            for name in ("vectorstore", "profile"):
                mount = mounts["/data/" + name]
                self.assertEqual(mount["type"], "volume")
                self.assertEqual(mount["source"], prefix + name)
                volume = config["volumes"][prefix + name]
                self.assertFalse(volume.get("external"))
                self.assertEqual(volume["name"], config["name"] + "_" + prefix + name)
            return app, mounts

        original, mounts = render("")
        recovery, restored = render("restored_")
        self.assertEqual(set(mounts), set(restored))
        self.assertEqual({p for p in mounts if mounts[p] != restored[p]},
                         {"/data/vectorstore", "/data/profile"})
        self.assertEqual(mounts["/data/home"]["source"], "home")
        self.assertEqual({k: v for k, v in original.items() if k != "volumes"},
                         {k: v for k, v in recovery.items() if k != "volumes"})

    def test_isolated_probes_mount_only_the_files_each_needs(self):
        for overlay, expected in (
            ("compose-secret-probe.yml", {"/backend/localrag": "localrag",
                                          "/probe/secret-probe.py": "tests/cli/secret-probe.py"}),
            ("compose-launcher-probe.yml", {"/app/main.py": "tests/cli/launcher-fixture.py"}),
        ):
            with self.subTest(overlay=overlay):
                app = self.config(overlay=overlay, LOCALRAG_TEST_SERVER_SOURCE=ROOT.as_posix(),
                                  LOCALRAG_TEST_SERVER_IMAGE_ID="sha256:" + "b" * 64)["services"]["localrag"]
                if overlay == "compose-launcher-probe.yml":
                    self.assertEqual(app["image"], "sha256:" + "b" * 64)
                    self.assertEqual(app["command"], ["localrag", "serve", "--mode", "server",
                                                      "--host", "0.0.0.0", "--port", "7860"])
                self.assertEqual(app["network_mode"], "none")
                self.assertFalse(app.get("ports"))
                self.assertNotIn("build", app)
                self.assertEqual(app["pull_policy"], "never")
                mounts = {v["target"]: v for v in app["volumes"] if v["type"] == "bind"}
                self.assertEqual(set(mounts), {"/data/documents", *expected})
                for target, name in expected.items():
                    self.assertTrue(mounts[target]["read_only"])
                    self.assertFalse(mounts[target]["bind"]["create_host_path"])
                    self.assertEqual(Path(mounts[target]["source"]).resolve(), (ROOT / name).resolve())

    def test_cpu_delivery_security_and_persistence(self):
        config = self.config()
        app = config["services"]["localrag"]
        ollama = config["services"]["ollama"]
        self.assertFalse(ollama.get("ports"))
        self.assertEqual(app["ports"][0]["host_ip"], "127.0.0.1")
        self.assertEqual(app["ports"][0]["target"], 7860)
        self.assertEqual(app["build"]["target"], "server")
        self.assertEqual(app["build"]["args"]["LOCALRAG_TORCH"], "cpu")
        self.assert_bootstrap_privileges(app)
        env = app["environment"]
        self.assertEqual(env["LOCALRAG_AUTH_ENABLED"], "1")
        self.assertEqual(env["LOCALRAG_UI_ENABLED"], "0")
        self.assertEqual(env["LOCALRAG_DOCS_ENABLED"], "0")
        self.assertEqual(env["LOCALRAG_METRICS_ENABLED"], "0")
        self.assertEqual(env["LOCALRAG_MODE"], "server")
        self.assertEqual(env["LOCALRAG_MAX_CONCURRENT_QUERIES"], "1")
        self.assertEqual(env["LOCALRAG_API_KEYS_FILE"], "/run/secrets/localrag_api_keys")
        self.assertEqual(env["LLM_MODEL"], "gemma4:12b-it-qat")
        self.assertEqual(env["LOCALRAG_ALLOWED_MODELS"], env["LLM_MODEL"])
        self.assertEqual(env["LOCALRAG_MAX_BODY_BYTES"], "65536")
        self.assertEqual(env["LOCALRAG_MAX_QUESTION_CHARS"], "8000")
        self.assertEqual(env["LOCALRAG_MAX_TOP_K"], "50")
        self.assertEqual(env["EMBED_MODEL"], "intfloat/multilingual-e5-large")
        mounts = {item["target"]: item for item in app["volumes"]}
        self.assertTrue(mounts["/data/documents"]["read_only"])
        self.assertFalse(mounts["/data/documents"]["bind"]["create_host_path"])
        for path in ["/data/vectorstore", "/data/hf_cache", "/data/profile", "/data/logs", "/data/home"]:
            self.assertEqual(mounts[path]["type"], "volume")
        self.assertIn("/health/ready", app["healthcheck"]["test"][-1])
        self.assertEqual(app["command"], ["localrag", "serve", "--mode", "server", "--host", "0.0.0.0", "--port", "7860"])
        self.assertTrue(app["secrets"])
        secret_mode = app["secrets"][0]["mode"]
        self.assertEqual(int(secret_mode, 8) if isinstance(secret_mode, str) else secret_mode, 0o440)
        self.assertTrue(any(item.startswith("/run/localrag:") for item in app["tmpfs"]))
        self.assertTrue(app["cpus"])
        self.assertTrue(app["mem_limit"])
        self.assertFalse(ollama.get("deploy", {}).get("resources", {}).get("reservations", {}).get("devices"))

    def test_scanned_pdf_option_matches_image_build_and_indexing(self):
        for options, value in (({}, "0"), ({"LOCALRAG_PDF_OCR": "1"}, "1")):
            service = self.config(**options)["services"]["localrag"]
            self.assertEqual(service["build"]["args"]["LOCALRAG_PDF_OCR"], value)
            self.assertEqual(service["environment"]["LOCALRAG_PDF_OCR"], value)

    def test_only_server_receives_model_api_credentials(self):
        settings = {
            "LOCALRAG_ANSWER_API_BASE_URL": "https://answers.test/v1",
            "LOCALRAG_ANSWER_API_KEY": "test-chat-key",
            "LOCALRAG_EMBEDDING_API_BASE_URL": "https://search.test/v1",
            "LOCALRAG_EMBEDDING_API_KEY": "test-search-key",
        }
        services = self.config(**settings)["services"]
        app = services["localrag"]["environment"]
        self.assertEqual({name: app.get(name) for name in settings}, settings)
        for value in settings.values():
            self.assertNotIn(value, json.dumps(services["ollama"]))

    def test_only_the_default_model_is_allowed_unless_the_operator_supplies_a_list(self):
        model = "team/text:small"
        for allowed in (None, model + ",team/other", "team/other", ""):
            with self.subTest(allowed=allowed):
                variables = {} if allowed is None else {"LOCALRAG_ALLOWED_MODELS": allowed}
                env = self.config(LLM_MODEL=model, **variables)["services"]["localrag"]["environment"]
                self.assertEqual(env["LLM_MODEL"], model)
                self.assertEqual(env["LOCALRAG_ALLOWED_MODELS"], model if allowed is None else allowed)

    def test_operator_settings_reach_the_service_without_overriding_auth_or_mounts(self):
        for mode, gpu in (("api-only", False), ("server", True)):
            with self.subTest(mode=mode, gpu=gpu):
                options = dict(LOCALRAG_MODE=mode, LOCALRAG_UI_ENABLED="1", LOCALRAG_DOCS_ENABLED="1",
                               LOCALRAG_METRICS_ENABLED="1", LOCALRAG_MAX_BODY_BYTES="4096",
                               LOCALRAG_MAX_QUESTION_CHARS="250", LOCALRAG_MAX_TOP_K="3",
                               LOCALRAG_MAX_QUEUE_SIZE="0", LOCALRAG_QUERY_TIMEOUT_SECONDS="60")
                app = self.config(gpu=gpu, **options, LOCALRAG_AUTH_ENABLED="0", LOCALRAG_API_KEY="fixture",
                                  LOCALRAG_DOCS_ROOT="/outside", LOCALRAG_MAX_CONCURRENT_QUERIES="2",
                                  LOCALRAG_API_KEYS_FILE="/outside.json")["services"]["localrag"]
                env = app["environment"]
                self.assertEqual(app["command"][2:4], ["--mode", mode])
                self.assertEqual({name: env.get(name) for name in options}, options)
                self.assertEqual(env["LOCALRAG_AUTH_ENABLED"], "1")
                self.assertEqual(env["LOCALRAG_MAX_CONCURRENT_QUERIES"], "1")
                self.assertEqual(env["LOCALRAG_API_KEYS_FILE"], "/run/secrets/localrag_api_keys")
                self.assertEqual(env["LOCALRAG_DOCS_ROOT"], "/data/documents")
                self.assertNotIn("LOCALRAG_API_KEY", env)

    def test_pc_init_selects_compose_files_and_mounts_without_manual_edits(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            for name in ("server", "server.pc", "server.ollama-models", "server.e5", "server.subnet"):
                shutil.copyfile(ROOT / f"docker-compose.{name}.yml", root / f"docker-compose.{name}.yml")
            documents = "Документы John's #1 $HOME"
            e5 = "hf_cache/hub/models--intfloat--multilingual-e5-large"
            revision = "a" * 40
            for sub in (documents, "models/blobs", "models/manifests/registry.ollama.ai/library/phi3",
                        f"{e5}/refs", f"{e5}/snapshots/{revision}"):
                (root / sub).mkdir(parents=True)
            (root / e5 / "refs/main").write_text(revision, encoding="ascii")
            for name in ("config.json", "tokenizer.json", "model.safetensors"):
                (root / e5 / "snapshots" / revision / name).write_bytes(b"fixture")
            (root / "models/manifests/registry.ollama.ai/library/phi3/mini").touch()
            installed = os.environ.get("LOCALRAG_TEST_INSTALLED_CLI")
            cli = [str(Path(installed).resolve())] if installed else [sys.executable, "-I", "-B", str(ROOT / "localrag/cli.py")]
            env = {k: v for k, v in os.environ.items() if not k.startswith(("LOCALRAG_", "OLLAMA_", "COMPOSE_"))
                   and k not in ("LLM_MODEL", "EMBED_MODEL")}

            def invoke(argv):
                result = subprocess.run(argv, cwd=root, env=env, encoding="utf-8",
                                        capture_output=True, timeout=30)
                self.assertEqual(result.returncode, 0, result.stderr)
                return json.loads(result.stdout)

            result = invoke([*cli, "server", "init", "--pc", documents, "--model", "phi3:mini",
                             "--ollama-models", "models", "--e5-cache", "hf_cache", "--directory", "my keys",
                             "--subnet", "10.252.0.0/28", "--port", "7861", "--json"])
            self.assertEqual(result["env_file"], ".env.server")
            self.assertEqual(result["server"], "http://127.0.0.1:7861")
            self.assertEqual(result["next_command"], "docker compose --env-file .env.server up --build --wait")
            config = invoke(["docker", "compose", "--env-file", ".env.server", "config", "--format", "json"])
            app, ollama = (config["services"][name] for name in ("localrag", "ollama"))
            binding, = app["ports"]
            self.assertEqual((binding["host_ip"], binding["published"], binding["target"]),
                             ("127.0.0.1", "7861", 7860))
            self.assertFalse(ollama.get("ports"))
            self.assertEqual(app["environment"]["LLM_MODEL"], "phi3:mini")
            self.assertEqual(app["environment"]["LOCALRAG_ALLOWED_MODELS"], "phi3:mini")
            self.assertEqual(app["environment"]["LOCALRAG_MODEL_CHANGES_ENABLED"], "0")
            self.assertEqual(app["environment"]["HF_HUB_OFFLINE"], "1")
            self.assertIn(Path(app["environment"]["LOCALRAG_CORPUS_BIND"]),
                          (root / documents, root / documents.replace("$", "$$")))
            for service in (app, ollama):
                self.assertFalse(service.get("cpus") or service.get("mem_limit"))
            self.assertEqual(ollama["deploy"]["resources"]["reservations"]["devices"][0]["driver"], "nvidia")
            self.assertEqual(config["networks"]["backend"]["ipam"]["config"][0]["subnet"], "10.252.0.0/28")
            # Compose can escape a literal $ as $$ when serializing config for reuse.
            binds = {m["target"]: m for service in (app, ollama)
                     for m in service["volumes"] if m["type"] == "bind"}
            for target, folder in (("/data/documents", documents), ("/cached-models", "models"),
                                   ("/data/hf_cache/hub/models--intfloat--multilingual-e5-large", e5)):
                self.assertTrue(binds[target]["read_only"])
                expected = root / folder
                self.assertIn(Path(binds[target]["source"]), (expected, Path(str(expected).replace("$", "$$"))))
            self.assertEqual(Path(config["secrets"]["localrag_api_keys"]["file"]),
                             root / "my keys/localrag-api-keys.json")
            for key in ("query.key", "admin.key"):
                token = (root / "my keys" / key).read_text().strip()
                self.assertNotIn(token, (root / ".env.server").read_text(encoding="utf-8"))
                self.assertNotIn(token, str(result))

    def test_pc_init_model_apis_need_no_ollama_or_secrets_in_arguments(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            for name in ("docker-compose.server.yml", "docker-compose.server.pc.yml"):
                shutil.copyfile(ROOT / name, root / name)
            (root / "docs").mkdir()
            env = {k: v for k, v in os.environ.items() if not k.startswith(("LOCALRAG_", "OLLAMA_", "COMPOSE_"))
                   and k not in ("LLM_MODEL", "EMBED_MODEL")}
            installed = os.environ.get("LOCALRAG_TEST_INSTALLED_CLI")
            cli = [str(Path(installed).resolve())] if installed else [
                sys.executable, "-I", "-B", "-S", str(ROOT / "localrag/cli.py")]
            answer = "http://host.docker.internal:1234/v1"
            search = "https://search.invalid/v1"
            result = subprocess.run([*cli, "server", "init", "--pc", "docs", "--model", "team/Chat-v2",
                                     "--answer-api", answer + "/", "--embedding-api", search,
                                     "--embedding-model", "team/search-1", "--json"], cwd=root,
                                    env={**env, "LOCALRAG_ANSWER_API_KEY": "PRIVATE"},
                                    capture_output=True, encoding="utf-8", timeout=30, check=True)
            data = json.loads(result.stdout)
            self.assertIn("answer API receives questions", data["message"])
            self.assertIn("embedding API receives document text", data["message"])
            self.assertEqual(data["next_command"], "docker compose --env-file .env.server up -d --build --no-deps localrag")
            settings = (root / ".env.server").read_text(encoding="utf-8")
            self.assertNotIn("PRIVATE", result.stdout + result.stderr + settings)
            for role in ("ANSWER", "EMBEDDING"):
                self.assertIn(f"# LOCALRAG_{role}_API_KEY=", settings)
            rendered = subprocess.run(["docker", "compose", "--env-file", ".env.server", "config", "--format", "json"],
                                      cwd=root, env=env, encoding="utf-8", capture_output=True, timeout=30, check=True)
            app = json.loads(rendered.stdout)["services"]["localrag"]
            self.assertFalse(app.get("deploy") or app.get("cpus") or app.get("mem_limit"))
            values = app["environment"]
            self.assertEqual(values["LLM_MODEL"], "team/Chat-v2")
            self.assertEqual(values["LOCALRAG_ALLOWED_MODELS"], "team/Chat-v2")
            self.assertEqual(values["EMBED_MODEL"], "team/search-1")
            self.assertEqual(values["LOCALRAG_ANSWER_API_BASE_URL"], answer)
            self.assertEqual(values["LOCALRAG_EMBEDDING_API_BASE_URL"], search)
            self.assertFalse(values["LOCALRAG_ANSWER_API_KEY"] or values["LOCALRAG_EMBEDDING_API_KEY"])

    def test_workstation_reserves_gpu_for_ollama_and_keeps_cpu_search(self):
        config = self.config(pc=True)
        self.assertFalse(config["networks"]["backend"].get("ipam", {}).get("config"))
        app, ollama = (config["services"][name] for name in ("localrag", "ollama"))
        for service in (app, ollama):
            self.assertFalse(service.get("cpus"))
            self.assertFalse(service.get("mem_limit"))
        self.assertNotIn("deploy", app)
        self.assertEqual(app["build"]["args"]["LOCALRAG_TORCH"], "cpu")
        self.assertEqual(ollama["deploy"]["resources"]["reservations"]["devices"],
                         [{"driver": "nvidia", "count": 1, "capabilities": ["gpu"]}])
        self.assertFalse(ollama.get("ports"))
        self.assertEqual(app["ports"][0]["host_ip"], "127.0.0.1")

    def test_workstation_keeps_model_between_questions_without_changing_shared_hosts(self):
        for value in (None, "5m", "0"):
            with self.subTest(value=value):
                options = {} if value is None else {"OLLAMA_KEEP_ALIVE": value}
                services = self.config(pc=True, ollama_models=True,
                                       LOCALRAG_OLLAMA_MODELS=str(ROOT / "models"), **options)["services"]
                env = services["ollama"].get("environment", {})
                self.assertEqual(env.get("OLLAMA_KEEP_ALIVE"), value or "30m")
                self.assertEqual(env["OLLAMA_MODELS"], "/cached-models")
                self.assertNotIn("OLLAMA_KEEP_ALIVE", services["localrag"]["environment"])
        for gpu in (False, True):
            service = self.config(gpu=gpu, OLLAMA_KEEP_ALIVE="30m")["services"]["ollama"]
            self.assertNotIn("OLLAMA_KEEP_ALIVE", service.get("environment", {}))

    def test_workstation_subnet_requires_an_explicit_range(self):
        missing = self.render(pc=True, subnet=True)
        self.assertNotEqual(missing.returncode, 0)
        self.assertIn("LOCALRAG_SUBNET", missing.stderr)
        config = self.config(pc=True, subnet=True, LOCALRAG_SUBNET="10.252.0.0/28")
        self.assertEqual(config["networks"]["backend"]["ipam"]["config"], [{"subnet": "10.252.0.0/28"}])

    def test_existing_model_directories_are_independent_and_read_only(self):
        names = {"ollama_models": "LOCALRAG_OLLAMA_MODELS", "e5": "LOCALRAG_E5_CACHE"}
        for option, variable in names.items():
            missing = self.render(pc=True, **{option: True})
            self.assertNotEqual(missing.returncode, 0)
            self.assertIn(variable, missing.stderr)
        paths = {name: str(ROOT / "model files" / key) for key, name in names.items()}
        for use_ollama, use_e5 in [(True, False), (False, True), (True, True)]:
            services = self.config(pc=True, ollama_models=use_ollama, e5=use_e5, **paths)["services"]
            app, ollama = services["localrag"], services["ollama"]
            for service, key, enabled, target in [
                (ollama, "ollama_models", use_ollama, "/cached-models"),
                (app, "e5", use_e5, "/data/hf_cache/hub/models--intfloat--multilingual-e5-large"),
            ]:
                mounts = {m["target"]: m for m in service["volumes"]}
                self.assertEqual(target in mounts, enabled)
                if enabled:
                    bind = mounts[target]
                    self.assertEqual((bind["type"], Path(bind["source"])), ("bind", Path(paths[names[key]])))
                    self.assertTrue(bind["read_only"])
                    self.assertFalse(bind.get("bind", {}).get("create_host_path", False))
            self.assertEqual(app["environment"].get("LOCALRAG_MODEL_CHANGES_ENABLED", "1"), "0" if use_ollama else "1")
            self.assertEqual(app["environment"].get("HF_HUB_OFFLINE"), "1" if use_e5 else None)
            self.assertEqual(ollama.get("environment", {}).get("OLLAMA_MODELS"), "/cached-models" if use_ollama else None)
            self.assertFalse(ollama.get("ports"))

    def test_gpu_override_preserves_secure_base(self):
        config = self.config(gpu=True)
        app = config["services"]["localrag"]
        self.assertEqual(app["build"]["args"]["LOCALRAG_TORCH"], "default")
        self.assertNotEqual(app["image"], self.config()["services"]["localrag"]["image"])
        for name in ["ollama", "localrag"]:
            device = config["services"][name]["deploy"]["resources"]["reservations"]["devices"][0]
            self.assertEqual(device["driver"], "nvidia")
            self.assertEqual(device["count"], 1)
            self.assertEqual(device["capabilities"], ["gpu"])
        self.assertFalse(config["services"]["ollama"].get("ports"))
        self.assertEqual(config["services"]["localrag"]["ports"][0]["host_ip"], "127.0.0.1")


if __name__ == "__main__":
    unittest.main()
