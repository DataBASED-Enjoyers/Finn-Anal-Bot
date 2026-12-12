#!/usr/bin/env python3
"""Evaluate saved C04 articles and preserve the original solver and judge records."""
import argparse
import json
from pathlib import Path
import shutil
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from finmas.experiments import evaluate_batch, write_json
from finmas_config import load_settings

REVISION = json.loads((ROOT / "private/c04_judge.json").read_bytes())["version"]


def prepare(runs, source):
    originals = [item for item in source["results"] if item["task_id"] == "C04"]
    batch_id = source["id"] + "-" + REVISION
    directory = runs / "batches" / batch_id
    manifest = directory / "batch.json"
    if manifest.is_file():
        return directory
    modes = list(dict.fromkeys(item["mode"] for item in originals))
    plan = [item for item in source["plan"] if item["task"]["id"] == "C04" and item["mode"] in modes]
    results = []
    for item in originals:
        incoming = runs / item["run_id"]
        run = json.loads((incoming / "run.json").read_bytes())
        if run.get("original_run_id"):
            raise ValueError(f"Expected an original solver run at {incoming}")
        identity = REVISION + "-" + item["run_id"]
        target = runs / identity
        target.mkdir(exist_ok=True)
        for name in ("draft.md", "first_candidate.md", "sources.json", "validation.json", "candidate_validation.json"):
            if (incoming / name).is_file():
                shutil.copyfile(incoming / name, target / name)
        run.update(run_id=identity, batch_id=batch_id, original_run_id=item["run_id"])
        write_json(target / "run.json", run)
        results.append({**item, "run_id": identity, "original_run_id": item["run_id"]})
    batch = {**source, "id": batch_id, "original_batch_id": source["id"], "evaluation_only": True,
             "solver_runs_created": 0, "modes": modes, "plan": plan, "results": results}
    write_json(manifest, batch)
    return directory


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runs", type=Path, default=ROOT / "runs")
    parser.add_argument("--config", type=Path, default=ROOT / "config.example.yaml")
    parser.add_argument("--env-file", type=Path, default=ROOT / ".env")
    parser.add_argument("--source-batch", action="append", help="Original batch ID. Default is all archived C04 batches.")
    parser.add_argument("--workers", type=int, default=8)
    args = parser.parse_args()
    settings = load_settings(args.config, args.env_file)
    sources = []
    for path in sorted((args.runs / "batches").glob("*/batch.json"), reverse=True):
        if args.source_batch and path.parent.name not in args.source_batch:
            continue
        source = json.loads(path.read_bytes())
        if (source["dataset"] == "challenge" and not source.get("evaluation_only")
                and any(item["task_id"] == "C04" for item in source["results"])):
            sources.append(source)
    missing = set(args.source_batch or ()) - {source["id"] for source in sources}
    if missing or not sources:
        parser.error(f"Missing original C04 batches: {', '.join(sorted(missing)) or 'none found'}")
    for source in sources:
        directory = prepare(args.runs, source)
        print(f"Regrade begin {directory.name}", flush=True)
        for candidate in (False, True):
            evaluate_batch(settings, directory, args.runs, candidate=candidate, retry_missing=True, workers=args.workers)
        print(f"Regrade complete {directory.name}", flush=True)


if __name__ == "__main__":
    main()
