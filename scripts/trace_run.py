#!/usr/bin/env python3
"""Inspect a FinMAS episode without printing prompts, credentials or response text."""
import argparse
from collections import Counter
import json
from pathlib import Path


def inspect(path):
    path = Path(path)
    meta = json.loads((path / "run.json").read_text(encoding="utf-8"))
    schema = meta.get("trace_schema", 1)
    kinds, finishes, actors, reasons, returned = Counter(), Counter(), Counter(), Counter(), set()
    opened = {name: set() for name in ("model", "tool", "http")}
    closed = {name: set() for name in opened}
    starts = {"model_started": ("model","model_call_id"), "tool_started": ("tool","tool_span_id"),
              "http_started": ("http","request_id")}
    ends = {"model_message": ("model","model_call_id"), "model_failed": ("model","model_call_id"),
            "tool_finished": ("tool","tool_span_id"), "http_finished": ("http","request_id")}
    agents, faults = set(), []
    reasoning = {"present":0, "nonempty":0, "chars":0, "reported_tokens":0, "token_count_present":0}
    with (path / "events.jsonl").open(encoding="utf-8") as stream:
        for number, line in enumerate(stream, 1):
            ev = json.loads(line)
            kind = ev["kind"]
            kinds[kind] += 1
            if ev.get("seq") != number:
                faults.append(f"seq {number}")
            if schema >= 2 and ev.get("run_id") != meta["run_id"]:
                faults.append(f"run_id at {number}")
            if kind in starts or kind in ends:
                table, event_map = (opened, starts) if kind in starts else (closed, ends)
                label, field = event_map[kind]
                span = ev.get(field)
                if span:
                    if span in table[label]:
                        faults.append(f"duplicate {label} boundary at {number}")
                    table[label].add(span)
                elif schema >= 2:
                    faults.append(f"missing {field} at {number}")
            if kind == "model_message":
                actors[ev.get("actor")] += 1
                if ev.get("returned_model"):
                    returned.add(ev["returned_model"])
                finishes[str(ev.get("finish_reason"))] += 1
                text = ev["message"].get("reasoning_content")
                if isinstance(text, str):
                    reasoning["present"] += 1
                    reasoning["nonempty"] += bool(text)
                    reasoning["chars"] += len(text)
                if type(ev.get("reasoning_tokens")) is int:
                    reasoning["reported_tokens"] += ev["reasoning_tokens"]
                    reasoning["token_count_present"] += 1
            if kind == "http_finished" and ev.get("state") != "ok":
                reasons[f"{ev.get('api_kind')}/{ev.get('state')}/{ev.get('http_status')}"] += 1
            if ev.get("assignment_id"):
                agents.add(ev["assignment_id"])
    if schema >= 2:
        for name in opened:
            if opened[name] != closed[name]:
                faults.append(f"{name}: {len(opened[name]-closed[name])} unfinished, {len(closed[name]-opened[name])} unmatched ends")
        if meta.get("state") not in ("queued","running") and kinds["run_finished"] != 1:
            faults.append("missing/duplicate terminal event")
    return {"run_id": meta["run_id"], "state": meta["state"], "trace_schema": schema, "model_identity": meta.get("model_identity"),
            "returned_models": sorted(returned), "model_messages_by_actor": dict(actors), "finish_reasons": dict(finishes),
            "provider_reasoning": reasoning, "http_errors": dict(reasons), "event_counts": dict(kinds),
            "assignment_ids": sorted(agents), "structural_issues": faults,
            "trace_complete": not faults if schema >= 2 else None}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run", type=Path)
    result = inspect(parser.parse_args().run)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    raise SystemExit(bool(result["structural_issues"]))
