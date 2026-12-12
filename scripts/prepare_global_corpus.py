#!/usr/bin/env python3
"""Collect each Global50 question independently and resume completed shards."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from finmas.core import utc_now
from finmas.experiments import load_tasks, prepare_corpus, write_json
from finmas.tools import SOURCE_STRENGTH, benchmark_artifact
from finmas_config import load_settings


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--workers", type=int, choices=range(1,5), default=3)
    parser.add_argument("--runs", type=Path, default=ROOT/"runs")
    parser.add_argument("--config", type=Path)
    parser.add_argument("--env-file", type=Path)
    args = parser.parse_args()
    if args.out.exists():
        parser.error("Choose a new output path for a new frozen collection")
    settings = load_settings(args.config, args.env_file)
    tasks = load_tasks("global50")
    shards = args.out.with_suffix(".shards")
    shards.mkdir(parents=True, exist_ok=True)
    identity = hashlib.sha256()
    for file in sorted((ROOT/"finmas").glob("*.py")) + [ROOT/"data/global50.questions.jsonl", Path(__file__)]:
        identity.update(file.name.encode() + file.read_bytes())
    identity.update(json.dumps({"model":settings.model_identity(),"runtime":settings.runtime,
                                "pricing":settings.pricing}, sort_keys=True).encode())
    manifest = shards/"collection.sha256"
    if manifest.exists() and manifest.read_text(encoding="utf-8") != identity.hexdigest():
        parser.error("The data or collector has changed. Use a fresh output path.")
    manifest.write_text(identity.hexdigest())

    def collect(task):
        target = shards/(task["id"]+".json")
        if not target.exists():
            prepare_corpus(settings, "global50", [task["id"]], target, args.runs)
        result = json.loads(target.read_bytes())
        if result["task_ids"] != [task["id"]] or len(result["collection_health"]) != 1:
            raise ValueError(f"Incomplete shard {target}")
        return result

    documents, records, index = {}, {}, {}
    result = {"schema":1, "created_at":utc_now(), "dataset":"global50", "task_ids":[], "collection_errors":[],
              "collection_run_ids":[], "collection_health":[], "known_collection_cost_usd":0,
              "collection_cost_complete":True, "collector_sha256":identity.hexdigest()}
    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        for shard in pool.map(collect, tasks):
            for key in ("task_ids", "collection_errors", "collection_run_ids", "collection_health"):
                result[key].extend(shard[key])
            result["known_collection_cost_usd"] += shard["known_collection_cost_usd"]
            result["collection_cost_complete"] &= shard["collection_cost_complete"]
            scope = {"urls": [], "record_keys": []}
            index[shard["task_ids"][0]] = scope
            for doc in shard["documents"]:
                if benchmark_artifact(doc["url"], doc.get("title",""), doc.get("text","")):
                    continue
                scope["urls"].append(doc["url"])
                old = documents.get(doc["url"])
                def rank(item):
                    return SOURCE_STRENGTH.get(item.get("retrieval_level"), 0), len(item.get("text",""))
                if old is None or rank(doc) > rank(old):
                    documents[doc["url"]] = doc
            for record in shard["structured_records"]:
                key = json.dumps([record["name"], record["arguments"]], sort_keys=True)
                records.setdefault(key, record)
                scope["record_keys"].append(key)
    result.update(documents=[documents[key] for key in sorted(documents)],
                  structured_records=[records[key] for key in sorted(records)])
    record_index = {key:i for i,key in enumerate(sorted(records))}
    result["task_index"] = {task: {"urls": scope["urls"],
                                 "structured_indices": [record_index[k] for k in scope["record_keys"]]}
                            for task, scope in index.items()}
    write_json(args.out, result)
    print(f"Saved {args.out}: {len(tasks)} questions, {len(documents)} documents", flush=True)


if __name__ == "__main__":
    main()
