#!/usr/bin/env python3
"""Index per-question archives and add public primary captures for Global50."""
import argparse
from collections import Counter
import hashlib
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from finmas.core import utc_now
from finmas.experiments import load_tasks, write_json
from finmas.timepolicy import TimePolicy
from finmas.tools import SOURCE_STRENGTH, benchmark_artifact


def corpus_from_shards(roots):
    public_capture = json.loads((ROOT / "data/global50.primary_sources.json").read_bytes())
    captures = public_capture["by_task"]
    tasks = load_tasks("global50")
    result = {"schema": 1, "dataset": "global50", "created_at": utc_now(),
              "task_ids": [t["id"] for t in tasks], "collection_run_ids": [], "collection_errors": [],
              "collection_health": [], "task_index": {}, "documents": [], "structured_records": [],
              "known_collection_cost_usd": 0, "collection_cost_complete": True,
              "policy": "Task-specific source snapshots. Public evidence only."}
    stored_documents, stored_records, manifest = {}, {}, {}

    def store(collection, registry, record):
        digest = hashlib.sha256(json.dumps(record, sort_keys=True).encode()).hexdigest()
        if digest not in registry:
            registry[digest] = len(result[collection])
            result[collection].append(record)
        return registry[digest]

    def rank(document):
        return SOURCE_STRENGTH.get(document.get("retrieval_level"), 0), len(document.get("text", ""))

    for task in tasks:
        ident = task["id"]
        policy = TimePolicy(task["as_of"])
        chosen, indices, parents = {}, set(), []
        candidates = list(captures.get(ident, []))
        for record in public_capture.get("structured_by_task", {}).get(ident, []):
            indices.add(store("structured_records", stored_records, record))
        exclusion = Counter()
        for root in roots:
            path = root / (ident + ".json")
            if not path.is_file():
                continue
            raw = path.read_bytes()
            shard = json.loads(raw)
            if shard["task_ids"] != [ident]:
                raise ValueError(f"Shard task mismatch in {path}")
            parents.append({"name": path.name, "sha256": hashlib.sha256(raw).hexdigest()})
            result["collection_run_ids"].extend(shard.get("collection_run_ids", []))
            result["known_collection_cost_usd"] += shard["known_collection_cost_usd"]
            result["collection_cost_complete"] &= shard["collection_cost_complete"]
            result["collection_errors"].extend({**err, "task_id": ident} for err in shard["collection_errors"])
            candidates.extend(shard["documents"])
            for record in shard.get("structured_records", []):
                indices.add(store("structured_records", stored_records, record))
        if not parents:
            raise ValueError(f"Missing collection shard: {ident}")
        for doc in candidates:
            url, title, body = doc["url"], doc.get("title", ""), doc.get("text", "")
            if benchmark_artifact(url, title, body):
                exclusion["benchmark_artifact"] += 1
                continue
            if policy.assess(doc)["temporal_status"] == "after_cutoff":
                exclusion["after_cutoff"] += 1
                continue
            if url not in chosen or rank(doc) > rank(chosen[url]):
                chosen[url] = doc
        slots = [store("documents", stored_documents, doc) for _, doc in sorted(chosen.items())]
        manifest[ident] = parents
        result["task_index"][ident] = {"document_indices": slots, "structured_indices": sorted(indices)}
        result["collection_health"].append({"task_id": ident, "sources": len(chosen),
            "full_or_structured": sum(rank(d)[0] >= SOURCE_STRENGTH["curated_primary_facts"] for d in chosen.values()),
            "primary_captures": len(captures.get(ident, [])), "excluded": dict(exclusion),
            "answer_coverage": "independent audit recorded separately"})
    result["shards"] = manifest
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("shards", nargs="+", type=Path)
    args = parser.parse_args()
    if args.out.exists():
        parser.error("Use a new output filename for each frozen corpus")
    corpus = corpus_from_shards(args.shards)
    write_json(args.out, corpus)
    print(f"{args.out}: {len(corpus['task_ids'])} questions, {len(corpus['documents'])} source versions.")
