#!/usr/bin/env python3
"""Recalculate the archived benchmark results and verify the saved Blackboard demo."""
import argparse
from collections import Counter, defaultdict
from decimal import Decimal
import hashlib
import json
from math import fsum, isclose
from pathlib import Path
import sys


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from finmas.stability import paired_interval, quantile, stability


BATCH = "batch-20261210T144652-27e59f"
HOLDOUT = "batch-20261211T134101-61933b"
REVIEW = "batch-20261211T194456-ee7ef6"
DEMO = "20261210T232510-70463500"


def read(path):
    return json.loads(path.read_bytes())


def file_hash(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def object_hash(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def require(condition, message):
    if not condition:
        raise ValueError(message)


def judge_requests(runs, grade):
    evaluation = grade.get("evaluation_run_id")
    if not evaluation:
        return []
    with (runs / "evaluations" / evaluation / "events.jsonl").open("rb") as trace:
        events = (json.loads(line) for line in trace if b'"http_started"' in line)
        return [e["payload"] for e in events if e["kind"] == "http_started" and e["api_kind"] == "model"]


def snapshot_hashes(snapshot, prompt_spec):
    prompt_sha = object_hash(prompt_spec["files"])
    require(prompt_sha == prompt_spec["sha256"], "Prompt snapshot hash mismatch")
    require(all((snapshot / path).read_text(encoding="utf-8") == text for path, text in prompt_spec["files"].items()),
            "Prompt files differ from the study snapshot")
    code = hashlib.sha256()
    for path in sorted((snapshot / "finmas").glob("*.py")):
        code.update(path.name.encode() + path.read_bytes())
    code.update(prompt_sha.encode())
    return code.hexdigest(), prompt_sha


def verify_comparison(root):
    runs = root / "runs"
    directory = runs / "batches" / BATCH
    batch = read(directory / "batch.json")
    stored = read(directory / "summary.json")
    planned = {(p["task"]["id"], p["mode"], p["repeat"]) for p in batch["plan"]}
    results = {(r["task_id"], r["mode"], r["repeat"]) for r in batch["results"]}
    require(planned == results and len(results) == len(batch["results"]) == 288, "Incomplete Global16 factorial plan")
    require(batch["repeats"] == 3 and batch["retrieval"] == "frozen", "Unexpected Global16 protocol")
    require(file_hash(root / "corpora/global50-frozen-v3.json") == batch["corpus_sha256"], "Frozen corpus SHA-256 mismatch")

    snapshot = runs / "snapshots/global-v080-20261210"
    prompt_spec = read(runs / batch["results"][0]["run_id"] / "prompts.json")
    code_sha, prompt_sha = snapshot_hashes(snapshot, prompt_spec)
    gold = {}
    for line in (snapshot / "private/global50.gold.jsonl").read_text(encoding="utf-8").splitlines():
        task = json.loads(line)
        gold[task["id"]] = object_hash(task)

    grouped = defaultdict(list)
    limits_ref = None
    identical_judge_conflicts = []
    for result in batch["results"]:
        folder = runs / result["run_id"]
        run = read(folder / "run.json")
        first = read(folder / "first_candidate.grade.json")
        final = read(folder / "grade.json")
        limits = run["configuration"]["limits"]
        if limits_ref is None:
            limits_ref = limits
        require(run["code_sha256"] == code_sha and run["prompts_sha256"] == prompt_sha
                and run["corpus_sha256"] == batch["corpus_sha256"], "Run snapshot mismatch " + run["run_id"])
        require(limits == limits_ref and run["model_identity"] == batch["model_identity"],
                "Run limits or model differ " + run["run_id"])
        for grade, filename in ((first, "first_candidate.md"), (final, "draft.md")):
            require(grade["status"] == "graded" and type(grade["passed"]) is bool, "Ungraded run " + run["run_id"])
            if "gold_sha256" in grade:
                require(grade["gold_sha256"] == gold[result["task_id"]], "Wrong frozen rubric " + run["run_id"])
            if "answer_sha256" in grade:
                require(file_hash(folder / filename) == grade["answer_sha256"], "Changed answer " + run["run_id"])
        if first["passed"] != final["passed"] and first.get("answer_sha256") == final.get("answer_sha256"):
            payloads = judge_requests(runs, first)
            if payloads and payloads == judge_requests(runs, final):
                identical_judge_conflicts.append({"mode": result["mode"], "task_id": result["task_id"],
                    "repeat": result["repeat"], "run_id": run["run_id"], "first": first["passed"], "final": final["passed"]})
        grouped[result["mode"]].append((run, {**final, "first_candidate_passed": first["passed"]}))

    derived = stability(batch, [item for cohort in grouped.values() for item in cohort])
    rows = []
    for old in stored["rows"]:
        mode = old["mode"]
        cohort = grouped[mode]
        stage = derived["modes"][mode]
        n = len(cohort)
        successes = sum(grade["passed"] for _, grade in cohort)
        first = sum(grade["first_candidate_passed"] for _, grade in cohort)
        metrics = [run["metrics"] for run, _ in cohort]
        require(n == 48 and all(m["usage_coverage"] == 1 and m["cost_usd"] is not None for m in metrics),
                "Incomplete cost coverage " + mode)
        time = quantile([m["budget"]["elapsed_seconds"] for m in metrics], .95)
        cost = fsum(m["cost_usd"] for m in metrics) / successes
        tokens = {field: sum(m["known_token_totals"][field] for m in metrics)
                  for field in ("prompt_tokens", "completion_tokens")}
        require(isclose(time, old["p95_seconds"]) and isclose(cost, old["solver_cost_per_success_usd"])
                and isclose(successes / n, old["avg_at_3"]) and isclose(first / n, stage["first_candidate_avg_at_3"])
                and old["known_total_prompt_tokens"] == tokens["prompt_tokens"]
                and old["known_total_completion_tokens"] == tokens["completion_tokens"],
                "Published metric mismatch " + mode)
        conflicts = [x for x in identical_judge_conflicts if x["mode"] == mode]
        rows.append({"mode": mode, "runs": n, "first_pass": first, "final_pass": successes, "avg_at_3": successes / n,
                     "technical_completion": sum(run["state"] == "completed" for run, _ in cohort),
                     **tokens, "mean_tokens": sum(tokens.values()) / n, "p95_seconds": time,
                     "solver_cost_per_success_usd": cost, "known_judge_cost_usd": old["known_total_judge_cost_usd"],
                     "final_pass_sensitivity": [successes - sum(x["final"] for x in conflicts),
                                                successes + sum(x["first"] for x in conflicts)]})
    return {"batch_id": BATCH, "limits": limits_ref, "model": batch["model_identity"], "workers": batch["workers"],
            "corpus_sha256": batch["corpus_sha256"], "code_sha256": code_sha, "prompts_sha256": prompt_sha,
            "tasks_by_difficulty": dict(sorted(Counter(p["difficulty"] for p in
                {x["task"]["id"]: x["task"] for x in batch["plan"]}.values()).items())),
            "shared_corpus_cost_usd": batch["shared_corpus_known_collection_cost_usd"],
            "modes": rows, "identical_judge_conflicts": identical_judge_conflicts,
            "paired_differences": derived["paired_differences"]}


def holdout_cost(metrics):
    require(metrics["search_fetch_cost_usd"] == 0, "Unexpected paid retrieval in a frozen study")
    if metrics["cost_usd"] is None:
        return metrics["known_model_cost_usd"] / 2
    tokens = metrics["known_token_totals"]
    # The entire recorded series ran at the published off-peak rates.
    return (tokens["prompt_cache_hit_tokens"] * .003 + tokens["prompt_cache_miss_tokens"] * .15
            + tokens["completion_tokens"] * .60) / 1_000_000


def verify_holdout(root, review=False):
    runs = root / "runs"
    batch_id = REVIEW if review else HOLDOUT
    expected = 90 if review else 108
    directory = runs / "batches" / batch_id
    batch = read(directory / "batch.json")
    report = read(directory / ("review/FinMAS-Review-Results.json" if review else "holdout/FinMAS-Holdout-Results.json"))
    snapshot = runs / "snapshots" / ("review-20261211" if review else "holdout-20261211")
    stem = "review_holdout" if review else "defense_holdout"
    plan = {(x["task"]["id"], x["mode"], x["repeat"]) for x in batch["plan"]}
    executed = {(x["task_id"], x["mode"], x["repeat"]) for x in batch["results"]}
    require(batch["state"] == "completed" and batch["retrieval"] == "frozen" and batch["repeats"] == 3
            and plan == executed and len(executed) == len(batch["results"]) == expected, "Incomplete frozen study plan")
    require(file_hash(snapshot / f"data/{stem}.corpus.json") == batch["corpus_sha256"],
            "Frozen corpus hash mismatch")
    for line in (snapshot / "INPUTS.sha256").read_text(encoding="utf-8").splitlines():
        digest, path = line.split(maxsplit=1)
        require(file_hash(snapshot / path) == digest, "Changed Holdout6 input " + path)
    code_sha, prompt_sha = snapshot_hashes(snapshot, read(runs / batch["results"][0]["run_id"] / "prompts.json"))
    golds = {}
    for line in (snapshot / f"private/{stem}.gold.jsonl").read_text(encoding="utf-8").splitlines():
        gold = json.loads(line)
        golds[gold["id"]] = object_hash(gold)
    rows, evaluation_costs = defaultdict(list), {}
    limits = read(runs / batch["results"][0]["run_id"] / "run.json")["configuration"]["limits"]
    for item in batch["results"]:
        folder = runs / item["run_id"]
        run, grade = read(folder / "run.json"), read(folder / "grade.json")
        require(run["code_sha256"] == code_sha and run["prompts_sha256"] == prompt_sha
                and run["corpus_sha256"] == batch["corpus_sha256"] and run["configuration"]["limits"] == limits
                and run["model_identity"] == batch["model_identity"], "Changed Holdout6 run " + run["run_id"])
        require(grade["status"] == "graded" and type(grade["passed"]) is bool
                and grade["gold_sha256"] == golds[item["task_id"]]
                and grade["answer_sha256"] == file_hash(folder / "draft.md"), "Changed Holdout6 grade " + run["run_id"])
        judge_id = grade["evaluation_run_id"]
        evaluation = runs / "evaluations" / judge_id
        judge = read(evaluation / "run.json")
        require(judge["solver_run_id"] == run["run_id"] and judge_id not in evaluation_costs
                and (folder / "events.jsonl").stat().st_size > 0 and (evaluation / "events.jsonl").stat().st_size > 0,
                "Missing or mismatched Holdout6 trace " + run["run_id"])
        evaluation_costs[judge_id] = holdout_cost(judge["metrics"])
        rows[item["mode"]].append((run, grade))

    scores = stability(batch, [pair for items in rows.values() for pair in items])
    output_rows = []
    for stored in report["rows"]:
        mode = stored["mode"]
        n = len(rows[mode])
        passed = sum(grade["passed"] for _, grade in rows[mode])
        amount = fsum(holdout_cost(run["metrics"]) for run, _ in rows[mode])
        average = scores["modes"][mode]["avg_at_3"]
        known_cost_field = "known_solver_cost_offpeak_usd" if review else "offpeak_known_solver_cost_usd"
        complete_costs = sum(run["metrics"]["cost_usd"] is not None for run, _ in rows[mode])
        expected_costs = stored["complete_cost_episodes"] if review else n * stored["cost_coverage"]
        require(n == 18 and passed == stored["passes"] and isclose(average, stored["avg_at_3"])
                and complete_costs == expected_costs and isclose(amount, stored[known_cost_field]),
                "Frozen study result mismatch " + mode)
        output_rows.append({"mode": mode, "runs": n, "passed": passed, "avg_at_3": average, "solver_cost_usd": amount,
                            "complete_cost_episodes": complete_costs,
                            "solver_cost_per_success_usd": amount / passed if passed else None})
    judge_total = fsum(evaluation_costs.values())
    report_judge_total = report["tariff"]["judge_total"] if review else report["cost_basis"]["known_judge_cost_offpeak_usd"]
    require(isclose(judge_total, report_judge_total)
            and scores["paired_differences"] == report["stability"]["paired_differences"],
            "Frozen study judge cost or paired intervals differ")
    if review:
        verify_review_contrasts(batch, report, scores)
    return {"batch_id": batch_id, "tasks": len(golds), "runs": len(executed), "judge_cost_usd": judge_total,
            "modes": output_rows}


def verify_review_contrasts(batch, report, scores):
    tasks = {p["task"]["id"]: p["task"] for p in batch["plan"]}
    mode_data = [scores["modes"][mode]["per_task"] for mode in batch["modes"]]
    contrasts = [[] for _ in range(9)]
    for task in tasks:
        s, a, b, c, d = (data[task] / 3 for data in mode_data)
        edit_short, edit_long = b-a, d-c
        cap_old, cap_fixed = c-a, d-b
        values = (edit_short, edit_long, cap_old, cap_fixed, (edit_short+edit_long)/2,
                  (cap_old+cap_fixed)/2, edit_long-edit_short, b-s, d-s)
        for records, value in zip(contrasts, values):
            records.append((task, value))
    require(len(report["primary_contrasts"]) == len(contrasts), "Missing review contrasts")
    for record, data in zip(report["primary_contrasts"], contrasts):
        derived = paired_interval(dict(data), tasks, 4000, 42)
        require({k: record[k] for k in derived} == derived, "Review contrast differs " + record["name"])


def verify_demo(root):
    run = root / "runs" / DEMO
    stored = read(run / "run.json")
    result, = read(run / "financial_comparisons.json")
    sources = {doc["id"]: doc for doc in read(run / "sources.json")}
    require(stored["state"] == "completed" and result["status"] == "checked" and read(run / "grade.json")["passed"],
            "Unverified demonstration")
    completed = {}
    calc_start = None
    with (run / "events.jsonl").open("rb") as trace:
        for line in trace:
            if b'"task_finished"' in line or b'"comparison_started"' in line:
                e = json.loads(line)
                if e["kind"] == "task_finished" and e["status"] == "completed":
                    completed[e["task_id"]] = e["seq"]
                if e["kind"] == "comparison_started":
                    calc_start = e["seq"]
    require(len(result["depends_on"]) == 2 and calc_start is not None and all(
        completed.get(name, calc_start) < calc_start for name in result["depends_on"]), "Calculation ran before inputs")
    rows = []
    for row in result["rows"]:
        values = []
        for item in row["operands"]:
            source = sources[item["source_id"]]
            require(source["text_sha256"] == item["source_sha256"] and item["line"] in source["text"],
                    "Calculation source does not match observed rows")
            values.append(100 * Decimal(item["numerator"]) / Decimal(item["denominator"]))
        gap = values[0] - values[1]
        require(abs(gap - Decimal(str(row["gap_pp"]))) < Decimal("0.000001"), "Incorrect reported gap " + row["period"])
        rows.append({"period": row["period"], "lilly_pct": format(values[0], ".2f"),
                     "alphabet_pct": format(values[1], ".2f"), "gap_pp": format(gap, "+.2f")})
    return {"run_id": DEMO, "question": stored["question"], "task_completed_at": completed, "calculation_started_at": calc_start,
            "rows": rows, "sources": {key: sources[key]["url"] for key in ("S1", "S3")}}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=ROOT)
    selection = parser.add_mutually_exclusive_group()
    selection.add_argument("--demo", action="store_true", help="Only verify and replay the saved demonstration")
    selection.add_argument("--holdout", action="store_true", help="Verify Holdout6, including the off-peak tariff")
    selection.add_argument("--review", action="store_true", help="Verify the Blackboard reviewer experiment")
    args = parser.parse_args()
    try:
        if args.holdout or args.review:
            results = verify_holdout(args.root, review=args.review)
        else:
            results = {"demo": verify_demo(args.root)}
            if not args.demo:
                results["comparison"] = verify_comparison(args.root)
    except FileNotFoundError as error:
        parser.error(f"Missing archived input {error.filename}. "
                     "Extract FinMAS-Final-Review.zip and pass the extracted directory via --root.")
    print(json.dumps(results, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
