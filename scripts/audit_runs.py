#!/usr/bin/env python3
"""Read-only accounting audit of a runs directory or its ZIP; never calls an API."""
import argparse
from collections import Counter, defaultdict
import hashlib
import json
from pathlib import Path
import statistics
import zipfile

ROOT = Path(__file__).resolve().parents[1]


class Reader:
    def __init__(self, path):
        self.path = Path(path)
        self.archive = zipfile.ZipFile(path) if self.path.is_file() else None
        self.prefix = "runs/" if self.archive and any(n.startswith("runs/") for n in self.archive.namelist()) else ""
        self.names = [n[len(self.prefix):] for n in self.archive.namelist() if n.startswith(self.prefix)] if self.archive else [str(p.relative_to(self.path)).replace("\\", "/") for p in self.path.rglob("*") if p.is_file()]
    def raw(self, name):
        return self.archive.read(self.prefix + name) if self.archive else (self.path / name).read_bytes()
    def json(self, name, default=None):
        return json.loads(self.raw(name)) if name in self.names else default


def audit(path):
    reader = Reader(path)
    runs, events = {}, {}
    for name in sorted(reader.names):
        if name.count("/") == 1 and name.endswith("/run.json"):
            rid = name.split("/")[0]
            runs[rid] = reader.json(name)
            text = reader.raw(rid + "/events.jsonl").decode() if rid + "/events.jsonl" in reader.names else ""
            events[rid] = [json.loads(line) for line in text.splitlines() if line.strip()]
    inventory = []
    for rid, run in runs.items():
        m = run.get("metrics", {})
        sources = reader.json(rid + "/sources.json", [])
        inventory.append({"run_id": rid, "version": run.get("version"), "mode": run.get("mode"), "task_id": run.get("task_id"),
            "question": run.get("question"), "state": run.get("state"), "quality": run.get("quality"), "retrieval": run.get("retrieval"),
            "as_of": run.get("as_of"), "seconds": m.get("budget", {}).get("elapsed_seconds"), "cost_usd": m.get("cost_usd"),
            "source_count": len(sources), "source_levels": dict(Counter(s.get("retrieval_level") for s in sources)),
            "validation": run.get("validation"), "grade": reader.json(rid + "/grade.json"), "truncated_actors": run.get("truncated_actors", [])})
    batches = []
    for name in sorted(reader.names):
        if not (name.startswith("batches/") and name.endswith("/batch.json")):
            continue
        batch = reader.json(name)
        grouped = defaultdict(list)
        checks, errors, duplicate_http, models = [], [], Counter(), Counter()
        totals = Counter()
        for item in batch["results"]:
            rid = item["run_id"]
            run, ev = runs[rid], events[rid]
            m, grade = run["metrics"], reader.json(rid + "/grade.json", {})
            tokens, price = m.get("known_token_totals", {}), m.get("pricing", {})
            totals.update(solver_cost_usd=m.get("known_cost_usd", 0), judge_cost_usd=grade.get("known_cost_usd", grade.get("cost_usd")) or 0,
                          seconds=m["budget"]["elapsed_seconds"], model_calls=m["budget"]["model_calls"], tool_calls=m["budget"]["tool_calls"])
            valid_tokens = all(type(tokens.get(k)) is int for k in ["prompt_tokens", "prompt_cache_hit_tokens", "prompt_cache_miss_tokens", "completion_tokens"])
            if valid_tokens and price:
                expected = (tokens["prompt_cache_hit_tokens"] * price["input_cache_hit_per_million_usd"] + tokens["prompt_cache_miss_tokens"] * price["input_cache_miss_per_million_usd"] + tokens["completion_tokens"] * price["output_per_million_usd"]) / 1e6
                expected += sum(m["successful_web_requests"][k] * price[k + "_per_success_usd"] for k in ["search", "fetch"])
                checks.append({"run_id": rid, "cost_matches": m.get("cost_usd") is not None and abs(expected - m["cost_usd"]) < 1e-10,
                               "cache_split_matches": tokens["prompt_cache_hit_tokens"] + tokens["prompt_cache_miss_tokens"] == tokens["prompt_tokens"]})
            starts = [e for e in ev if e["kind"] == "http_started" and e.get("api_kind") != "model"]
            keys = Counter((e.get("api_kind"), e.get("url"), json.dumps(e.get("payload"), sort_keys=True)) for e in starts)
            duplicate_http[item["mode"]] += sum(n - 1 for n in keys.values())
            for event in ev:
                if event["kind"] == "http_finished" and event.get("api_kind") == "model":
                    models.update([event.get("response", {}).get("model", "unknown")])
                if event["kind"] == "tool_finished" and event.get("result", {}).get("error"):
                    errors.append({"run_id": rid, "task_id": item["task_id"], "mode": item["mode"], "tool": event.get("tool"), **event["result"]})
            grouped[item["mode"]].append((item, run, m, grade))
        rows, per_task = [], []
        for mode, values in sorted(grouped.items()):
            metrics = [m for _, _, m, _ in values]
            prompt = sum(m["known_token_totals"]["prompt_tokens"] for m in metrics)
            hits = sum(m["known_token_totals"]["prompt_cache_hit_tokens"] for m in metrics)
            rows.append({"mode": mode, "n": len(values), "auto_passed": sum(g.get("passed") is True for _, _, _, g in values),
                "mean_seconds": statistics.mean(m["budget"]["elapsed_seconds"] for m in metrics),
                "stdev_seconds": statistics.stdev(m["budget"]["elapsed_seconds"] for m in metrics) if len(metrics) > 1 else None,
                "median_seconds": statistics.median(m["budget"]["elapsed_seconds"] for m in metrics),
                "mean_cost_usd": statistics.mean(m["cost_usd"] for m in metrics) if all(m.get("cost_usd") is not None for m in metrics) else None,
                "prompt_tokens_total": prompt, "cache_hit_tokens_total": hits, "cache_hit_fraction": hits / prompt if prompt else None,
                "no_cache_cost_total_usd": sum(m.get("known_cost_without_model_cache_usd", 0) for m in metrics),
                "cache_savings_usd": sum(m.get("known_model_cache_savings_usd", 0) for m in metrics), "duplicate_http": duplicate_http[mode]})
            for task_id in sorted({i["task_id"] for i, _, _, _ in values}):
                ms = [m for i, _, m, _ in values if i["task_id"] == task_id]
                per_task.append({"task_id": task_id, "mode": mode, "n": len(ms),
                    "mean_seconds": statistics.mean(m["budget"]["elapsed_seconds"] for m in ms), "times": [m["budget"]["elapsed_seconds"] for m in ms],
                    "mean_cost_usd": statistics.mean(m["cost_usd"] for m in ms) if all(m.get("cost_usd") is not None for m in ms) else None, "mean_prompt_tokens": statistics.mean(m["known_token_totals"]["prompt_tokens"] for m in ms)})
        signatures = {hashlib.sha256(json.dumps(r.get("configuration", {}), sort_keys=True).encode()).hexdigest() for _, r, _, _ in sum(grouped.values(), [])}
        batches.append({"batch_id": batch["id"], "retrieval": batch.get("retrieval"), "repeats": batch["repeats"],
            "unique_tasks": sorted({i["task_id"] for i in batch["results"]}), "rows": rows, "per_task": per_task,
            "totals": dict(totals), "accounting_checks": checks, "tool_errors": errors, "returned_models": dict(models),
            "configuration_variants": len(signatures), "corpus_sha256": batch.get("corpus_sha256")})
    return {"schema": 1, "input_name": Path(path).name,
            "input_sha256": hashlib.sha256(Path(path).read_bytes()).hexdigest() if Path(path).is_file() else None,
            "note": "Accounting only; auto grades are original, not independently verified quality. Duplicate HTTP counts include public and failed requests. No API calls.",
            "run_count": len(runs), "inventory": inventory, "batches": batches}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("input", type=Path, help="runs directory or runs.zip")
    parser.add_argument("--out", type=Path, default=ROOT / "reports/pilot_audit.json")
    args = parser.parse_args()
    result = audit(args.input)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"Audited {result['run_count']} runs, {len(result['batches'])} batches -> {args.out}")
