#!/usr/bin/env python3
"""Compare full modes and ablations from matched frozen batches without new API calls."""
import argparse
from copy import deepcopy
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from finmas.stability import stability


def compare(paths):
    rows, plan, names, batch_ids = [], [], [], []
    reference = None
    hashes = set()
    for path in paths:
        path = Path(path)
        batch = json.loads((path/"batch.json").read_bytes())
        runs = path.parent.parent
        identities = {item["task"]["id"]: item["task"] for item in batch["plan"]}
        signature = (batch["dataset"], identities, batch["corpus_sha256"], batch.get("model_identity"),
                     batch["repeats"], batch["seed"])
        if not batch["corpus_sha256"] or not batch.get("model_identity") or not identities:
            raise ValueError("Comparison requires a frozen corpus, model identity and tasks")
        if reference is not None and signature != reference:
            raise ValueError("Batches differ in corpus, tasks, repeats, seed or model")
        reference = signature
        batch_ids.append(batch["id"])
        for mode in batch["modes"]:
            label = mode if not batch.get("ablation") else mode+"/"+batch["ablation"]
            if label in names:
                raise ValueError("Repeated comparison arm " + label)
            names.append(label)
        for item in batch["plan"]:
            item = deepcopy(item)
            if batch.get("ablation"):
                item["mode"] += "/"+batch["ablation"]
            plan.append(item)
        for item in batch["results"]:
            folder = runs/item["run_id"]
            run = json.loads((folder/"run.json").read_bytes())
            hashes.add((run["code_sha256"], run.get("prompts_sha256"),
                        json.dumps(run["configuration"]["limits"], sort_keys=True)))
            if batch.get("ablation"):
                run["mode"] += "/"+batch["ablation"]
            grade_path = folder/"grade.json"
            grade = json.loads(grade_path.read_bytes()) if grade_path.exists() else {}
            first = folder/"first_candidate.grade.json"
            if first.exists():
                grade["first_candidate_passed"] = json.loads(first.read_bytes()).get("passed")
            rows.append((run, grade))
    if len(hashes) != 1:
        raise ValueError("Solver code, agent instructions or budget differs between episodes")
    combined = {"modes": names, "plan": plan, "seed": reference[-1]}
    return {"batch_ids": batch_ids, "corpus_sha256": reference[2], "solver_sha256": next(iter(hashes))[0],
            "model_identity": reference[3], "stability": stability(combined, rows)}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("batches", type=Path, nargs="+")
    args = parser.parse_args()
    print(json.dumps(compare(args.batches), ensure_ascii=False, indent=2))
