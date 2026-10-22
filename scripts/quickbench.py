#!/usr/bin/env python3
"""Run a nine-episode diagnostic pilot; real model/search/judge calls are billed."""
import argparse
from collections import Counter
from datetime import datetime, timezone
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from finmas import __version__
from finmas_config import ConfigError, init_local_files, load_settings
from finmas.experiments import evaluate_batch, prepare_corpus, run_benchmark, write_json


GROUPS = [("dev", ["fsc_t2_simple_historical_lookup_565",
                    "fsc_t3_complex_historical_investigation_b017"]),
          ("challenge", ["C01"])]


def diagnostics(batch_dir, runs_root):
    batch = json.loads((batch_dir / "batch.json").read_text())
    counts = Counter()
    for item in batch["results"]:
        run_dir = runs_root / item["run_id"]
        run = json.loads((run_dir / "run.json").read_text())
        counts["episodes"] += 1
        counts["execution_completed"] += run["state"] == "completed"
        board_path = run_dir / "coordination.json"
        if board_path.exists():
            board = json.loads(board_path.read_text())
            counts["assignment_rejections"] += len(board.get("rejections", []))
            counts["workers"] += len(board.get("tasks", []))
        for line in (run_dir / "events.jsonl").read_text().splitlines():
            event = json.loads(line)
            if event["kind"] == "model_message" and event.get("finish_reason") == "length":
                counts["truncated_model_responses"] += 1
            if event["kind"] == "assignment_quota_adjusted":
                counts["quota_adjustments"] += 1
            if event["kind"] == "tool_finished" and event.get("result", {}).get("error"):
                counts["tool_errors"] += 1
    return dict(counts)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path)
    parser.add_argument("--env-file", type=Path)
    parser.add_argument("--model")
    parser.add_argument("--runs", type=Path, default=ROOT / "runs")
    parser.add_argument("--fsc-corpus", type=Path, help="Reuse the exact old corpus for both selected FSC dev tasks")
    parser.add_argument("--challenge-corpus", type=Path, help="Reuse the exact old corpus containing C01")
    parser.add_argument("--repeats", type=int, default=1)
    parser.add_argument("--no-evaluate", action="store_true", help="Skip the paid judge; quality stays unknown")
    parser.add_argument("--dry-run", action="store_true", help="Print the plan without credentials, API calls or file writes")
    args = parser.parse_args()
    if args.repeats < 1:
        parser.error("--repeats must be positive")
    print(f"FinMAS {__version__}: {9 * args.repeats} episodes; 3 tasks × 3 modes × {args.repeats} repeat(s).", flush=True)
    print("FSC: GameStop 2016 facilities; Tesla/Amazon May 2025. Challenge: C01 revenue growth.", flush=True)
    print("Common frozen corpus per dataset; original pass criteria; judge and collection costs reported separately.", flush=True)
    print("Provided corpora are reused unchanged; missing corpora are collected afresh, with unverified answer coverage.", flush=True)
    if args.dry_run:
        return
    try:
        if args.config is None and not (ROOT / "config.yaml").exists():
            init_local_files()
        settings = load_settings(args.config, args.env_file, args.model)
        print("Model: " + settings.api_model + "; limits: " + json.dumps(settings.runtime.get("limits", {})), flush=True)
        if not settings.api_key:
            raise ConfigError("Model API key missing; fill your local .env. No requests were made.")
        provided = {"dev": args.fsc_corpus, "challenge": args.challenge_corpus}
        if not all(provided.values()) and not settings.web_api_key:
            raise ConfigError("Collecting missing corpora needs the web API key from .env.")
        for dataset, ids in GROUPS:
            corpus = provided[dataset]
            if corpus:
                snapshot = json.loads(corpus.read_text(encoding="utf-8"))
                if set(ids) - set(snapshot.get("task_ids", [])):
                    raise ValueError(f"{corpus}: missing task IDs for {dataset}; no pilot was started")
        runs_root = args.runs.resolve()
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S-%f")
        output = runs_root / "pilots" / ("v" + __version__ + "-" + stamp)
        output.mkdir(parents=True, exist_ok=False)
        record = {"version": __version__, "state": "running", "repeats": args.repeats,
                  "model": settings.api_model, "profile": settings.model_name,
                  "limits": settings.runtime.get("limits", {}), "groups": [],
                  "scope": "Diagnostic pilot; not a full FinSearchComp result or evidence of statistical superiority."}
        write_json(output / "pilot.json", record)
        print(f"Pilot: {output}", flush=True)
        try:
            for dataset, ids in GROUPS:
                corpus = provided[dataset]
                if corpus is None:
                    corpus = output / (dataset + ".corpus.json")
                    print(f"Collecting {dataset}: {len(ids)} tasks", flush=True)
                    prepare_corpus(settings, dataset, ids, corpus, runs_root)
                batch_dir = run_benchmark(settings, dataset, ids,
                    ["workflow", "single", "coordinated"], args.repeats, runs_root, corpus)
                group = {"dataset": dataset, "task_ids": ids, "corpus": str(corpus.resolve()),
                         "batch": str(batch_dir), "evaluated": False}
                record["groups"].append(group)
                write_json(output / "pilot.json", record)
                if not args.no_evaluate:
                    evaluate_batch(settings, batch_dir, runs_root)
                    group["evaluated"] = True
                group["summary"] = json.loads((batch_dir / "summary.json").read_text())
                group["diagnostics"] = diagnostics(batch_dir, runs_root)
                write_json(output / "pilot.json", record)
                print(f"\n{dataset}: {batch_dir / 'report.html'}", flush=True)
                for row in group["summary"]["rows"]:
                    print(f"  {row['mode']}: pass={row['quality_pass_rate']}; score={row.get('mean_score_100')}; "
                          f"seconds={row['mean_seconds']:.1f}; USD={row['mean_cost_usd']}; "
                          f"cache_hit={row['known_weighted_cache_hit_fraction']}", flush=True)
                print("  Diagnostics: " + json.dumps(group["diagnostics"]), flush=True)
            record["state"] = "completed"
        except (Exception, KeyboardInterrupt) as error:
            record.update(state="interrupted" if isinstance(error, KeyboardInterrupt) else "failed",
                          error=settings.redact(error))
            raise
        finally:
            write_json(output / "pilot.json", record)
        print(f"\nSaved {output / 'pilot.json'}", flush=True)
    except (ConfigError, ValueError, OSError) as error:
        parser.error(str(error))


if __name__ == "__main__":
    main()
