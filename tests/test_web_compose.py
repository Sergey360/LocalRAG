"""The local Web distribution must be usable without an NVIDIA runtime."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import unittest


ROOT = Path(__file__).resolve().parents[1]
BASE = "docker-compose.yml"
GPU = "docker-compose.web.gpu.yml"
DEV = "docker-compose.dev.yml"


class WebDistributionTests(unittest.TestCase):
    def test_base_uses_the_images_portable_health_check(self):
        base = (ROOT / BASE).read_text(encoding="utf-8").lower()
        for setting in ("nvidia", "gpus:", "capabilities: [gpu]", "healthcheck:"):
            self.assertNotIn(setting, base)
        self.assertIn("localrag_torch: cpu", base)
        dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")
        check = dockerfile.split("HEALTHCHECK ", 1)[1].split("\n\n", 1)[0]
        self.assertIn("python", check)
        self.assertIn("/api/health", check)

    def test_quick_starts_offer_both_modes(self):
        self.assertTrue((ROOT / GPU).is_file())
        for doc in ("Readme.md", "Readme.ru.md", "Readme.nl.md", "Readme.he.md", "Readme.zh.md", "RELEASE.md"):
            with self.subTest(doc=doc):
                text = (ROOT / doc).read_text(encoding="utf-8")
                self.assertIn("docker compose up -d --build", text)
                self.assertIn(f"docker compose -f {BASE} -f {GPU} up -d --build", text)


@unittest.skipUnless(shutil.which("docker"), "Docker Compose CLI is unavailable")
class WebComposeTests(unittest.TestCase):
    def config(self, gpu=False, dev=False, **variables):
        cmd = ["docker", "compose", "--env-file", ".env.example", "-p", "web-test", "-f", BASE]
        if gpu:
            cmd += ["-f", GPU]
        if dev:
            cmd += ["-f", DEV]
        env = {k: v for k, v in os.environ.items() if not k.startswith(("COMPOSE_", "OLLAMA_", "LOCALRAG_"))}
        env.update(HOST_FS_ROOT=ROOT.as_posix(), HOST_DOCS_PATH="/hostfs/c/docs", DOCS_PATH="/hostfs/c/docs",
                   LLM_MODEL="fixture:small", EMBED_MODEL="fixture/embedding")
        env.update(variables)
        result = subprocess.run(cmd + ["config", "--format", "json"], cwd=ROOT, env=env,
                                capture_output=True, encoding="utf-8", timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def test_ollama_and_web_use_the_same_answer_model(self):
        for selected in ("", "gemma4:e4b-it-qat", "qwen4:35b-a3b", "qwen3.5:9b"):
            with self.subTest(selected=selected):
                services = self.config(LLM_MODEL=selected)["services"]
                expected = selected or "gemma4:12b-it-qat"
                for service, keys in (("ollama", ("LLM_MODEL", "OLLAMA_MODEL")),
                                      ("localrag-app", ("LLM_MODEL", "MODEL_NAME", "LOCALRAG_ALLOWED_MODELS"))):
                    for key in keys:
                        self.assertEqual(services[service]["environment"][key], expected)

    def test_scanned_pdf_option_matches_image_build_and_indexing(self):
        for options, value in (({}, "0"), ({"LOCALRAG_PDF_OCR": "1"}, "1")):
            service = self.config(**options)["services"]["localrag-app"]
            self.assertEqual(service["build"]["args"]["LOCALRAG_PDF_OCR"], value)
            self.assertEqual(service["environment"]["LOCALRAG_PDF_OCR"], value)

    def test_only_web_receives_model_api_credentials_and_ollama_skips_pull(self):
        settings = {
            "LOCALRAG_ANSWER_API_BASE_URL": "https://answers.test/v1",
            "LOCALRAG_ANSWER_API_KEY": "test-chat-key",
            "LOCALRAG_EMBEDDING_API_BASE_URL": "https://search.test/v1",
            "LOCALRAG_EMBEDDING_API_KEY": "test-search-key",
        }
        services = self.config(**settings)["services"]
        app = services["localrag-app"]["environment"]
        self.assertEqual({name: app.get(name) for name in settings}, settings)
        for value in settings.values():
            self.assertNotIn(value, json.dumps(services["ollama"]))
        self.assertEqual(app["LOCALRAG_ALLOWED_MODELS"], app["LLM_MODEL"])
        self.assertEqual(services["ollama"]["environment"]["LOCALRAG_ANSWER_API_CONFIGURED"], "1")
        local = self.config()["services"]["ollama"]
        self.assertFalse(local["environment"]["LOCALRAG_ANSWER_API_CONFIGURED"])
        self.assertIn('if [ -z "$$LOCALRAG_ANSWER_API_CONFIGURED" ]', local["command"][0])

    def test_acceleration_preserves_models_data_ports_and_dev_mounts(self):
        for dev in (False, True):
            with self.subTest(dev=dev):
                cpu = self.config(gpu=False, dev=dev)
                gpu = self.config(gpu=True, dev=dev)
                web = cpu["services"]["localrag-app"]
                self.assertEqual(web["build"]["args"]["LOCALRAG_TORCH"], "cpu")
                self.assertNotIn("healthcheck", web)
                self.assertEqual(web["environment"]["EMBED_MODEL"], "fixture/embedding")
                self.assertEqual(web["environment"]["DOCS_PATH"], "/hostfs/c/docs")
                self.assertEqual(web["environment"]["OLLAMA_BASE_URL"], "http://ollama:11434")
                for service, port in (("localrag-app", 7860), ("ollama", 11434)):
                    bindings = cpu["services"][service]["ports"]
                    self.assertEqual(
                        [(p.get("host_ip"), int(p["published"]), p["target"]) for p in bindings],
                        [("127.0.0.1", port, port)],
                    )
                self.assertEqual("--reload" in (web.get("command") or []), dev)
                mounts = {v["target"] for v in web["volumes"]}
                self.assertTrue({"/app/vectorstore", "/app/hf_cache", "/hostfs/c"} <= mounts)
                for target in ("/app/main.py", "/app/app", "/app/web"):
                    self.assertEqual(target in mounts, dev)

                for name, count in (("ollama", -1), ("localrag-app", 1)):
                    plain, accelerated = cpu["services"][name], gpu["services"][name]
                    self.assertEqual(plain["environment"]["LLM_MODEL"], "fixture:small")
                    for key in ("deploy", "gpus", "devices", "runtime"):
                        self.assertNotIn(key, plain)
                    self.assertFalse(any(k.startswith("NVIDIA_") for k in plain["environment"]))
                    devices = accelerated.pop("deploy")["resources"]["reservations"]["devices"]
                    self.assertEqual(devices, [{"driver": "nvidia", "count": count, "capabilities": ["gpu"]}])
                    env = accelerated["environment"]
                    self.assertEqual(env.pop("NVIDIA_VISIBLE_DEVICES"), "all")
                    self.assertEqual(env.pop("NVIDIA_DRIVER_CAPABILITIES"), "compute,utility")

                # After removing the explicit GPU settings the two projects must match.
                accelerated = gpu["services"]["localrag-app"]
                self.assertNotEqual(accelerated["image"], web["image"])
                self.assertEqual(accelerated["build"]["args"]["LOCALRAG_TORCH"], "default")
                accelerated["image"] = web["image"]
                accelerated["build"]["args"]["LOCALRAG_TORCH"] = "cpu"
                self.assertEqual(gpu, cpu)
