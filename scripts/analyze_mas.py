#!/usr/bin/env python3
"""Summarize matched runs and read operational events without emitting prompts or reasoning."""
import argparse
from collections import Counter, defaultdict
import json
from pathlib import Path
from statistics import mean


def read(path, default=None):
    return json.loads(path.read_bytes()) if path.is_file() else default


def episode(runs, cell):
    path = runs / cell["run_id"]
    run = read(path / "run.json")
    metrics = run["metrics"]
    grade = read(path / "grade.json", {})
    draft_grade = read(path / "first_candidate.grade.json", {})
    board = read(path / "coordination.json", {})
    jobs = board.get("tasks", [])
    stages, finishes, transport, retrieval = defaultdict(Counter), Counter(), Counter(), Counter()
    writing, revision = set(), set()
    exact_calls = set()
    usage_missing = 0
    prices = metrics.get("pricing", {})
    events = path / "events.jsonl"
    if events.is_file():
        with events.open(encoding="utf-8") as stream:
            for line in stream:
                event = json.loads(line)
                kind = event["kind"]
                actor = event.get("actor", "")
                if kind == "phase" and event.get("phase") == "writing":
                    writing.add(actor)
                if kind == "candidate_revision_started":
                    revision.add(actor)
                if kind == "model_message":
                    finishes[event.get("finish_reason") or "unknown"] += 1
                if kind == "tool_started":
                    tool = event["tool"]
                    if tool in {"search", "read", "market_data", "cbr_data"}:
                        query = json.dumps([tool,event.get("arguments")], sort_keys=True)
                        retrieval["calls"] += 1
                        retrieval["repeat_exact"] += query in exact_calls
                        exact_calls.add(query)
                if kind == "tool_finished" and event.get("result",{}).get("error"):
                    retrieval["failed"] += 1
                if kind != "http_finished" or event.get("api_kind") != "model":
                    continue
                if actor == "candidate_reviewer":
                    stage = "independent_review"
                elif actor in revision:
                    stage = "revision"
                elif actor in writing:
                    stage = "first_draft"
                elif actor == "coordinator":
                    stage = "coordination"
                elif ":" in actor or actor in {"numbers", "events"}:
                    stage = "specialist"
                else:
                    stage = "research"
                stats = stages[stage]
                stats["calls"] += 1
                stats["semaphore_wait_seconds"] += event.get("semaphore_wait_seconds", 0)
                stats["http_seconds"] += event.get("total_seconds", 0)
                if event.get("state") != "ok":
                    transport[event.get("state","unknown")] += 1
                use = event.get("accounting") or {}
                for key in ("prompt_tokens", "completion_tokens"):
                    stats[key] += use.get(key) or 0
                if use.get("status") == "complete" and prices:
                    stats["cost_usd"] += sum(use[k]*prices[rate] for k,rate in (
                         ("prompt_cache_hit_tokens","input_cache_hit_per_million_usd"),
                         ("prompt_cache_miss_tokens","input_cache_miss_per_million_usd"),
                         ("completion_tokens","output_per_million_usd"))) / 1e6
                else:
                    usage_missing += 1
    return {"task": cell["task_id"], "repeat": cell["repeat"], "mode": cell["mode"],
            "run_id": cell["run_id"], "state": run["state"], "passed": grade.get("passed"),
            "first_passed": draft_grade.get("passed"), "cost": metrics.get("cost_usd"),
            "cost_floor": metrics.get("known_cost_usd", 0), "seconds": metrics["budget"]["elapsed_seconds"],
            "output_tokens": metrics["known_token_totals"].get("completion_tokens", 0),
            "input_tokens": metrics["known_token_totals"].get("prompt_tokens", 0),
            "budget": metrics["budget"], "route":board.get("route"),
            "job_count":len(jobs), "dependencies":sum(bool(j.get("depends_on")) for j in jobs),
            "invalid_handoffs":sum(bool(j.get("handoff",{}).get("issues")) for j in jobs),
            "failed_jobs":sum(j.get("status")!="completed" for j in jobs),
            "validation": {k: v for k,v in run.get("validation",{}).items()
                if k in ("unknown_source_ids","future_source_ids","failed_assignments","handoff_issues",
                         "review_status","final_finish_reason")},
            "stages":dict(stages), "finish_reasons":dict(finishes), "model_transport_failures":dict(transport),
            "usage_missing":usage_missing, "retrieval":dict(retrieval)}


def p95(values):
    v = sorted(values)
    index = 0.95 * (len(v)-1)
    lower = int(index)
    return v[lower]+(index-lower)*(v[min(lower+1,len(v)-1)]-v[lower])


def summarize(rows):
    dollars = sum(r["cost_floor"] for r in rows)
    wins = sum(r["passed"] is True for r in rows)
    phases = defaultdict(Counter)
    states, routes, failures, transition = Counter(), Counter(), Counter(), Counter()
    for r in rows:
        states[r["state"]] += 1
        if r["route"]:
            routes[r["route"]] += 1
        for name, values in r["stages"].items():
            phases[name].update(values)
        transition[(r["first_passed"],r["passed"])] += 1
        if r["route"] == "team":
            failures["cases"] += r["state"] != "completed"
            for k in ("invalid_handoffs","failed_jobs","dependencies"):
                failures[k] += r[k]
    return {"episodes":len(rows), "passes":wins, "states":dict(states), "routes":dict(routes),
            "mean_model_calls":mean(r["budget"]["model_calls"] for r in rows),
            "mean_http_semaphore_wait":mean(sum(x["semaphore_wait_seconds"] for x in r["stages"].values()) for r in rows),
            "mean_output_tokens":mean(r["output_tokens"] for r in rows),
            "mean_input_tokens":mean(r["input_tokens"] for r in rows),
            "p95_seconds":p95([r["seconds"] for r in rows]), "usd_known_floor":dollars,
            "cost_complete":sum(r["cost"] is not None for r in rows),
            "usd_per_pass_known_floor":dollars/wins if wins else None,
            "team_issues":dict(failures),
            "phases": {name: dict(values) for name,values in phases.items()},
            "first_to_final":{str(k):v for k,v in transition.items()}}


def analyze(batch_path, runs):
    batch_path = Path(batch_path)
    if batch_path.is_dir():
        batch_path /= "batch.json"
    batch = read(batch_path)
    rows = [episode(runs, cell) for cell in batch["results"]]
    groups = defaultdict(list)
    for r in rows:
        groups[r["mode"]].append(r)
    pairs = {}
    single = {(r["task"],r["repeat"]):r for r in groups["single"]}
    for mode, candidates in groups.items():
        if mode == "single":
            continue
        comparison = defaultdict(Counter)
        for r in candidates:
            other = single.get((r["task"],r["repeat"]))
            if other is None:
                continue
            for label in set(("all",r["route"] or "all")):
                b = comparison[label]
                b["paired"] += 1
                b["wins_over_single"] += r["passed"] is True and other["passed"] is False
                b["losses_to_single"] += r["passed"] is False and other["passed"] is True
                b["other_or_equal"] += r["passed"] == other["passed"]
                b["extra_model_calls"] += r["budget"]["model_calls"] - other["budget"]["model_calls"]
                b["extra_seconds"] += r["seconds"]-other["seconds"]
                b["extra_known_usd"] += r["cost_floor"]-other["cost_floor"]
        pairs[mode] = dict(comparison)
    return {"batch_id":batch["id"],"dataset":batch["dataset"],
            "summary":{k:summarize(v) for k,v in groups.items() if v},
            "paired_to_single":pairs,"episodes":rows}


if __name__ == "__main__":
    opts = argparse.ArgumentParser(description=__doc__)
    opts.add_argument("batches", nargs="+", type=Path)
    opts.add_argument("--runs", type=Path, default=Path("runs"))
    opts.add_argument("--out", type=Path, required=True)
    args = opts.parse_args()
    study = [analyze(b,args.runs) for b in args.batches]
    args.out.write_text(json.dumps(study,indent=2,ensure_ascii=False)+"\n",encoding="utf-8")
