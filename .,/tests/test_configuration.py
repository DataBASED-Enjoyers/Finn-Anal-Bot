import contextlib
import io
import json
import os
import socket
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import zipfile
import urllib.error

import yaml

from finmas_config import ConfigError, ROOT, init_local_files, load_settings
from scripts import doctor
from scripts.package_release import build_archive


class ConfigurationTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.environment = patch.dict(os.environ, {}, clear=True)
        self.environment.start()
        self.addCleanup(self.environment.stop)
        self.config = self.root / "config.yaml"
        self.document = {
            "default_model": "proxy",
            "models": {
                "proxy": {
                    "provider": "openai_compatible", "base_url": "http://proxy.test/v1",
                    "api_key": "${PROXY_API_KEY}", "model": "${PROXY_MODEL:-fixture-model}",
                    "timeout_seconds": 42,
                    "params": {"thinking": {"type": "disabled"}, "temperature": 0.17, "max_tokens": 256},
                },
                "unused": {"base_url": "${UNUSED_ENDPOINT}", "api_key": "${UNUSED_API_KEY}"},
            },
            "web": {"base_url": "http://search.test", "api_key": "${WEB_API_KEY}"},
        }
        self.config.write_text(yaml.safe_dump(self.document))
        (self.root / ".env").write_text("PROXY_API_KEY=fixture-model-secret\nWEB_API_KEY=fixture-web-secret\n")

    def test_dotenv_default_profile_and_lazy_unused_profile(self):
        settings = load_settings(self.config)
        self.assertEqual(settings.api_key, "fixture-model-secret")
        self.assertEqual(settings.api_model, "fixture-model")
        self.assertEqual(settings.timeout_seconds, 42)
        self.assertNotIn("PROXY_API_KEY", os.environ)

    def test_bench_and_corpus_preflight_fail_before_creating_runs_without_keys(self):
        from dataclasses import replace
        from finmas.experiments import run_benchmark, prepare_corpus
        settings = load_settings(self.config)
        runs = self.root / "runs"
        corpus = self.root / "corpus.json"
        with self.assertRaisesRegex(ValueError, "Model API key is missing"):
            run_benchmark(replace(settings, api_key=""), "rf12", ["RF02"], ["single"], 1, runs)
        with self.assertRaisesRegex(ValueError, "Search/Fetch API key is missing"):
            prepare_corpus(replace(settings, web_api_key=""), "dev", None, corpus, runs)
        self.assertFalse(runs.exists())
        self.assertFalse(corpus.exists())

    def test_bench_evaluate_flag_runs_judge_only_when_requested(self):
        import main
        settings = load_settings(self.config)
        runs = self.root / "runs"
        batch = runs / "batches/batch-fixture"
        for evaluate in [False, True]:
            with self.subTest(evaluate=evaluate), patch.object(main, "load_settings", return_value=settings), \
                    patch.object(main, "run_benchmark", return_value=batch) as run, \
                    patch.object(main, "evaluate_batch") as judge, \
                    patch("sys.argv", ["main.py", "--runs", str(runs), "bench", "--dataset", "rf12", "--corpus", "fixture.json"] + (["--evaluate"] if evaluate else [])), \
                    contextlib.redirect_stdout(io.StringIO()) as output:
                main.main()
                run.assert_called_once()
                if evaluate:
                    judge.assert_called_once_with(settings, batch, runs)
                else:
                    judge.assert_not_called()
                self.assertIn(str(batch), output.getvalue())

    def test_process_environment_precedence_and_typed_substitution(self):
        self.document["models"]["proxy"]["params"]["max_tokens"] = "${LIMIT:-128}"
        self.config.write_text(yaml.safe_dump(self.document))
        with patch.dict(os.environ, {"PROXY_API_KEY": "fixture-shell-secret", "LIMIT": "512"}):
            settings = load_settings(self.config)
        self.assertEqual(settings.api_key, "fixture-shell-secret")
        self.assertEqual(settings.params["max_tokens"], 512)

    def test_model_override_and_missing_required_endpoint(self):
        with self.assertRaisesRegex(ConfigError, "UNUSED_ENDPOINT"):
            load_settings(self.config, model_name="unused")
        with self.assertRaises(ConfigError):
            load_settings(self.config, model_name="absent")

    def test_missing_credentials_are_reported_without_fabricating_values(self):
        (self.root / ".env").write_text("")
        settings = load_settings(self.config)
        self.assertEqual(settings.api_key, "")
        self.assertEqual(settings.missing_key_env, ["PROXY_API_KEY", "WEB_API_KEY"])

    def test_credentials_must_be_environment_references(self):
        self.document["models"]["proxy"]["api_key"] = "fixture-plaintext-secret"
        self.config.write_text(yaml.safe_dump(self.document))
        with self.assertRaises(ConfigError) as caught:
            load_settings(self.config)
        self.assertNotIn("fixture-plaintext-secret", str(caught.exception))

    def test_recursive_redaction(self):
        settings = load_settings(self.config)
        result = settings.sanitize({"nested": ["error fixture-model-secret", "fixture-web-secret"]})
        self.assertNotIn("fixture-model-secret", json.dumps(result))
        self.assertNotIn("fixture-web-secret", json.dumps(result))

    def test_init_preserves_existing_settings(self):
        for name in [".env.example", "config.example.yaml"]:
            (self.root / name).write_bytes((ROOT / name).read_bytes())
        old_env = (self.root / ".env").read_bytes()
        old_config = self.config.read_bytes()
        self.assertEqual(init_local_files(self.root), {".env": "preserved", "config.yaml": "preserved"})
        self.assertEqual((self.root / ".env").read_bytes(), old_env)
        self.assertEqual(self.config.read_bytes(), old_config)
        fresh = self.root / "fresh"
        fresh.mkdir()
        for name in [".env.example", "config.example.yaml"]:
            (fresh / name).write_bytes((ROOT / name).read_bytes())
        self.assertEqual(init_local_files(fresh), {".env": "created", "config.yaml": "created"})
        self.assertEqual(load_settings(fresh / "config.yaml").model_name, "deepseek_flash")

    def test_packaging_root_layout_and_safe_repeated_extraction(self):
        for name in [".env.example", "config.example.yaml"]:
            (self.root / name).write_bytes((ROOT / name).read_bytes())
        (self.root / "README.md").write_text("fixture")
        target = self.root / "release_v0.2.zip"
        build_archive(self.root, target)
        destination = self.root / "extracted"
        destination.mkdir()
        (destination / ".env").write_text("KEEP_ENV=fixture-local-secret")
        (destination / "config.yaml").write_text("keep: local settings")
        with zipfile.ZipFile(target) as archive:
            self.assertIn("README.md", archive.namelist())
            self.assertNotIn("MANIFEST.json", archive.namelist())
            self.assertNotIn(".env", archive.namelist())
            self.assertNotIn("config.yaml", archive.namelist())
            self.assertFalse(any(name.startswith("FinMAS") for name in archive.namelist()))
            archive.extractall(destination)
            archive.extractall(destination)
        self.assertEqual((destination / ".env").read_text(), "KEEP_ENV=fixture-local-secret")
        self.assertEqual((destination / "config.yaml").read_text(), "keep: local settings")

    def test_doctor_uses_yaml_params_and_separate_model_web_keys(self):
        observed = []

        class Response:
            status = 200
            headers = {"x-request-id": "fixture"}

            def __init__(self, payload, xml=False):
                self.body = payload.encode() if xml else json.dumps(payload).encode()

            def read(self, *args):
                return self.body

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        def urlopen(request, **kwargs):
            body = json.loads(request.data) if request.data else {}
            observed.append((request.full_url, request.get_header("Authorization"), body, kwargs["timeout"]))
            if request.full_url.endswith("/models"):
                return Response({"data": [{"id": "fixture-model"}]})
            if request.full_url.endswith("/chat/completions"):
                if body.get("tools"):
                    message = {"role": "assistant", "content": None, "tool_calls": [{
                        "id": "fixture-tool-1", "type": "function",
                        "function": {"name": "add_test", "arguments": '{"a": 3, "b": 4}'},
                    }]}
                else:
                    message = {"role": "assistant", "content": "7" if any(m["role"] == "tool" for m in body["messages"]) else "OK"}
                return Response({
                    "model": "fixture-returned-model", "choices": [{"message": message, "finish_reason": "stop"}],
                    "usage": {"prompt_tokens": 100, "prompt_cache_hit_tokens": 80, "prompt_cache_miss_tokens": 20, "completion_tokens": 10},
                })
            if request.full_url.endswith("/v1/tools/search"):
                return Response({"results": [{"title": "fixture", "url": "https://example.org"}]})
            if request.full_url.endswith("/v1/tools/fetch"):
                return Response({"content": "fixture content"})
            if "iss.moex.com" in request.full_url:
                return Response({"history": {"columns": ["CLOSE"], "data": [[10]]}})
            if "XML_daily" in request.full_url:
                return Response('<ValCurs Date="20.10.2026"><Valute /></ValCurs>', xml=True)
            return Response("<html><body>" + "fixture " * 60 + "</body></html>", xml=True)

        output = self.root / "report.json"
        stdout = io.StringIO()
        with patch.object(doctor.urllib.request, "urlopen", side_effect=urlopen), patch.object(
            doctor.sys, "argv", ["doctor.py", "--config", str(self.config), "--paid", "--out", str(output)]
        ), contextlib.redirect_stdout(stdout):
            doctor.main()
        model_calls = [x for x in observed if x[0].endswith("/chat/completions")]
        web_calls = [x for x in observed if x[0].startswith("http://search.test")]
        self.assertEqual(len(model_calls), 3)
        self.assertEqual(len(web_calls), 2)
        for _, key, body, timeout in model_calls:
            self.assertEqual(key, "Bearer fixture-model-secret")
            self.assertEqual(body["model"], "fixture-model")
            self.assertEqual(body["temperature"], 0.17)
            self.assertEqual(timeout, 42)
        for _, key, _, _ in web_calls:
            self.assertEqual(key, "Bearer fixture-web-secret")
        self.assertTrue(all(key is None for url, key, _, _ in observed if url.startswith("https://")))
        combined = output.read_text() + stdout.getvalue()
        self.assertNotIn("fixture-model-secret", combined)
        self.assertNotIn("fixture-web-secret", combined)
        report = json.loads(output.read_text())
        self.assertEqual(report["configuration"]["selected_model"], "proxy")
        self.assertTrue(all(x["state"] == "ok" for x in report["probes"]))

    def test_doctor_only_public_probes_do_not_trigger_paid_api_calls(self):
        output = self.root / "vpn.json"
        with patch.object(doctor, "open_url", side_effect=urllib.error.URLError(socket.gaierror(-2, "fixture DNS error"))) as opened, patch.object(
            doctor.sys, "argv", ["doctor.py", "--config", str(self.config), "--paid", "--only", "sber_ir", "gazprom_news", "--no-proxy", "--public-timeout", "3", "--out", str(output)]
        ), contextlib.redirect_stdout(io.StringIO()):
            doctor.main()
        self.assertEqual(opened.call_count, 2)
        self.assertTrue(all(call.kwargs["no_proxy"] for call in opened.call_args_list))
        self.assertTrue(all(call.kwargs["timeout"] == 3 for call in opened.call_args_list))
        report = json.loads(output.read_text())
        self.assertEqual({row["name"] for row in report["probes"]}, {"sber_ir", "gazprom_news"})
        self.assertTrue(all(row["state"] == "dns_error" for row in report["probes"]))


if __name__ == "__main__":
    unittest.main()
