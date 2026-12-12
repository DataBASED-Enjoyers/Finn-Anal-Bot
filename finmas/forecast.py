"""Commit a retail-sector forecast before releasing the next dated evidence packet."""
import hashlib
import json
import math
from pathlib import Path
import re

from finmas_config import ROOT
from .core import Journal
from .pipeline import run_research


def forecast_values(article):
    matches = re.findall(r'PROJECTION\s*(\{[^{}\n]+\})', article)
    if len(matches) != 1:
        raise ValueError("Expected one PROJECTION JSON object")
    values = json.loads(matches[0])
    fields = {"point_pct", "low_pct", "high_pct", "p_above_18"}
    if set(values) != fields or any(type(v) not in (float, int) or not math.isfinite(v) for v in values.values()):
        raise ValueError("Projection fields must be finite numbers")
    if not values["low_pct"] <= values["point_pct"] <= values["high_pct"] or not 0 <= values["p_above_18"] <= 1:
        raise ValueError("Invalid projection bounds/probability")
    return values


def run_forecast(settings, mode, runs_root):
    case = json.loads((ROOT / "data/retail_forecast.json").read_text(encoding="utf-8"))
    parent = Journal(runs_root, settings, {"kind":"staged_forecast", "task_id":"RU10", "mode":mode})
    commitments = []
    try:
        for index, cutoff in enumerate(case["cutoffs"], 1):
            cards = [card for card in case["public_inputs"] if card["published_at"] <= cutoff]
            packet = {"schema":1, "created_at":cutoff, "task_ids":["RU10"], "documents":cards,
                      "structured_records":[], "collection_errors":[]}
            name = f"stage-{index}.corpus.json"
            parent.write_json(name, packet)
            question = case["question"]
            if commitments:
                question += "\nПредыдущий зафиксированный прогноз: " + json.dumps(commitments[-1]["forecast"])
            outcome = run_research(settings, question, mode, cutoff, "ru", runs_root, "RU10",
                                   corpus=parent.path/name, metadata={"forecast_id": parent.run_id, "stage": index},
                                   output_instruction="Write a short Russian forecast, at most 160 words. Give dated observations with [S1] citations, assumptions, a range and the requested PROJECTION JSON line. Use the numbers in the question's requested units. Omit charts.")
            run_dir = Path(outcome["path"])
            if outcome["state"] != "completed":
                raise ValueError(f"stage {index}, run {outcome['run_id']}: {outcome['state']}")
            raw = (run_dir / "draft.md").read_bytes()
            forecast = forecast_values(raw.decode())
            commitment = {"stage":index, "cutoff":cutoff, "run_id":outcome["run_id"], "forecast":forecast,
                          "solver_cost_usd":outcome["metrics"]["cost_usd"],
                          "answer_sha256":hashlib.sha256(raw).hexdigest(),
                          "corpus_sha256":outcome["corpus_sha256"]}
            parent.write_json(f"stage-{index}.commit.json", commitment)
            parent.event("forecast_committed", stage=index, answer_sha256=commitment["answer_sha256"])
            commitments.append(commitment)
        # Only the scoring side reads the later realized revenues.
        gold = json.loads((ROOT / "private/retail_forecast.outcome.json").read_text(encoding="utf-8"))
        actual = 100*(sum(gold["fy2025_mln"])/sum(gold["fy2024_mln"])-1)
        scores = []
        for c in commitments:
            f = c["forecast"]
            scores.append({"stage":c["stage"], "absolute_error_pp":abs(f["point_pct"]-actual),
                           "interval_covers":f["low_pct"] <= actual <= f["high_pct"],
                           "interval_width_pp":f["high_pct"]-f["low_pct"],
                           "brier":(f["p_above_18"]-int(actual>18))**2})
        parent.finish(state="completed", actual_growth_pct=actual, commitments=commitments, scores=scores)
    except Exception as exc:
        parent.finish(state="failed", error=settings.redact(exc), commitments=commitments)
        raise
    return parent.path
