"""Opt-in real Compose file-secret checks against read-only backend KeyStore.

Build Dockerfile --target server-bootstrap first, then set
LOCALRAG_SECRET_DELIVERY_TEST=1 and LOCALRAG_TEST_SERVER_SOURCE.
No ML dependencies or inference are started; no secret contents are printed.
"""
import hashlib
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
import uuid


ROOT = Path(__file__).resolve().parents[2]


@unittest.skipUnless(os.environ.get("LOCALRAG_SECRET_DELIVERY_TEST") == "1", "Opt-in real Compose delivery probe")
class SecretDeliveryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.secret = Path(self.tmp.name) / "server-secret.json"
        self.secret.write_text(json.dumps({"keys": [
            {"id": "fixture-query", "role": "query", "sha256": hashlib.sha256(b"query-fixture-token-0000000000000001").hexdigest()},
            {"id": "fixture-admin", "role": "admin", "sha256": hashlib.sha256(b"admin-fixture-token-0000000000000002").hexdigest()},
        ]}), encoding="utf-8")
        self.secret.chmod(0o600)
        corpus = Path(self.tmp.name) / "corpus"
        corpus.mkdir()
        self.env = os.environ.copy()
        self.env.update({"LOCALRAG_MODE": "server", "LOCALRAG_KEYS_PATH": str(self.secret),
                         "LOCALRAG_DOCUMENTS_PATH": str(corpus)})
        self.project = "localrag-secret-probe-" + uuid.uuid4().hex[:12]
        self.compose = ["docker", "compose", "-p", self.project, "--env-file", str(ROOT / ".env.server.example"),
                        "-f", str(ROOT / "docker-compose.server.yml"), "-f", str(ROOT / "tests/cli/compose-secret-probe.yml")]
        self.addCleanup(self.cleanup_project)

    def cleanup_project(self):
        # Only this unique probe project; no existing stack or volumes touched.
        subprocess.run(self.compose + ["down", "--volumes"], env=self.env, cwd=ROOT, capture_output=True, check=True)

    def run_probe(self, extra=None):
        result = subprocess.run(self.compose + ["run", "--rm", "--no-deps"] + (extra or []) + ["localrag"],
                                env=self.env, cwd=ROOT, capture_output=True, text=True)
        return result

    def test_actual_file_mount_and_private_staging(self):
        raw = self.run_probe(["--entrypoint", "python /probe/secret-probe.py raw"])
        self.assertEqual(raw.returncode, 0, "Raw permission probe failed.")
        raw_data = json.loads(raw.stdout)
        mode = int(raw_data["source_mode"], 8)
        self.assertEqual(raw_data["accepted"], not bool(mode & 0o027))
        staged = self.run_probe()
        self.assertEqual(staged.returncode, 0, "Private staging probe failed.")
        staged_data = json.loads(staged.stdout)
        self.assertEqual(staged_data["target_mode"], "0o600")
        self.assertEqual(staged_data["source_parent_mode"], "0o700")
        self.assertEqual(staged_data["target_parent_mode"], "0o700")
        self.assertTrue(staged_data["staged"])
        self.assertTrue(staged_data["authorized"])
        self.assertTrue(staged_data["query_admin_denied"])
        self.assertEqual(staged_data["rejected_modes"], ["0o444", "0o660"])
        self.assertTrue(staged_data["service_readable_0440_accepted"])
        self.assertTrue(staged_data["source_access_denied_to_other_uid"])

    def test_malformed_and_oversized_secret_fail_closed(self):
        duplicate = self.secret.read_text(encoding="utf-8").replace('"role": "query"', '"role": "query", "role": "admin"')
        for content in ["invalid-secret-sentinel", "x" * 65537, duplicate, "[" * 4096 + "]" * 4096]:
            self.secret.write_text(content, encoding="utf-8")
            result = self.run_probe()
            self.assertEqual(result.returncode, 78)
            self.assertEqual(result.stdout, "")
            self.assertIn("rejected an invalid or inaccessible server secret", result.stderr)
            self.assertNotIn("invalid-secret-sentinel", result.stderr)
            self.assertNotIn("Traceback", result.stderr)
            self.assertNotIn("fixture-query", result.stderr)

    def test_web_entrypoint_passes_through_without_server_auth(self):
        image = self.env.get("LOCALRAG_TEST_BOOTSTRAP_IMAGE", "localrag-server-bootstrap-check:20261014")
        result = subprocess.run(["docker", "run", "--rm", "--pull", "never", "--network", "none", image,
                                 "python", "-c", "print('web passthrough OK')"], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0)
        self.assertEqual(result.stdout.strip(), "web passthrough OK")


if __name__ == "__main__":
    unittest.main()
