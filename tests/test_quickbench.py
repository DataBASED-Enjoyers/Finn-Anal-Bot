import contextlib
import importlib.util
import io
import json
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import patch

import test_runtime as fixtures
from finmas_config import ROOT


class QuickbenchTests(unittest.TestCase):
    def test_dry_run_requires_no_keys_and_makes_no_output_directory(self):
        with fixtures.tempfile.TemporaryDirectory() as directory:
            runs = Path(directory) / "not-created"
            result = subprocess.run([sys.executable, str(ROOT / "scripts/quickbench.py"),
                "--dry-run", "--runs", str(runs)], capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("9 episodes", result.stdout)
            self.assertFalse(runs.exists())

    def test_complete_nine_episode_command_uses_local_provider_and_keeps_quality_unknown(self):
        fx = fixtures.RuntimeTests()
        fx.setUp()
        self.addCleanup(fx.doCleanups)
        spec = importlib.util.spec_from_file_location("finmas_quickbench", ROOT / "scripts/quickbench.py")
        command = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(command)
        corpus = fx.root / "common.json"
        corpus.write_text(json.dumps({"schema": 1, "documents": [{"url": "https://example.org/x5",
            "title": "X5 GameStop Tesla Amazon teaching fixture", "text": "X5 revenue 4642.034 billion RUB. Teaching fixture only.",
            "retrieval_level": "full_page"}], "structured_records": [],
            "task_ids": [task for _, ids in command.GROUPS for task in ids]}))
        argv = ["quickbench", "--config", str(fx.settings.config_path), "--runs", str(fx.runs),
                "--fsc-corpus", str(corpus), "--challenge-corpus", str(corpus), "--no-evaluate"]
        with patch.object(sys, "argv", argv), patch.object(command, "load_settings", return_value=fx.settings), contextlib.redirect_stdout(io.StringIO()):
            command.main()
        records = list((fx.runs / "pilots").glob("*/pilot.json"))
        self.assertEqual(len(records), 1)
        record = json.loads(records[0].read_text())
        self.assertEqual(record["state"], "completed")
        self.assertEqual(sum(g["diagnostics"]["episodes"] for g in record["groups"]), 9)
        self.assertTrue(all(not g["evaluated"] for g in record["groups"]))
        self.assertTrue(all(row["quality_pass_rate"] is None for g in record["groups"] for row in g["summary"]["rows"]))
