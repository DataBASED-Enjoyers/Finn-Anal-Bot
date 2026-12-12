"""Materialize the preregistered historical Global sample without changing upstream questions."""
from collections import Counter
import hashlib
import json
from pathlib import Path
import re

from prepare_finsearchcomp import GLOBAL_SHA256, ROOT, REV, write_jsonl

# Operation and evidence cluster are assigned from the prompt before model runs.
BANDS = {
    "G1": ("one published series, filing or fiscal cell", {
        "501":"us_bank_credit", "507":"us_real_gdp", "513":"australia_inflation",
        "516":"iceland_services", "521":"g20_trade", "527":"south_africa_nni",
        "543":"lands_end_filing", "549":"plug_filing", "558":"upstart_filing", "604":"egypt_energy"}),
    "G2": ("resolve an external event, date or session and join to independent observations", {
        "005":"olympic_dates_reserves", "006":"graduation_msft", "046":"fed_2023",
        "047":"apple_corporate_action", "111":"tesla_2021_event", "209":"alphabet_2025_release",
        "211":"amd_event_window", "212":"powell_chicago", "220":"pfizer_settlement", "229":"election_tsla"}),
    "G3": ("reconstruct a full path, rolling window, trigger or extremum", {
        "017":"bitcoin_strategy", "023":"spx_2010_25", "024":"gold_daily", "050":"nasdaq_spx_spread",
        "060":"vix_window", "110":"daily_intraday_window", "202":"japan_yields",
        "225":"btc_closes", "227":"fed_2022_spx", "233":"tesla_volume_rule"}),
    "G4": ("align panels, definitions, denominators or base periods", {
        "015":"un_population", "199":"us_deaths", "201":"us_fixed_investment", "205":"amd_intel_quarters",
        "221":"oracle_filing_panel", "222":"jnj_geographies", "223":"unh_ttm", "224":"lilly_alphabet",
        "b029":"global_index_panel", "b036":"china_parity_panel"}),
    "G5": ("reconstruct the historical investment universe and screen or rank its members", {
        "010":"nyse_20240812", "021":"nasdaq_20240701", "203":"nasdaq_fundamentals",
        "208":"nasdaq_2024_profit", "210":"sp500_growth", "217":"ndx_volumes",
        "218":"dow_cap", "219":"market_cap_20250106", "226":"nasdaq_ipos", "234":"us_etf_20241001"}),
}


def main():
    source = ROOT / "third_party/finsearchcomp/finsearchcomp_data.json"
    if hashlib.sha256(source.read_bytes()).hexdigest() != GLOBAL_SHA256:
        raise ValueError("Unexpected pinned Global data")
    known = set()
    for name in ("fsc12", "fsc_dev4"):
        known.update(json.loads(line)["source_id"] for line in
                     (ROOT / "data" / (name + ".questions.jsonl")).read_text(encoding="utf-8").splitlines())
    indexed = {r["prompt_id"].rsplit("_", 1)[1]: r for r in json.loads(source.read_bytes())
               if "Historical_" in r["label"]}
    archive = ROOT / "private/global50.audit.json"
    audit = json.loads(archive.read_bytes())["cases"] if archive.exists() else {}
    public, private = [], []
    for band, (operation, ids) in BANDS.items():
        for suffix, cluster in ids.items():
            row = indexed[suffix]
            if row["prompt_id"] in known:
                raise ValueError("Legacy dev overlap " + suffix)
            task_id = "fsc_" + re.sub(r"[^A-Za-z0-9]+", "_", row["prompt_id"]).strip("_").lower()
            public.append({"id": task_id, "source_id": row["prompt_id"], "question": row["prompt"],
                           "family": row["label"], "difficulty": band, "cluster": cluster,
                           "operation": operation, "split": "candidate_holdout", "answer_language": "en",
                           "as_of": "2026-10-20T23:59:59+03:00"})
            private.append({"id": task_id, "source_id": row["prompt_id"], "reference_answer": row["response_reference"],
                            "judge_prompt_template": row["judge_prompt_template"],
                            "judge_system_prompt": row["judge_system_prompt"],
                            "gold_status": "upstream_reference_pending_independent_review", "upstream_revision": REV})
    for row in private:
        record = audit.get(row["id"])
        if record:
            row.update(gold_status=record["status"], numeric_checks=record.get("checks", []))
            if record.get("reviewed_reference_answer"):
                row["reference_answer"] = record["reviewed_reference_answer"]
            if record.get("method"):
                row["reference_method"] = record["method"]
            if record.get("sources"):
                row["reference_sources"] = record["sources"]
    if len({r["id"] for r in public}) != 50 or set(Counter(r["difficulty"] for r in public).values()) != {10}:
        raise ValueError("Expected 50 unique questions in five equal groups")
    write_jsonl(ROOT / "data/global50.questions.jsonl", public)
    write_jsonl(ROOT / "private/global50.gold.jsonl", private)


if __name__ == "__main__":
    main()
