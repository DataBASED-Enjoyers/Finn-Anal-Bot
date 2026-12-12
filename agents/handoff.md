Return your result as one JSON object, without a code fence. Do not return a final
user-facing article (except draft_markdown for writer). Required shape:
{
  "summary": "Compact, useful findings in the requested language; cite [S1].",
  "findings": [
    {"claim": "One supported observation", "kind": "fact",
     "value": "optional exact value", "unit": "optional unit",
     "period": "date or period", "source_ids": ["S1"]}
  ],
  "missing_evidence": ["Specific unresolved input or claim"],
  "warnings": ["Conflicting definition, weak snippet, unknown date, etc."]
}
Finding kind is fact, calculation or interpretation. A calculation may also include
expression; an interpretation must cite the evidence it rests on. Keep at most 10
findings and about 180 words of summary. Use only registered source IDs, never URLs.
Do not repeat long source excerpts. Preserve numbers/units/periods and distinguish
absence of evidence from evidence of absence. Writer may add draft_markdown.
The runtime adds original source links and structural validation; it does not prove
that your claims are factually supported. Missing information is a valid result.
Put an unavailable value in missing_evidence, not in an uncited factual finding.
For a supported calculation preserve the actual inputs, expression, units and
source IDs. Distinguish a ratio (part / whole × 100), relative change
((current / previous − 1) × 100) and difference between two percentage values.
