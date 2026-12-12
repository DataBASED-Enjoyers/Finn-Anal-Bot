#!/usr/bin/env python3
"""Prepare a small, pinned FinSearchComp pilot without passing gold to solvers."""
import hashlib
import json
from pathlib import Path
import re
import urllib.request

ROOT = Path(__file__).resolve().parents[1]
REV = "55b6393fcf3c8f749ba5a69a70b20d4ef6f67caf"
EXPECTED_SHA256 = "6437a6dae907ec81002bd817dafc26c3e46e6b6edfde700f22645b1e2aa208c4"
SOURCE_URL = f"https://raw.githubusercontent.com/randomtutu/FinSearchComp/{REV}/data/finsearchcomp_data.json"
GLOBAL_SHA256 = '74d0bf72a9a2b0854c65dc2130adafccacd697624feb1fe1962d4b845584f52a'
SEED = "finmas-pilot-2026-10-21"
COMPANIES = re.compile(
    r"\b(Microsoft|Walmart|Uber|GameStop|Apple|AAPL|MSFT|Amazon|AMZN|NVIDIA|NVDA|"
    r"Meta|Tesla|TSLA|Starbucks|Alphabet|Boeing|Coca-Cola|Netflix|Goldman|IBM|TSMC|Merck)\b",
    re.I,
)
EXCLUDED_T3 = re.compile(
    r"among all|all Nasdaq|filter companies|most recent|latest|highest|lowest|maximum", re.I
)


def write_jsonl(path, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(x, ensure_ascii=False) + "\n" for x in rows), encoding="utf-8")


def main():
    original = ROOT / "third_party/finsearchcomp/finsearchcomp_data.json"
    original.parent.mkdir(parents=True, exist_ok=True)
    if not original.exists():
        with urllib.request.urlopen(SOURCE_URL, timeout=60) as response:
            upstream = response.read()
        if hashlib.sha256(upstream).hexdigest() != EXPECTED_SHA256:
            raise SystemExit("Upstream source hash mismatch")
        # Never persist the Greater China part in the project.
        rows = json.loads(upstream)
        rows = [row for row in rows if row["label"].endswith("(Global)")]
        original.write_text(json.dumps(rows, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    raw = original.read_bytes()
    digest = hashlib.sha256(raw).hexdigest()
    if digest == EXPECTED_SHA256:  # migrate an older FinMAS release in place
        rows = [row for row in json.loads(raw) if row["label"].endswith("(Global)")]
        original.write_text(json.dumps(rows, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        raw = original.read_bytes()
        digest = hashlib.sha256(raw).hexdigest()
    if digest != GLOBAL_SHA256:
        raise SystemExit(f"Global source hash mismatch: expected {GLOBAL_SHA256}, received {digest}")
    rows = json.loads(raw)
    if len(rows) != 337 or any(not row["label"].endswith("(Global)") for row in rows):
        raise SystemExit("Expected exactly 337 Global rows and no Greater China rows")

    test, dev, eligibility = [], [], {}
    for label, n in [
        ("Simple_Historical_Lookup(Global)", 8),
        ("Complex_Historical_Investigation(Global)", 4),
    ]:
        candidates = [
            x for x in rows
            if x["label"] == label and COMPANIES.search(x["prompt"])
        ]
        if label.startswith("Complex"):
            candidates = [
                x for x in candidates
                if len(x["prompt"]) <= 450 and not EXCLUDED_T3.search(x["prompt"])
            ]
        candidates.sort(key=lambda x: hashlib.sha256((SEED + "|" + x["prompt_id"]).encode()).hexdigest())
        if len(candidates) < n + 2:
            raise SystemExit(f"Not enough eligible examples for {label}")
        eligibility[label] = len(candidates)
        test.extend(candidates[:n])
        dev.extend(candidates[n:n + 2])

    for split, selected, prefix in [("test", test, "fsc12"), ("dev", dev, "fsc_dev4")]:
        public, gold = [], []
        for x in selected:
            task_id = "fsc_" + re.sub(r"[^A-Za-z0-9]+", "_", x["prompt_id"]).strip("_").lower()
            public.append({
                "id": task_id, "source_id": x["prompt_id"], "family": x["label"],
                "question": x["prompt"], "as_of": "2026-10-20T23:59:59+03:00",
                "split": split, "answer_language": "en",
            })
            gold.append({
                "id": task_id, "source_id": x["prompt_id"],
                "reference_answer": x.get("response_reference"),
                "judge_prompt_template": x.get("judge_prompt_template"),
                "judge_system_prompt": x.get("judge_system_prompt"),
                "gold_status": "upstream_reference_not_independently_reaudited",
            })
        audit_path = ROOT / "private/legacy16.audit.json"
        if audit_path.exists():
            audited = json.loads(audit_path.read_text(encoding="utf-8"))["cases"]
            for item in gold:
                case = audited.get(item["source_id"].rsplit("_", 1)[1])
                if case:
                    item.update(gold_status=case["status"], numeric_checks=case["numeric_checks"],
                                reference_method=case["formula_or_locator"])
        write_jsonl(ROOT / f"data/{prefix}.questions.jsonl", public)
        write_jsonl(ROOT / f"private/{prefix}.gold.jsonl", gold)

    manifest = {
        "dataset": "FinSearchComp", "revision": REV, "source_url": SOURCE_URL,
        "license": "CC-BY-4.0", "source_sha256": digest, "source_bytes": len(raw),
        "source_rows": len(rows), "source_scope": "Global only",
        "upstream_sha256": EXPECTED_SHA256, "upstream_rows": 635, "excluded_greater_china_rows": 298,
        "seed": SEED, "eligible_counts": eligibility,
        "rules": {
            "T2": "Global; company whitelist regex; sort by sha256(seed|prompt_id); take 8 test + next 2 dev",
            "T3": "Global; same company regex; len(prompt)<=450; exclude regex; same sort; 4 test + next 2 dev",
            "company_regex": COMPANIES.pattern, "exclude_t3_regex": EXCLUDED_T3.pattern,
        },
        "test_ids": [x["prompt_id"] for x in test],
        "dev_ids": [x["prompt_id"] for x in dev],
        "limits": "Thematic pilot only. T1 excluded. No whole-benchmark or leaderboard claim.",
        "solver_contract": "Only public questions and permitted evidence tools. Never read private/ or upstream JSON.",
        "corpus_status": "not_yet_prepared",
    }
    (ROOT / "data/finsearchcomp_manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    print(f"Prepared {len(test)} test and {len(dev)} dev tasks; {len(rows)} source rows; SHA-256 verified.")


if __name__ == "__main__":
    main()
