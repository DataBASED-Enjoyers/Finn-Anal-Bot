# Evidence-linked visual report blocks

The final answer is a complete Markdown article. An optional
```finmas-report``` fenced JSON block after the opening paragraph can illustrate
a small supported comparison, series or calculation. Use a cited Markdown table
for a reconciliation or any calculation whose inputs and results exceed 12 metrics.
Put essential figures and explanations in the article. An optional visual must not
be the only place that contains them. This contract applies to Workflow, Single and MAS.

Shape (replace descriptions with real values; never copy example numbers):
```json
{
  "version": 1,
  "hero": "gap",
  "cards": ["company_a", "company_b"],
  "metrics": [
    {"id": "company_a", "label": "Company A revenue growth", "value": 18,
     "unit": "%", "period": "FY2025", "digits": 1, "source_ids": ["S1"],
     "note": "Specify the financial definition and a useful qualification."},
    {"id": "company_b", "label": "Company B revenue growth", "value": 14,
     "unit": "%", "period": "FY2025", "digits": 1, "source_ids": ["S2"]},
    {"id": "gap", "label": "Difference in revenue growth",
     "expression": "company_a - company_b", "unit": "pp", "period": "FY2025",
     "digits": 1, "note": "A difference in rates, not relative percent growth."}
  ],
  "charts": [{"type": "bar", "title": "Comparable annual revenue growth",
     "metric_ids": ["company_a", "company_b"], "note": "Why this comparison matters."}],
  "comparisons": [{"title": "Revenue growth comparison", "kind": "growth",
     "subject_id": "company_a", "baseline_id": "company_b",
     "subject": "Company A", "baseline": "Company B", "criterion": "higher",
     "note": "A scoped comparison of growth rates, not a ranking of the businesses."}]
}
```

Rules:
- Each observed metric needs a finite JSON number, unit, exact period and registered
  source_ids. Its label and note use the requested answer language. Keep numbers in
  their source units, or express conversion as a derived metric. digits is 0–6.
- Derived metrics use expression with metric IDs and arithmetic + - * / ** only.
  They do NOT need value or source_ids: Python computes the result and inherits
  citations. Name the resulting unit accurately. Include actual input metrics in
  the block, even if they are not cards. Dependencies may refer to derived metrics.
- At most 12 metrics, 4 charts and 4 cards. Choose ONE meaningful hero or omit it.
  A missing important figure stays missing. Never create a zero for unavailable data.
- bar compares metric_ids with IDENTICAL units, definitions and periods. The renderer
  uses a shared zero baseline, including negative values. Different definitions or
  periods belong in explanatory text, not a misleading comparable bar chart.
- share uses part_id and total_id instead of metric_ids. Both are same unit/period;
  0 <= part <= total, total > 0. The program renders a part/remaining horizontal bar
  and calculates its percentage. Explain published rounding or a non-additive basis.
- line uses metric_ids of ONE indicator, same unit and unique ascending ISO dates
  in period (YYYY-MM-DD). Only observed points; do not invent intermediate values.
- Charts reference metric IDs rather than retyping values. Each has title and a
  short optional note explaining interpretation or a material comparability issue.
- The application renders a calculation sequence for derived metrics automatically.
  Do not duplicate its whole ledger or all its numbers in a second Markdown table.
- When the user asks to compare companies, include up to 3 comparisons of genuinely
  comparable metrics, with subject_id, baseline_id, human entity names subject and
  baseline, title, kind and a useful note. They appear FIRST, alongside their
  interpretation, arithmetic and color key. Omit a redundant hero showing the same gap.
  The runtime computes subject minus baseline and the relative difference to baseline;
  never hardcode these calculated percentages in the block. Input units and periods
  must match. kind is growth for growth rates in %, rate for other rates in %, or
  value for levels. A rate difference is in percentage points, not percent.
- criterion higher/lower sets green for an advantage and amber for a disadvantage
  ONLY by the explicitly scoped criterion (e.g. faster revenue growth or lower costs).
  Default none is neutral. Do not infer a general investment/business rating from it.
  If the basis, definitions or perimeters are incompatible, do not create a comparison;
  explain the limitation instead. Relative comparisons with nonpositive baseline or
  a sign change are withheld, while the absolute difference remains visible.
- State the direct comparative conclusion in the opening paragraph. For growth,
  distinguish percent growth versus the previous period, a percentage-point gap
  between two growth rates, and their relative percent difference. Never present
  the relative difference between growth rates as a difference in revenue size.
- For one sourced lookup, one card may suffice. For a simple calculation, show inputs
  and a derived hero; omit charts unless they add understanding. For qualitative news,
  ownership or false-premise correction with no useful comparable figures, OMIT the
  block and write a good short article. No fake confidence, ratings or decorative data.
- Unknown publication dates remain unknown. Structural checks and arithmetic do not
  prove source support. Preserve substantive limitations in the article.

Follow the block with interpretation, evidence chronology and limitations only when
useful. Explain the relevant change, comparison or turning point using its cited inputs.
Keep the whole final answer within the output budget; prefer fewer supported
metrics over a large unfinished block. Never append a fabricated bibliography.
Numerical contract: a formula producing a percentage must multiply a ratio by
100: (current / previous - 1) * 100. Percentage-point gaps subtract these
percentage-valued metrics directly. Never label a raw 0.188 ratio as 0.188%.
The narrative, headline, comparison and chart must use the same calculated values.
For multi-year growth collect the preceding base year as well. Missing inputs
must remain missing; do not infer them from rounded published growth rates.

