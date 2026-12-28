"""Opt-in actual server-target lifecycle; tiny local BoW, no model downloads."""
from contextlib import ExitStack, contextmanager
import hashlib
import json
import os
from pathlib import Path
import runpy
import signal
import stat
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
import uuid


ROOT = Path(__file__).resolve().parents[2]
ServerProbe = runpy.run_path(str(Path(__file__).with_name("probe_image.py")))["ServerProbe"]


def check_application(report, expected):
    # Keep only a summary in the public test log. Pin names and bytes independently
    # on the host. No product file or source directory is mounted into the image.
    actual = report.pop("application_inputs")
    for name in sorted(expected.keys() | actual.keys()):
        if name not in expected or actual.get(name) != expected[name]:
            raise AssertionError(f"Server application differs from candidate at {name}")
    report["application"] = {"files": len(expected),
                             "sha256": hashlib.sha256(json.dumps(expected, sort_keys=True).encode()).hexdigest()}


def create_fixture_corpus(fixture):
    # Only this disposable directory is mounted. A host umask of 0077 must
    # not block the container's service UID. The parent and keys stay private.
    corpus = fixture / "corpus"
    corpus.mkdir()
    document = corpus / "contract.txt"
    document.write_text("The fixture contract stores records in the Cedar vault.", encoding="utf-8")
    if os.name == "posix":
        corpus.chmod(0o755)
        document.chmod(0o644)
    return corpus


class EvidenceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # Import only the validators. The lifecycle is behind the script entry point.
        cls.probe = runpy.run_path(str(Path(__file__).with_name("nonroot-probe.py")))

    def test_application_read_after_drop_matches_build_inventory(self):
        application_inputs = self.probe["application_inputs"]
        build_files = runpy.run_path(str(ROOT / "docker/verify_candidate.py"))["application_files"]
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            names = ("main.py", "VERSION", "app/app.py", "app/locales/en.json", "app/static/flag.svg",
                     "web/templates/server.html", "web/static/js/server.js", "localrag/runtime/server.py")
            for name in (*names, "app/localrag.log", "app/vectorstore/old.py", "app/__pycache__/x.py",
                         "localrag/hf_cache/data.py", "server_profile.json"):
                path = root / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(name.encode())
            expected = {name: hashlib.sha256(name.encode()).hexdigest() for name in names}
            self.assertEqual(build_files(root), set(expected))
            actual = application_inputs(root)
            self.assertEqual(actual, expected)
            report = {"application_inputs": actual, "phase": "restored"}
            check_application(report, expected)
            self.assertEqual(report["phase"], "restored")
            self.assertNotIn("application_inputs", report)
            self.assertEqual(report["application"]["files"], len(names))
            self.assertRegex(report["application"]["sha256"], r"^[a-f0-9]{64}$")
            for change in ("missing", "extra", "modified"):
                inputs = actual.copy()
                if change == "missing":
                    inputs.pop("main.py")
                elif change == "extra":
                    inputs["stale.py"] = "0" * 64
                else:
                    inputs["app/locales/en.json"] = "1" * 64
                with self.subTest(change=change), self.assertRaisesRegex(AssertionError, "differs"):
                    check_application({"application_inputs": inputs}, expected)
            real = Path.read_bytes

            def restricted(path):
                if path.name == "server.js":
                    raise PermissionError("test ACL")
                return real(path)

            with patch.object(Path, "read_bytes", restricted), self.assertRaises(PermissionError):
                application_inputs(root)
            for name in ("app/Dockerfile", "app/app_new.py"):
                with self.subTest(legacy=name):
                    (root / name).write_bytes(b"prototype")
                    self.assertEqual(build_files(root), set(expected))
                    with self.assertRaisesRegex(AssertionError, name):
                        check_application({"application_inputs": application_inputs(root)}, expected)
                    (root / name).unlink()

    def test_only_disposable_corpus_is_made_readable(self):
        with tempfile.TemporaryDirectory() as directory:
            fixture = Path(directory)
            private = fixture / "keys.json"
            private.write_text("private", encoding="utf-8")
            private.chmod(0o600)
            modes = (fixture.stat().st_mode, private.stat().st_mode)
            corpus = create_fixture_corpus(fixture)
            document = corpus / "contract.txt"
            self.assertEqual(list(corpus.iterdir()), [document])
            self.assertIn("Cedar", document.read_text(encoding="utf-8"))
            self.assertEqual((fixture.stat().st_mode, private.stat().st_mode), modes)
            if os.name == "posix":
                self.assertEqual(stat.S_IMODE(corpus.stat().st_mode), 0o755)
                self.assertEqual(stat.S_IMODE(document.stat().st_mode), 0o644)
            with self.assertRaises(FileExistsError):
                create_fixture_corpus(fixture)

    @staticmethod
    def record(request_id, method, route, status, **changes):
        event = {"event_name": "http_request_completed", "event_domain": "http",
                 "correlation_id": request_id, "http_method": method, "http_route": route,
                 "http_status_code": status, "event_outcome": "success" if status == 200 else "validation_error"}
        return "2026-01-01 10:00:00,000 INFO " + json.dumps({**event, **changes}) + "\n"

    def test_records_survive_both_process_and_container_restart(self):
        old = {}
        for index, phase in enumerate(("first", "recreated", "restored")):
            for step, stage in enumerate(("start", "restart"), 1):
                expected = self.probe["expected_events"]("test", phase, stage)
                self.assertEqual(len(expected), 4 * index + 2 * step)
                self.assertTrue(old.items() < expected.items())
                lines = [self.record(key, *values) for key, values in expected.items()]
                streams = [["ordinary warning\n", *lines[:2]], lines[2:]]
                self.assertEqual(self.probe["verify_log_events"](streams, expected, ()), len(expected))
                with self.assertRaises(AssertionError):
                    self.probe["verify_log_events"]([lines[2:]], expected, ())
                old = expected

    def test_missing_empty_unrelated_or_duplicate_logs_cannot_pass(self):
        verify = self.probe["verify_log_events"]
        signature = ("GET", "/health/live", 200)
        expected = {"request": signature}
        line = self.record("request", *signature)
        for streams in ([], [[]], [["request\n", "INFO {bad}\n"]], [[self.record("old", *signature)]],
                        [[line], [line]], [[self.record("request", *signature, event_name="unrelated")]],
                        [[self.record("request", *signature, event_outcome="failure")]],
                        [[self.record("request", "POST", "/health/live", 200)]],
                        [[self.record("request", "GET", "/health/ready", 200)]],
                        [[self.record("request", "GET", "/health/live", 503)]]):
            with self.subTest(streams=streams), self.assertRaises(AssertionError):
                verify(streams, expected, ())
        for index, value in enumerate(self.probe["PRIVATE_VALUES"]):
            with self.subTest(index=index), self.assertRaisesRegex(AssertionError, "Private fixture"):
                verify([[line, "WARNING " + value]], expected, (value,))

    def test_log_check_reads_only_application_files_and_checks_process_output(self):
        check = self.probe["check_logs"]
        expected = self.probe["request_checks"]("test", "first", "start")
        # Windows cannot supply POSIX ownership. Exercise the file selection
        # and parser here, and test the stat contract separately below.
        with tempfile.TemporaryDirectory() as directory, patch.dict(
            check.__globals__, private_metadata=lambda info: {"uid": 10001},
        ):
            logs = Path(directory)
            output = logs / "runtime-stdout.log"
            records = "".join(self.record(key, *values) for key, values in expected.items())
            output.write_text(records, encoding="utf-8")
            with self.assertRaisesRegex(AssertionError, "Missing"):
                check("test", "first", "start", logs)
            self.assertEqual(list(logs.iterdir()), [output])
            (logs / "app.log").write_text(records, encoding="utf-8")
            self.assertEqual(check("test", "first", "start", logs),
                             {"files": {"app.log": {"uid": 10001}}, "events": 2})
            self.assertFalse((logs / "localrag.log").exists())
            output.write_text("warning " + self.probe["PRIVATE_QUESTION"], encoding="utf-8")
            with self.assertRaisesRegex(AssertionError, "Private fixture"):
                check("test", "first", "start", logs)

    def test_profile_fixture_exclusively_creates_the_verified_volume_target(self):
        create = self.probe["create_fixture_profile"]
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "server_profile.json"
            link = Mock(spec=Path)
            link.is_symlink.return_value = True
            link.resolve.return_value = target.with_name("wrong.json")
            with self.assertRaises(AssertionError):
                create(link, target)
            self.assertFalse(target.exists())
            link.resolve.return_value = target
            digest = create(link, target)
            link.open.assert_not_called()
            self.assertEqual(digest, hashlib.sha256(target.read_bytes()).hexdigest())
            role, = json.loads(target.read_bytes())["custom_roles"]
            self.assertEqual(role["prompt"], self.probe["PRIVATE_PROMPT"])
            self.assertEqual(role["id"], "custom-nonroot")
            target.write_bytes(b"existing profile")
            with self.assertRaises(FileExistsError):
                create(link, target)
            self.assertEqual(target.read_bytes(), b"existing profile")

    def test_profile_requires_link_unchanged_bytes_and_public_role_fields(self):
        check = self.probe["check_profile"]
        link, profile = Mock(), Mock()
        link.is_symlink.return_value = True
        link.resolve.return_value = profile
        profile.lstat.return_value = SimpleNamespace(st_mode=stat.S_IFREG | 0o600, st_uid=10001, st_gid=10001)
        profile.read_bytes.return_value = b"fixture"
        digest = hashlib.sha256(b"fixture").hexdigest()
        role = {"id": "custom-nonroot", "name": "Nonroot persistence", "custom": True}
        data = {"roles": [role]}
        self.assertEqual(check(link, profile, digest, data), {"mode": "0600", "uid": 10001, "gid": 10001})
        link.resolve.assert_called_once_with(strict=True)
        for invalid in [{"roles": []}, {"roles": [role, role]}, {"roles": [{**role, "prompt": "detail"}]},
                        {**data, "extra": self.probe["PRIVATE_PROMPT"]}]:
            with self.subTest(data=invalid), self.assertRaises(AssertionError):
                check(link, profile, digest, invalid)
        with self.assertRaises(AssertionError):
            check(link, profile, "different", data)
        link.is_symlink.return_value = False
        with self.assertRaises(AssertionError):
            check(link, profile, digest, data)
        link.is_symlink.return_value = True
        link.resolve.return_value = Mock()
        with self.assertRaises(AssertionError):
            check(link, profile, digest, data)

    def test_web_preferences_stay_on_original_volume(self):
        check = self.probe["check_web_state"]
        with tempfile.TemporaryDirectory() as directory, patch.dict(
                check.__globals__, private_metadata=Mock()):
            index = Path(directory)
            path = index / "app_state.json"
            self.assertEqual(check(index, "restored"), "absent")
            with self.assertRaises(FileNotFoundError):
                check(index, "recreated")
            path.write_bytes(self.probe["WEB_STATE_FIXTURE"])
            for phase in ("first", "recreated"):
                self.assertEqual(check(index, phase), "preserved")
            with self.assertRaisesRegex(AssertionError, "Unexpected Web preferences"):
                check(index, "restored")
            path.write_bytes(path.read_bytes() + b" ")
            with self.assertRaisesRegex(AssertionError, "Server changed Web preferences"):
                check(index, "first")

    def test_invalid_backup_or_used_volumes_fail_before_the_first_write(self):
        save = self.probe["save_fixture"]
        restore = self.probe["restore_fixture"]
        with tempfile.TemporaryDirectory() as directory, patch.dict(
                save.__globals__, private_metadata=Mock()):
            root = Path(directory)
            corpus = create_fixture_corpus(root)
            index, roles, backup = root / "index", root / "roles", root / "backup"
            target, profiles = root / "empty", root / "profiles"
            for folder in (index, roles, target, profiles):
                folder.mkdir()
            (index / "index.faiss").write_bytes(b"fixture vectors")
            (index / "index.pkl").write_bytes(b"fixture documents")
            (index / "index.meta.json").write_text('{"index_revision":"idx_saved"}')
            (index / "app_state.json").write_bytes(self.probe["WEB_STATE_FIXTURE"])
            profile = roles / "server_profile.json"
            profile.write_bytes(b'{"custom_roles":[]}')
            (roles / "unrelated.json").write_bytes(b"excluded")
            snapshot = save(index, roles, corpus, backup, "idx_saved")
            self.assertEqual({p.name for p in backup.iterdir()},
                             {"index.faiss", "index.pkl", "index.meta.json", "server_profile.json"})
            with self.assertRaises(FileExistsError):
                save(index, roles, corpus, backup, "idx_saved")

            def reject(expected):
                before = [list(d.iterdir()) for d in (target, profiles)]
                with self.assertRaises((AssertionError, FileNotFoundError)):
                    restore(target, profiles, corpus, backup, expected)
                self.assertEqual([list(d.iterdir()) for d in (target, profiles)], before)

            reject({**snapshot, "revision": "idx_other"})
            for file in [*backup.iterdir(), corpus / "contract.txt"]:
                with self.subTest(file=file.name):
                    original = file.read_bytes()
                    file.unlink()
                    reject(snapshot)
                    file.write_bytes(original + b" ")
                    reject(snapshot)
                    file.write_bytes(original)
            for path in (target / "unrelated", profiles / "server_profile.json"):
                path.write_bytes(b"keep")
                reject(snapshot)
                self.assertEqual(path.read_bytes(), b"keep")
                path.unlink()
            restore(target, profiles, corpus, backup, snapshot)
            self.assertEqual((profiles / profile.name).read_bytes(), profile.read_bytes())
            self.assertEqual(self.probe["check_web_state"](index, "first"), "preserved")
            self.assertEqual(self.probe["check_web_state"](target, "restored"), "absent")
            for name in ("index.faiss", "index.pkl", "index.meta.json"):
                self.assertEqual((target / name).read_bytes(), (index / name).read_bytes())
            reject(snapshot)

    def test_readiness_alone_cannot_prove_restoration(self):
        check = self.probe["check_loaded"]
        loaded = dict(status="ready_loaded", ready=True, needs_reindex=False,
                      index_revision="idx_saved", indexed_file_count=1)
        check(loaded, "idx_saved")
        for change in ({"status": "ready_ask"}, {"index_revision": "idx_rebuilt"},
                       {"needs_reindex": True}, {"ready": False}, {"indexed_file_count": 0}):
            with self.subTest(change=change), self.assertRaises(AssertionError):
                check({**loaded, **change}, "idx_saved")

    def test_readonly_fixture_has_its_own_query_and_admin_keys(self):
        create = self.probe["temporary_secret"]
        private_dir = SimpleNamespace(st_mode=stat.S_IFDIR | 0o700, st_uid=10001, st_gid=10001)
        private_file = SimpleNamespace(st_mode=stat.S_IFREG | 0o440, st_uid=10001, st_gid=10001)
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            staged = root / "staged.json"
            staged.write_bytes(b"unchanged")
            # Only the ownership and mode are simulated. Exercise real file creation,
            # JSON, key separation and cleanup without relying on Windows ACLs.
            with patch.object(Path, "lstat", side_effect=[private_dir, private_file]):
                with create(root, 0o440) as (path, info):
                    self.assertNotEqual(path, staged)
                    self.assertEqual(info, {"uid": 10001, "gid": 10001, "mode": "0440"})
                    records = json.loads(path.read_bytes())["keys"]
                    self.assertEqual(len(records), 2)
                    for role, version in (("query", 5), ("admin", 6)):
                        key = f"{role}-fixture-token-{version:016d}".encode()
                        self.assertNotIn(key, path.read_bytes())
                        self.assertIn({"id": role, "role": role, "sha256": hashlib.sha256(key).hexdigest()}, records)
            self.assertEqual(list(root.iterdir()), [staged])
            self.assertEqual(staged.read_bytes(), b"unchanged")

    def test_startup_rejection_requires_specific_exit_and_safe_output(self):
        rejected = self.probe["rejected_secret_modes"]
        staged_env = {"LOCALRAG_API_KEYS_FILE": "original"}
        reason = b"LocalRAG startup failed. Invalid or inaccessible API key secret file.\n"

        @contextmanager
        def fixture(folder, mode):
            yield folder / f"{mode:04o}", {"mode": f"{mode:04o}", "uid": 10001, "gid": 10001}

        def readable(path, flags):
            self.assertEqual(flags, os.R_OK)
            return path.name != "0000"

        with patch.dict(rejected.__globals__, temporary_secret=fixture), patch.object(os, "access", readable), \
                patch.object(subprocess, "run") as run:
            run.return_value = SimpleNamespace(returncode=1, stdout=b"", stderr=reason)
            records = rejected(Path("fixture"), staged_env)
            self.assertEqual([row["mode"] for row in records], ["0444", "0644", "0620", "0602", "0000"])
            self.assertEqual([row["readable"] for row in records], [True] * 4 + [False])
            self.assertEqual(run.call_count, len(records))
            for invocation, record in zip(run.call_args_list, records):
                env = invocation.kwargs["env"]
                self.assertEqual(Path(env["LOCALRAG_API_KEYS_FILE"]), Path("fixture") / record["mode"])
                self.assertEqual(env["LOCALRAG_SKIP_STARTUP"], "1")
            self.assertEqual(staged_env, {"LOCALRAG_API_KEYS_FILE": "original"})
            for code, out, err in [(0, b"", reason), (1, b"", b"unrelated failure"),
                                   (1, b"private", reason), (1, b"", b"private\n" + reason)]:
                run.return_value = SimpleNamespace(returncode=code, stdout=out, stderr=err)
                with self.assertRaisesRegex(AssertionError, "^Unexpected secret rejection diagnostic or exit$"):
                    rejected(Path("fixture"), staged_env)

    def test_shutdown_requires_new_uvicorn_messages_for_the_expected_pid(self):
        stop = self.probe["stop_service"]
        lines = [b"INFO:     Shutting down\n", b"INFO:     Waiting for application shutdown.\n",
                 b"INFO:     Application shutdown complete.\n", b"INFO:     Finished server process [102]\n"]
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "output.log"

            def attempt(code, messages, *, present=False):
                # Previous run in the same log and PID namespace.
                output.write_bytes(b"".join(lines))
                process = Mock(pid=102)
                process.poll.return_value = None
                process.wait.return_value = code

                def terminate():
                    with output.open("ab") as stream:
                        stream.writelines(messages)

                process.terminate.side_effect = terminate
                with patch.object(Path, "exists", return_value=present):
                    result = stop(process, output)
                process.terminate.assert_called_once_with()
                process.wait.assert_called_once_with(timeout=30)
                process.kill.assert_not_called()
                return result

            for code in (0, -signal.SIGTERM):
                with self.subTest(code=code):
                    self.assertEqual(attempt(code, [lines[0], b"INFO:     Waiting for connections to close.\n",
                                                    *lines[1:]]),
                                     {"pid": 102, "method": "SIGTERM", "exit_code": code,
                                      "application_shutdown": "complete"})
            for code in (1, -9, 137):
                with self.subTest(code=code), self.assertRaisesRegex(AssertionError, "Unexpected service exit"):
                    attempt(code, lines)
            with self.assertRaisesRegex(AssertionError, "Unexpected service exit"):
                attempt(0, lines, present=True)
            for index, messages in enumerate([
                [], lines[1:], lines[:1] + lines[2:], lines[:2] + lines[3:], lines[:-1],
                [lines[0], lines[2], lines[1], lines[3]], lines + lines,
                [*lines[:-1], lines[-1].replace(b"102", b"999")],
                [*lines[:2], b"INFO:     ASGI 'lifespan' protocol appears unsupported.\n", *lines[2:]],
                [*lines[:2], b"ERROR:    Application shutdown failed. Exiting.\n", *lines[2:]],
            ]):
                with self.subTest(case=index), self.assertRaisesRegex(AssertionError, "shutdown"):
                    attempt(-signal.SIGTERM, messages)

    def test_shutdown_never_accepts_early_exit_or_forced_cleanup(self):
        stop = self.probe["stop_service"]
        process = Mock(pid=104)
        process.poll.return_value = 0
        output = Mock()
        with self.assertRaisesRegex(AssertionError, "before the stop request"):
            stop(process, output)
        process.terminate.assert_not_called()
        process.poll.return_value = None
        process.wait.side_effect = [subprocess.TimeoutExpired("serve", 30), -9]
        with self.assertRaisesRegex(AssertionError, "forced cleanup"):
            stop(process, output)
        process.terminate.assert_called_once_with()
        process.kill.assert_called_once_with()
        self.assertEqual([call.kwargs["timeout"] for call in process.wait.call_args_list], [30, 5])
        output.open.assert_not_called()

    def test_each_launched_process_must_drop_privileges(self):
        check = self.probe["check_process"]
        ids = "10001 10001 10001 10001"
        status = f"Uid: {ids}\nGid: {ids}\nCapEff: 00000000\nNoNewPrivs: 1\n"
        with patch.object(Path, "read_text", return_value=status) as read:
            check(102)
            for change in (("Uid: 10001", "Uid: 0"), ("Gid: 10001", "Gid: 0"),
                           ("00000000", "00000001"), ("NoNewPrivs: 1", "NoNewPrivs: 0")):
                read.return_value = status.replace(*change)
                with self.subTest(field=change[0]), self.assertRaises(AssertionError):
                    check(103)

    def test_only_service_private_files_and_directories(self):
        check = self.probe["private_metadata"]
        file_mode = stat.S_IFREG | 0o600
        info = SimpleNamespace(st_mode=file_mode, st_uid=10001, st_gid=10001)
        self.assertEqual(check(info), {"uid": 10001, "gid": 10001, "mode": "0600"})
        for mode, uid, gid in [(file_mode, 0, 10001), (file_mode, 10001, 0), (file_mode | 0o040, 10001, 10001),
                               (stat.S_IFLNK | 0o600, 10001, 10001), (stat.S_IFDIR | 0o600, 10001, 10001)]:
            with self.subTest(mode=mode, uid=uid, gid=gid), self.assertRaises(AssertionError):
                check(SimpleNamespace(st_mode=mode, st_uid=uid, st_gid=gid))
        info.st_mode = stat.S_IFDIR | 0o700
        self.assertEqual(check(info, directory=True)["mode"], "0700")

    def test_mount_flags_come_from_the_effective_mount_not_the_superblock(self):
        check = self.probe["check_mounts"]
        mounts = ("7 1 0:42 / /run/localrag rw,nosuid,nodev,noexec - tmpfs tmpfs rw\n"
                  "8 1 0:43 /key /run/secrets/localrag_api_keys ro,nosuid - ext4 disk rw\n"
                  "9 1 0:43 /docs /data/documents ro,relatime shared:2 - ext4 disk rw\n")
        check(mounts)
        for old, new in [("tmpfs tmpfs", "ext4 disk"), (",noexec", ""), (",nosuid,nodev", ""),
                         ("ro,relatime", "rw,relatime"), ("ro,nosuid", "rw,nosuid"),
                         ("/run/localrag ", "/run/elsewhere ")]:
            with self.subTest(old=old), self.assertRaises((AssertionError, KeyError)):
                check(mounts.replace(old, new))


@unittest.skipUnless(os.environ.get("LOCALRAG_NONROOT_DELIVERY_TEST") == "1", "Opt-in nonroot runtime probe")
class NonrootDeliveryTests(unittest.TestCase):
    def test_real_service_lifecycle_and_rotation(self):
        build_files = runpy.run_path(str(ROOT / "docker/verify_candidate.py"))["application_files"]
        expected = {name: hashlib.sha256((ROOT / name).read_bytes()).hexdigest() for name in build_files(ROOT)}
        with tempfile.TemporaryDirectory() as directory:
            fixture = Path(directory)
            corpus = create_fixture_corpus(fixture)
            secret = fixture / "keys.json"
            project = "localrag-nonroot-probe-" + uuid.uuid4().hex[:10]
            image = os.environ.get("LOCALRAG_TEST_SERVER_IMAGE_ID", "")
            env = {"LOCALRAG_KEYS_PATH": str(secret), "LOCALRAG_DOCUMENTS_PATH": str(corpus),
                   "LOCALRAG_TEST_SERVER_IMAGE_ID": image, "LLM_MODEL": "fixture:tiny",
                   "LOCALRAG_UI_ENABLED": "1", "LOCALRAG_MAX_BODY_BYTES": "4096",
                   "LOCALRAG_MAX_QUESTION_CHARS": "250", "LOCALRAG_MAX_TOP_K": "3"}
            with ExitStack() as cleanup:
                containers = set()
                for step, phase in enumerate(("first", "recreated", "restored"), 1):
                    if phase != "restored":
                        version = (1, 2) if phase == "first" else (3, 4)
                        secret.write_text(json.dumps({"keys": [{"id": role, "role": role,
                            "sha256": hashlib.sha256(f"{role}-fixture-token-{suffix:016d}".encode()).hexdigest()}
                            for role, suffix in zip(("query", "admin"), version)]}))
                        secret.chmod(0o600)
                    mode = "server" if phase == "first" else "api-only"
                    env["LOCALRAG_MODE"] = mode
                    probe = ServerProbe(project, "compose-nonroot-probe.yml", env)
                    # Compose omits unused volumes. Tear down each selected pair,
                    # even when the last run or its cleanup fails.
                    if phase in ("first", "restored"):
                        cleanup.callback(probe.down)
                    data = probe.run_phase(phase)
                    check_application(data, expected)
                    self.assertNotIn(data["container_id"], containers)
                    containers.add(data["container_id"])
                    self.assertEqual(data["phase"], phase)
                    self.assertEqual(data["service_uid"], 10001)
                    self.assertEqual(data["service_gid"], 10001)
                    private_file = {"mode": "0600", "uid": 10001, "gid": 10001}
                    self.assertEqual(data["staged"], {**private_file, "readable": True})
                    self.assertEqual(data["profile"], private_file)
                    start, restart = data["admission"]
                    self.assertNotEqual(start["pid"], restart["pid"])
                    self.assertEqual(len(data["shutdown"]), 2)
                    for launched, stopped in zip(data["admission"], data["shutdown"]):
                        self.assertIn(stopped["exit_code"], (0, -signal.SIGTERM))
                        self.assertEqual(stopped, {"pid": launched["pid"], "method": "SIGTERM",
                                                   "exit_code": stopped["exit_code"],
                                                   "application_shutdown": "complete"})
                    for observation, expected_mode in [(start, "0600"),
                            (restart, "0440" if phase == "first" else "0600")]:
                        self.assertGreater(observation["pid"], 0)
                        self.assertEqual(observation, {**private_file, "mode": expected_mode,
                            "pid": observation["pid"], "readable": True, "live": 200,
                            "anonymous": 401, "roles": 200})
                    denied = ("0444", "0644", "0620", "0602", "0000") if phase == "first" else ()
                    self.assertEqual(data["rejected"], [
                        {**private_file, "mode": mode, "readable": mode != "0000", "exit": 1}
                        for mode in denied
                    ])
                    if phase == "first":
                        profile_digest = data["profile_sha256"]
                        self.assertRegex(profile_digest, r"^[a-f0-9]{64}$")
                        snapshot = data["snapshot"]
                        self.assertRegex(snapshot["revision"], r"^idx_[0-9a-f]{32}$")
                        self.assertRegex(snapshot["sha256"], r"^[a-f0-9]{64}$")
                    else:
                        self.assertEqual(data["profile_sha256"], profile_digest)
                        self.assertEqual(data["snapshot"], snapshot)
                    self.assertEqual(data["restored"], phase == "restored")
                    self.assertEqual(data["web_state"], ["absent" if phase == "restored" else "preserved"] * 3)
                    self.assertEqual(data["reindex"], phase == "first")
                    self.assertTrue(data["source_private"] and data["corpus_readonly"])
                    self.assertEqual(data["logs"]["events"], 4 * step)
                    self.assertTrue(data["logs"]["files"])
                    for metadata in data["logs"]["files"].values():
                        self.assertEqual(metadata, private_file)
                    self.assertEqual(data["mode"], mode)
                    self.assertTrue(data["job_lost_on_restart"])
                    self.assertTrue(data["readiness"] and data["restart"] and data["persistence"])
                    self.assertEqual(data["rotation"], phase == "recreated")
                    print("NONROOT_DELIVERY " + json.dumps(data), flush=True)
                # Only this disposable project's volume is altered. Neither a
                # non-listable directory nor a non-empty root volume may be repaired.
                volume = project + "_vectorstore"
                inspect = ["docker", "run", "--rm", "--pull", "never", "--network", "none", "--mount"]
                mount = f"type=volume,src={volume},dst=/legacy"
                python = ["--entrypoint", "python", image, "-c"]
                for uid, mode in ((10001, 0o300), (0, 0o700)):
                    prepare = subprocess.run(inspect + [mount] + python + [
                        "import os,sys; uid=int(sys.argv[1]); os.chown('/legacy',uid,uid); os.chmod('/legacy',int(sys.argv[2]))",
                        str(uid), str(mode)], capture_output=True, timeout=30)
                    self.assertEqual(prepare.returncode, 0)
                    # Check the original volume without changing the registered recovery cleanup.
                    ServerProbe(project, "compose-nonroot-probe.yml", env).run_phase("rejected")
                    check = subprocess.run(inspect + [mount + ",readonly"] + python + [
                        "import os,stat,sys; info=os.stat('/legacy'); assert info.st_uid==info.st_gid==int(sys.argv[1]); "
                        "assert stat.S_IMODE(info.st_mode)==int(sys.argv[2]); assert os.path.isfile('/legacy/index.faiss')",
                        str(uid), str(mode)], capture_output=True, timeout=30)
                    self.assertEqual(check.returncode, 0)


if __name__ == "__main__":
    unittest.main()
