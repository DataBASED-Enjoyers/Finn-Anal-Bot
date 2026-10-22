# Challenge4: experimental extension (separate from RF12 and FinSearchComp)

Four increasingly complex Russian financial investigations, IDs `C01`–`C04`.
The questions use the same 2026-10-20 cutoff and compare primary filings; they must not be described as questions from FinSearchComp or counted among the original 12 RF12 tasks.

**Reference-answer limitation:** `private/challenge4.gold.jsonl` has provisional task-specific scoring instructions but **no independently verified numerical reference targets**. The resulting score is a structured LLM-judge assessment, NOT proof of independently verified correctness. Before claiming benchmark accuracy, independently audit original filings, record the exact source sections, comparable definitions, dated values, formulas, expected figures with tolerances, and critical errors per task, then freeze golds before experiments. Do not tune agents on test answers.

## Score

The judge must return one grade per criterion, an explanation and evidence IDs. The Python aggregator calculates `sum(weight * grade / 4)` on a 0–100 scale. The passing threshold is 75, subject to a critical-error gate (any critical error, `task_correct=false`, or citation score below 3 means fail). Individual criterion weights: primary sources 20; calculations 25; comparability 20; synthesis 20; uncertainty 15. A failed/incomplete solver execution fails regardless of judge scores. Existing RF12/FSC grades are unchanged; challenge grades use `challenge_criteria_v1`.

## Execution (paid API; start small)

```bash
uv run python -m unittest discover -s tests -q
uv run python main.py prepare --dataset challenge --ids C01 --out corpora/challenge_c01_dev.json
uv run python main.py bench --dataset challenge --ids C01 --corpus corpora/challenge_c01_dev.json --modes workflow single coordinated --repeats 1 --seed 42 --evaluate
```

Preparation uses a common first-pass retrieval corpus; inspect it for relevant, full primary filings before trusting any scores. Only after quality checks should you prepare `C01 C02 C03 C04` together to a new frozen corpus. Never use the RF12 fixed corpus for these questions without collecting evidence for their IDs.

The DeepSeek judge emits criterion notes, not authoritative fact checks; rerating by a second evaluator and manual audits are recommended, especially for conclusions involving IFRS 16 and non-equivalent EBITDA definitions.
