import contextlib
import io
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import zipfile

from finmas.maintenance import clean_project, cleanup_plan
from scripts.package_release import build_archive


class CleanupTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.parent = Path(self.temporary.name)
        self.root = self.parent / "project"
        self.root.mkdir()
        self.keep = ["main.py", "finmas/core.py", "agents/common.md", "report_templates/research.md",
                     ".env", "config.yaml", "config.example.yaml", "pyproject.toml", "uv.lock",
                     "runs/paid/article.md", "runs/paid/agent_manifest.json", "diagnostics/doctor.json",
                     "data/finsearchcomp_manifest.json", "data/questions.jsonl", "private/gold.jsonl",
                     "third_party/dataset/ATTRIBUTION.md", "third_party/dataset/LICENSE", "README.md", "CHECKLIST.md",
                     "SUBMISSION.md", "logs/bench.log"]
        self.remove = ["DESIGN.md", "MANIFEST.json", "notes/thoughts.markdown", "docs/README.md",
                       "presentation/slides.pptx", "reports/audit.json", "examples/pilot_runs/old/run.json"]
        for name in self.keep + self.remove:
            path = self.root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("fixture: " + name)

    def test_preview_then_apply_preserves_runtime_inputs_and_backs_up_exact_removals(self):
        before = {name: (self.root / name).read_bytes() for name in self.keep + self.remove}
        preview = clean_project(self.root)
        self.assertFalse(preview["applied"])
        self.assertEqual(preview["files"], len(self.remove))
        self.assertTrue(all((self.root / name).exists() for name in self.remove))
        result = clean_project(self.root, apply=True)
        self.assertTrue(result["applied"])
        self.assertEqual(Path(result["backup"]).parent, self.parent)
        with zipfile.ZipFile(result["backup"]) as archive:
            self.assertEqual(set(archive.namelist()), set(self.remove))
            for name in self.remove:
                self.assertEqual(archive.read(name), before[name])
        for name in self.keep:
            self.assertEqual((self.root / name).read_bytes(), before[name])
        self.assertTrue(all(not (self.root / name).exists() for name in self.remove))
        self.assertEqual(clean_project(self.root, apply=True)["files"], 0)

    def test_custom_runs_directory_and_symlink_targets_are_not_deleted(self):
        outside = self.parent / "outside"
        outside.mkdir()
        (outside / "secret.md").write_text("outside")
        (self.root / "external").symlink_to(outside, target_is_directory=True)
        (self.root / "link.md").symlink_to(outside / "secret.md")
        plan = cleanup_plan(self.root, runs_root=self.root / "reports")
        self.assertNotIn(self.root / "reports/audit.json", plan)
        self.assertNotIn(self.root / "link.md", plan)
        clean_project(self.root, apply=True, runs_root=self.root / "reports")
        self.assertTrue((self.root / "reports/audit.json").exists())
        self.assertEqual((outside / "secret.md").read_text(), "outside")

    def test_backup_failure_removes_nothing(self):
        with patch.object(zipfile.ZipFile, "write", side_effect=OSError("backup unavailable")):
            with self.assertRaises(OSError):
                clean_project(self.root, apply=True)
        self.assertTrue(all((self.root / name).exists() for name in self.remove + self.keep))

    def test_clean_cli_does_not_load_configuration_or_call_model(self):
        import main
        with patch.object(main, "ROOT", self.root), patch.object(main, "load_settings", side_effect=AssertionError("must not load")), \
                patch("sys.argv", ["main.py", "--config", "/missing/config.yaml", "clean"]), \
                contextlib.redirect_stdout(io.StringIO()) as stream:
            main.main()
        self.assertIn("Предпросмотр", stream.getvalue())
        self.assertTrue((self.root / "README.md").exists())

    def test_release_excludes_artifacts_without_creating_package_manifest(self):
        target = self.parent / "clean.zip"
        build_archive(self.root, target)
        with zipfile.ZipFile(target) as archive:
            names = set(archive.namelist())
        self.assertIn("main.py", names)
        self.assertIn("agents/common.md", names)
        self.assertIn("data/finsearchcomp_manifest.json", names)
        self.assertIn("README.md", names)
        self.assertIn("CHECKLIST.md", names)
        self.assertIn("SUBMISSION.md", names)
        self.assertNotIn("logs/bench.log", names)
        self.assertFalse(set(self.remove) & names)
        self.assertNotIn(".env", names)
        self.assertNotIn("config.yaml", names)
        self.assertNotIn("MANIFEST.json", names)
