"""Freeze task-specific public evidence for the Challenge4 comparison."""
import argparse
from datetime import datetime, timezone
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def challenge_corpus():
    source_file = ROOT / "data/challenge.primary_sources.json"
    pack = json.loads(source_file.read_bytes())
    documents = []
    task_index = {task_id: {"document_indices": [], "structured_indices": []}
                  for task_id in pack["task_ids"]}
    for source in pack["sources"]:
        scope = source["task_ids"]
        if not scope or any(task_id not in task_index for task_id in scope):
            raise ValueError(f"Invalid task scope for {source['url']}")
        for task_id in scope:
            task_index[task_id]["document_indices"].append(len(documents))
        documents.append({key: value for key, value in source.items() if key != "task_ids"})
    if any(not row["document_indices"] for row in task_index.values()):
        raise ValueError("Each challenge must have at least one public source")
    records = []
    for task_id, entries in pack.get("structured_by_task", {}).items():
        for entry in entries:
            task_index[task_id]["structured_indices"].append(len(records))
            records.append(entry)
    return {
        "schema": 1, "dataset": "challenge", "created_at": datetime.now(timezone.utc).isoformat(),
        "task_ids": pack["task_ids"], "task_index": task_index, "documents": documents,
        "structured_records": records, "collection_errors": [], "collection_run_ids": [],
        "known_collection_cost_usd": 0, "collection_cost_complete": True,
        "policy": "Task-scoped public source excerpts. No private answers or grading rubric.",
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    corpus = challenge_corpus()
    args.out.parent.mkdir(parents=True, exist_ok=True)
    with args.out.open("x", encoding="utf-8") as output:
        json.dump(corpus, output, ensure_ascii=False, indent=2)
        output.write("\n")
    print(f"{args.out}: {len(corpus['task_ids'])} cases, {len(corpus['documents'])} sources")
