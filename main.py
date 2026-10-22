#!/usr/bin/env python3
"""One entry point: local UI, research, frozen corpus and experiments."""
import argparse
import json
from pathlib import Path

from finmas_config import ConfigError, ROOT, load_settings
from finmas.experiments import evaluate_batch, prepare_corpus, run_benchmark
from finmas.pipeline import run_research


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
    ask.add_argument("--ablation", choices=["no-events", "no-messages"])
    for name, help_text in [("prepare", "Collect common evidence once; Search/Fetch may incur costs"),
                            ("bench", "Repeated comparison on the same tasks")]:
        command = commands.add_parser(name, help=help_text)
        command.add_argument("--dataset", choices=["rf12", "fsc12", "dev", "both", "challenge"], default="rf12")
        command.add_argument("--ids", nargs="+", help="Optional task IDs")
        if name == "prepare":
            command.add_argument("--out", type=Path, default=ROOT / "corpora/pilot.json")
        else:
            retrieval = command.add_mutually_exclusive_group(required=True)
            retrieval.add_argument("--corpus", type=Path, help="Frozen evidence from prepare")
            retrieval.add_argument("--live", action="store_true", help="Exploratory live comparison")
            command.add_argument("--modes", nargs="+", default=["workflow", "single", "coordinated"])
            command.add_argument("--repeats", type=int, default=2)
            command.add_argument("--seed", type=int, default=42)
            command.add_argument("--ablation", choices=["no-events", "no-messages"])
            command.add_argument("--evaluate", action="store_true", help="Run the separately billed blind judge after the benchmark")
    evaluate = commands.add_parser("eval", help="Blind quality judge, separately billed; keeps existing grades")
    evaluate.add_argument("batch", type=Path, help="Batch folder or batch.json")
    evaluate.add_argument("--force", action="store_true", help="Paid re-evaluation; preserves previous grades and their costs")
    args = parser.parse_args()
    try:
        if args.command == "clean":
            from finmas.maintenance import clean_project, print_cleanup
            print_cleanup(clean_project(ROOT, args.apply, args.runs))
            return
        settings = load_settings(args.config, args.env_file, args.model)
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
                                      args.corpus, args.seed, args.ablation)
            if args.evaluate:
                evaluate_batch(settings, directory, args.runs)
            print(directory)
        elif args.command == "eval":
            print(evaluate_batch(settings, args.batch, args.runs, force=args.force))
    except (ConfigError, ValueError, OSError) as error:
        parser.error(str(error))


if __name__ == "__main__":
    main()
