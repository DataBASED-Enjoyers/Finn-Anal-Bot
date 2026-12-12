"""Task-macro accuracy on three fresh attempts and matched cluster uncertainty."""
from collections import Counter, defaultdict
from itertools import combinations
import math
import random
from statistics import mean


def quantile(values, probability):
    ordered = sorted(values)
    index = (len(ordered) - 1) * probability
    lo, hi = math.floor(index), math.ceil(index)
    return ordered[lo] + (ordered[hi] - ordered[lo]) * (index - lo)


def paired_interval(scores, tasks, draws, seed):
    clusters = defaultdict(list)
    for task in sorted(scores):
        clusters[tasks[task].get("cluster") or tasks[task].get("source_id") or task].append(task)
    strata = defaultdict(list)
    for ids in clusters.values():
        strata[tuple(sorted({str(tasks[i].get("difficulty") or "all") for i in ids}))].append(ids)
    point = mean(scores.values()) if scores else None
    counts = {" / ".join(k): len(v) for k, v in strata.items()}
    result = {"estimate": point, "tasks": len(scores), "clusters": len(clusters), "clusters_per_stratum": counts,
              "ci95": None, "singleton_strata": [k for k, v in counts.items() if v == 1]}
    if not any(len(group) > 1 for group in strata.values()):
        return result
    rng = random.Random(seed)
    simulated = []
    for _ in range(draws):
        total = 0
        for group in strata.values():
            selected = [i for cluster in rng.choices(group, k=len(group)) for i in cluster]
            total += mean(scores[i] for i in selected) * sum(map(len, group))
        simulated.append(total / len(scores))
    result["ci95"] = [quantile(simulated, .025), quantile(simulated, .975)]
    return result


def stability(batch, episodes, draws=4000):
    tasks = {p["task"]["id"]: p["task"] for p in batch.get("plan", []) if "task" in p}
    modes = batch.get("modes") or sorted({r["mode"] for r, _ in episodes})
    by_cell, by_candidate = {}, {}
    for run, grade in episodes:
        key = (run.get("task_id"), run.get("experiment_mode", run["mode"]), run.get("repeat"))
        if key in by_cell:
            raise ValueError(f"Duplicate benchmark cell {key}")
        by_cell[key] = (None if grade.get("status") == "excluded_reference"
                        else False if run["state"] != "completed" else grade.get("passed"))
        by_candidate[key] = grade.get("first_candidate_passed")
    result = {"definition": "Per-task mean binary pass over independent repeats 1,2,3; equal task weights. Missing judge is unknown; execution failure counts as zero.",
              "bootstrap": {"method": "paired task-cluster resampling within strata, fixed stratum weights",
                            "draws": draws, "seed": batch.get("seed", 42)}, "modes": {}, "paired_differences": []}
    scores = {}
    for mode in modes:
        counts, candidate_counts, first, candidates = {}, {}, [], []
        for task in tasks:
            attempts = [by_cell.get((task,mode,i)) for i in (1,2,3)]
            if type(attempts[0]) is bool:
                first.append(attempts[0])
            if all(type(x) is bool for x in attempts):
                counts[task] = sum(attempts)
            drafts = [by_candidate.get((task,mode,i)) for i in (1,2,3)]
            if all(type(x) is bool for x in drafts):
                candidate_counts[task] = sum(drafts)
            candidates.extend(x for x in drafts if type(x) is bool)
        scores[mode] = {t: n/3 for t,n in counts.items()}
        hist = Counter(counts.values())
        planned = len(tasks)
        result["modes"][mode] = {"planned_tasks": planned, "complete_triplets": len(counts),
            "avg_at_3": mean(scores[mode].values()) if len(counts) == planned and planned else None,
            "observed_triplets": paired_interval(scores[mode], tasks, draws, batch.get("seed",42)),
            "passes_out_of_three": {str(i):hist[i] for i in range(4)}, "per_task": counts,
            "repeat_1_observed_pass_rate": mean(first) if first else None, "repeat_1_graded":len(first),
            "first_candidate_avg_at_3": mean(n / 3 for n in candidate_counts.values())
                if len(candidate_counts) == planned and planned else None,
            "first_candidate_complete_triplets": len(candidate_counts),
            "first_candidate_per_task": candidate_counts,
            "first_candidate_observed_pass_rate": mean(candidates) if candidates else None,
            "first_candidate_graded":len(candidates)}
    for a,b in combinations(modes,2):
        matched = {t:scores[a][t]-scores[b][t] for t in tasks if t in scores[a] and t in scores[b]}
        result["paired_differences"].append({"mode_a":a,"mode_b":b,"difference":"a_minus_b",
            **paired_interval(matched,tasks,draws,batch.get("seed",42))})
    return result
