#!/usr/bin/env python3
"""Create a version-named ZIP with files at its root and local settings excluded."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import zipfile

ROOT = Path(__file__).resolve().parents[1]
EXCLUDED_DIRS = {".venv", ".git", "__pycache__", ".pytest_cache", "runs", "output", "corpora"}


def release_files(root: Path):
    root = root.resolve()
    for folder, directories, filenames in os.walk(root, followlinks=False):
        directories[:] = sorted(
            name for name in directories
            if name not in EXCLUDED_DIRS and not (Path(folder) / name).is_symlink()
        )
        for name in sorted(filenames):
            path = Path(folder) / name
            relative = path.relative_to(root)
            if path.is_symlink() or name == "MANIFEST.json" or name.endswith((".pyc", ".zip")):
                continue
            if (name.startswith(".env") and relative.as_posix() != ".env.example") or name == "config.yaml":
                continue
            if relative.parts[0] == "diagnostics" and name != "connectivity_initial.json":
                continue
            yield path, relative.as_posix()


def build_archive(root: Path, target: Path):
    if target.suffix.lower() != ".zip":
        raise ValueError("Release filename must end in .zip")
    if target.exists():
        raise FileExistsError("Archive already exists; choose a new version filename")
    files = list(release_files(root))
    manifest = {
        name: {"bytes": path.stat().st_size, "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}
        for path, name in files
    }
    manifest_bytes = (json.dumps(manifest, ensure_ascii=False, indent=2) + "\n").encode()
    target.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(target, "x", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as archive:
        for path, name in files:
            archive.write(path, name)
        archive.writestr("MANIFEST.json", manifest_bytes)
    with zipfile.ZipFile(target) as archive:
        if archive.testzip() is not None:
            raise ValueError("ZIP verification failed")
    (root / "MANIFEST.json").write_bytes(manifest_bytes)
    return len(files) + 1


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path, help="A new version-named .zip path")
    args = parser.parse_args()
    try:
        count = build_archive(ROOT, args.output.resolve())
    except (ValueError, OSError) as error:
        parser.error(str(error))
    print(f"Created {args.output}: {count} files, no enclosing directory")


if __name__ == "__main__":
    main()
