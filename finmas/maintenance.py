"""Remove generated project documents, preserving executable assets and user runs."""
from collections import Counter
from datetime import datetime, timezone
import os
from pathlib import Path
import uuid
import zipfile


GENERATED_DIRS = {"reports", "presentation", "examples", "docs", "notes"}
PROTECTED_DIRS = {".git", ".venv", "venv", "node_modules", "agents", "report_templates",
                  "data", "private", "third_party", "runs", "corpora", "diagnostics"}
LEGAL_NAMES = {"license", "license.md", "license.txt", "notice", "notice.md", "notice.txt",
               "copying", "copying.md", "attribution.md", "agents.md"}
DOC_SUFFIXES = {".md", ".markdown", ".mdown", ".rst"}
PACKAGE_MANIFESTS = {"manifest.json", "recordings_manifest.json"}
OPERATIONAL_DOCS = {"readme.md", "submission.md", "checklist.md", "harness.md", "project_report.md", "mas_efficiency.md"}


def cleanup_plan(root, runs_root=None):
    """Return only regular files; never follow a directory or file symlink."""
    root = Path(root).resolve()
    protected = Path(runs_root).resolve() if runs_root is not None else root / "runs"
    paths = []
    for folder, directories, filenames in os.walk(root, followlinks=False):
        directory = Path(folder)
        if directory == protected or protected in directory.parents:
            directories[:] = []
            continue
        directories[:] = sorted(name for name in directories
                                if name not in PROTECTED_DIRS and not (directory / name).is_symlink())
        for name in sorted(filenames):
            path = directory / name
            if path.is_symlink() or not path.is_file():
                continue
            relative = path.relative_to(root)
            generated = relative.parts[0] in GENERATED_DIRS
            operational = len(relative.parts) == 1 and name.lower() in OPERATIONAL_DOCS
            document = path.suffix.lower() in DOC_SUFFIXES and name.lower() not in LEGAL_NAMES and not operational
            manifest = name.lower() in PACKAGE_MANIFESTS
            if generated or document or manifest:
                paths.append(path)
    return sorted(paths)


def clean_project(root, apply=False, runs_root=None):
    """Back up the exact deletion set beside the project before removing files."""
    root = Path(root).resolve()
    if not (root / "main.py").is_file() or not (root / "finmas").is_dir():
        raise ValueError("Expected a FinMAS project root containing main.py and finmas/")
    paths = cleanup_plan(root, runs_root)
    result = {"files": len(paths), "bytes": sum(p.stat().st_size for p in paths),
              "groups": dict(Counter(p.relative_to(root).parts[0] for p in paths)),
              "applied": False, "backup": None}
    if not apply or not paths:
        return result
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S")
    backup = root.parent / ("FinMAS_cleanup_backup_" + stamp + "_" + uuid.uuid4().hex[:8] + ".zip")
    # Capture first. A failed backup or a concurrently changed file must not be
    # followed by deletion. The backup is outside the runnable project tree.
    snapshots = []
    with zipfile.ZipFile(backup, "x", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as archive:
        for path in paths:
            if path.is_symlink() or not path.resolve().is_relative_to(root):
                raise ValueError("Cleanup path changed; nothing was removed")
            stat = path.stat()
            archive.write(path, path.relative_to(root).as_posix())
            snapshots.append((path, stat.st_size, stat.st_mtime_ns))
    with zipfile.ZipFile(backup) as archive:
        if archive.testzip() is not None:
            raise OSError("Backup verification failed; nothing was removed")
    for path, size, modified in snapshots:
        if path.is_symlink() or not path.resolve().is_relative_to(root):
            raise ValueError("Cleanup path changed; nothing was removed")
        stat = path.stat()
        if (stat.st_size, stat.st_mtime_ns) != (size, modified):
            raise ValueError("Cleanup file changed; nothing was removed")
    for path in paths:
        path.unlink()
    parents = {parent for path in paths for parent in path.parents if parent != root and root in parent.parents}
    for path in sorted(parents, key=lambda p: len(p.parts), reverse=True):
        try:
            path.rmdir()
        except OSError:
            pass  # keep nonempty directories
    result.update(applied=True, backup=str(backup))
    return result


def print_cleanup(result):
    print(("Удалено" if result["applied"] else "К удалению") + ": " + str(result["files"]) + " файлов, "
          + str(round(result["bytes"] / 1024 / 1024, 2)) + " МБ")
    for name, count in result["groups"].items():
        print("  " + name + (" — " + str(count) + " файлов" if count > 1 else ""))
    if result["backup"]:
        print("Резервная копия вне проекта: " + result["backup"])
    elif result["files"]:
        print("Предпросмотр. Применить: uv run python main.py clean --apply")
