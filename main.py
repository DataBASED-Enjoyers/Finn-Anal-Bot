#!/usr/bin/env python3
"""One entry point: local UI, research, frozen corpus and experiments."""
import argparse
import json
from pathlib import Path

from finmas_config import ConfigError, ROOT, load_settings
from finmas.experiments import evaluate_batch, prepare_corpus, run_benchmark
from finmas.pipeline import MAS_ABLATIONS, run_research


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path)
    parser.add_argument("--env-file", type=Path)
    parser.add_argument("--model", help="Profile from models in YAML")
    parser.add_argument("--runs", type=Path, default=ROOT / "runs")
    commands = parser.add_subparsers(dest="command")
    clean = commands.add_parser("clean", help="Remove generated docs/examples; preserve prompts, data, keys and runs")
    clean.add_argument("--apply", action="store_true", help="Back up outside the project, then remove; default: preview only")
    ui = commands.add_parser("ui", help="Local interface; also the default command")
    ui.add_argument("--port", type=int, default=8000)
    ask = commands.add_parser("ask", help="Answer one financial question")
    ask.add_argument("question")
    ask.add_argument("--mode", choices=["workflow", "single", "mas", "coordinated"], default="coordinated")
    ask.add_argument("--as-of", help="ISO datetime with timezone; default now")
    ask.add_argument("--language", choices=["ru", "en"], default="ru")
    ask.add_argument("--corpus", type=Path)
    ask.add_argument("--extended-budget", action="store_true", help="18 model calls, 32 tools, 24000 output tokens, 420 s")
    ask.add_argument("--ablation", choices=sorted(set().union(*MAS_ABLATIONS.values())))
    for name, help_text in [("prepare", "Collect common evidence once; Search/Fetch may incur costs"),
                            ("bench", "Repeated comparison on the same tasks")]:
        command = commands.add_parser(name, help=help_text)
        datasets = ["rf12", "fsc12", "dev", "both", "challenge", "global50", "research"]
        if name == "bench":
            datasets.extend(("holdout", "review", "dependency"))
        command.add_argument("--dataset", choices=datasets, default="rf12")
        command.add_argument("--ids", nargs="+", help="Optional task IDs")
        if name == "prepare":
            command.add_argument("--out", type=Path, default=ROOT / "corpora/pilot.json")
        else:
            retrieval = command.add_mutually_exclusive_group(required=True)
            retrieval.add_argument("--corpus", type=Path, help="Frozen evidence from prepare")
            retrieval.add_argument("--live", action="store_true", help="Exploratory live comparison")
            command.add_argument("--modes", nargs="+", default=["workflow", "single", "mas", "coordinated"])
            command.add_argument("--repeats", type=int, default=3)
            command.add_argument("--seed", type=int, default=42)
            command.add_argument("--ablation", choices=sorted(set().union(*MAS_ABLATIONS.values())))
            command.add_argument("--extended-budget", action="store_true", help="Use the same extended budget for all solver modes")
            command.add_argument("--workers", type=int, default=1, help="Concurrent solver episodes, 1..12")
            command.add_argument("--resume", type=Path, help="Continue an interrupted batch with the identical plan")
            command.add_argument("--evaluate", action="store_true", help="Run the separately billed blind judge after the benchmark")
    forecast = commands.add_parser("forecast", help="Forecast retail growth with two separately released evidence packets")
    forecast.add_argument("--mode", choices=["workflow", "single", "mas", "coordinated"], default="single")
    evaluate = commands.add_parser("eval", help="Blind quality judge, separately billed; keeps existing grades")
    evaluate.add_argument("batch", type=Path, help="Batch folder or batch.json")
    evaluate.add_argument("--force", action="store_true", help="Evaluate with the current rubric and preserve prior grades; C04 reuses identical decisions")
    evaluate.add_argument("--workers", type=int, default=1, help="Concurrent judge calls, 1..12")
    evaluate.add_argument("--first-candidate", action="store_true", help="Grade the saved first article with the same blinded rubric")
    evaluate.add_argument("--verified-only", action="store_true", help="Only grade independently audited references")
    evaluate.add_argument("--retry-missing", action="store_true", help="Retry only failed judge calls and archive their previous costs")
    args = parser.parse_args()
    try:
        if args.command == "clean":
            from finmas.maintenance import clean_project, print_cleanup
            print_cleanup(clean_project(ROOT, args.apply, args.runs))
            return
        settings = load_settings(args.config, args.env_file, args.model)
        if getattr(args, "extended_budget", False):
            from finmas.planner import extended_settings
            settings = extended_settings(settings)
        if args.command in {None, "ui"}:
            from finmas.server import serve
            serve(settings, args.runs, getattr(args, "port", 8000))
        elif args.command == "ask":
            result = run_research(settings, args.question, args.mode, args.as_of, args.language,
                                  args.runs, corpus=args.corpus, ablation=args.ablation)
            print(json.dumps({k: result[k] for k in ["run_id", "state", "error", "path", "metrics"]}, ensure_ascii=False, indent=2))
            if result["state"] not in {"completed"}:
                raise SystemExit(1)
        elif args.command == "prepare":
            print(json.dumps(prepare_corpus(settings, args.dataset, args.ids, args.out, args.runs), ensure_ascii=False, indent=2))
        elif args.command == "bench":
            directory = run_benchmark(settings, args.dataset, args.ids, args.modes, args.repeats, args.runs,
                                      args.corpus, args.seed, args.ablation, workers=args.workers, resume=args.resume)
            if args.evaluate:
                if args.workers == 1:
                    evaluate_batch(settings, directory, args.runs)
                else:
                    evaluate_batch(settings, directory, args.runs, workers=args.workers)
            print(directory)
        elif args.command == "forecast":
            from finmas.forecast import run_forecast
            print(run_forecast(settings, args.mode, args.runs))
        elif args.command == "eval":
            print(evaluate_batch(settings, args.batch, args.runs, force=args.force, candidate=args.first_candidate, retry_missing=args.retry_missing,
                                 workers=args.workers, verified_only=args.verified_only))
    except (ConfigError, ValueError, OSError) as error:
        parser.error(str(error))


if __name__ == "__main__":
    main()
