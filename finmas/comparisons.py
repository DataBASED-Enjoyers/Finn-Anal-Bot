"""Execute declared financial comparisons from date-checked source rows."""
from decimal import Decimal
import re

from .core import BudgetExceeded
from .tools import tool_schema


METRICS = {
    "liability_to_assets": ("fiscal year", "total assets", "total liabilities"),
    "quarterly_gross_margin": ("fiscal quarter", "revenue", "gross profit"),
}
PLAN_TOOL = "plan_financial_comparison"
PLAN_SCHEMA = tool_schema(
    PLAN_TOOL,
    "Schedule a check of two issuers' US GAAP series. The runtime reads sourced operands and computes the result. "
    "Declare it alongside issuer assignments if you delegate. List their task IDs as depends_on.",
    {"metric": {"type": "string", "enum": list(METRICS)},
     "issuers": {"type": "array", "items": {"type": "string"}, "minItems": 2, "maxItems": 2,
                 "description": "Company name and ticker in parentheses, e.g. Acme Industries (ACME). First issuer minus second for ratios."},
     "first_year": {"type": "integer"}, "last_year": {"type": "integer"},
     "depends_on": {"type": "array", "items": {"type": "string"}, "maxItems": 4}},
    ["metric", "issuers", "first_year", "last_year"],
)
PLAN_INSTRUCTION = (
    "For a two-issuer comparison of annual total liabilities/assets or quarterly GAAP gross-margin minima, "
    "call plan_financial_comparison for the requested years. Pass each known exchange ticker in parentheses after "
    "the name so the runtime can match a filing caption that uses either name or ticker. "
    "If delegating, declare it in the same batch as the independent issuer tasks and set depends_on to those IDs. "
    "Do not create extra jobs to perform these comparisons. Keep separate issuer assignments focused on primary statements."
)
MARKET_LOOKUP = (
    "For a question about a single trading session identified by an announcement, obtain the announcement date first. "
    "Request that session alone with start and end both equal to that date. If the snapshot has no row, search for "
    "the ticker, exact trading date and missing field (e.g. trading volume); use a published series when available."
)
CHECKED_WRITING = (
    "The harness will place the completed financial comparison from checked_calculations after your heading. "
    "Write the heading and brief interpretation. Leave all numeric outputs of that comparison to the supplied table. "
    "Support any additional factual claims with source IDs. Omit a chart or duplicate table for the checked comparison. "
    "For unresolved comparisons distinguish requested metrics from other periods/accounting bases."
)


def words(text):
    return set(re.findall(r"\b[^\W_]+\b", text.casefold())) - {"inc", "corp", "ltd", "the", "and", "company"}


def read_rows(source, metric):
    """Only declared US GAAP columns from observed primary extracts qualify."""
    if source.get("retrieval_level") not in {"curated_primary_facts", "structured_api"} or source["temporal_status"] != "within_cutoff":
        return {}
    period, denominator, numerator = METRICS[metric]
    rows = {}
    for excerpt in source.get("observed_excerpts") or [source["text"]]:
        lines = excerpt.splitlines()
        if not lines:
            continue
        header = lines[0].casefold()
        definition = header + " " + source["title"].casefold()
        if (not re.search(r"\bgaap\b", definition) or not re.search(r"\busd\b", header)
                or re.search(r"\b(?:non[- ]?gaap|ifrs|ttm|adjusted)\b", definition)):
            continue
        if not re.search(rf"\b{period}\s*,\s*{denominator}\s*,\s*{numerator}\b", header):
            continue
        period_pattern = r"\d{4}Q[1-4]" if period == "fiscal quarter" else r"\d{4}"
        for line in lines[1:]:
            match = re.fullmatch(rf"\s*({period_pattern})\s*,\s*(\d+)\s*,\s*(-?\d+)\s*", line)
            if not match or int(match[2]) == 0:
                continue
            key = match[1]
            row = {"period": key, "denominator": int(match[2]), "numerator": int(match[3]),
                   "source_id": source["id"], "source_sha256": source["text_sha256"],
                   "line": line.strip(), "columns": lines[0], "basis": "US GAAP", "unit": "USD"}
            if key in rows and (row["denominator"], row["numerator"]) != (rows[key]["denominator"], rows[key]["numerator"]):
                raise ValueError("Conflicting observations in " + source["id"] + " at " + key)
            rows[key] = row
    return rows


def series_for(sources, issuer, metric, periods):
    aliases = [words(part) for part in re.split(r"[()]", issuer) if words(part)]
    candidates = []
    for source in sources:
        title = words(source["title"])
        matched = max(len(alias & title) / len(alias) for alias in aliases)
        if matched < 0.5:
            continue
        rows = read_rows(source, metric)
        if rows:
            candidates.append((matched, rows))
    if not candidates:
        return {}
    best = max(score for score, _ in candidates)
    combined = {}
    for score, rows in candidates:
        if score != best:
            continue
        for period in periods & rows.keys():
            row = rows[period]
            previous = combined.get(period)
            if previous and (previous["denominator"], previous["numerator"]) != (row["denominator"], row["numerator"]):
                raise ValueError("Conflicting primary inputs for " + issuer + " at " + period)
            combined[period] = row
    return combined


def ratios(series):
    return {p: Decimal(row["numerator"]) * 100 / Decimal(row["denominator"]) for p, row in series.items()}


class FinancialComparisons:
    def __init__(self, tools, enabled=True):
        self.tools = tools
        self.enabled = enabled
        self.plans = []
        self.results = []
        self.retry_available = True

    def declare(self, arguments, actor, known_tasks=(), normalize=lambda value: value):
        journal = self.tools.journal
        with self.tools.lock:
            journal.event("tool_started", actor=actor, tool=PLAN_TOOL, arguments=arguments)
            try:
                self.tools.budget.take_tool(PLAN_TOOL)
                result = self._declare(arguments, known_tasks, normalize)
            except (ValueError, BudgetExceeded) as exc:
                result = {"error": "comparison_plan_rejected", "message": str(exc)}
            journal.event("tool_finished", actor=actor, tool=PLAN_TOOL, result=result)
        return result

    def _declare(self, arguments, known_tasks, normalize):
        if not isinstance(arguments, dict):
            raise ValueError("A comparison plan must be an object")
        metric, issuers = arguments.get("metric"), arguments.get("issuers")
        a, b = arguments.get("first_year"), arguments.get("last_year")
        deps = arguments.get("depends_on", [])
        if not isinstance(metric, str) or metric not in METRICS:
            raise ValueError("Unsupported metric")
        if not isinstance(issuers, list) or len(issuers) != 2 or any(
                not isinstance(name, str) or len(name) > 100 or not words(name)
                or not re.fullmatch(r"[\w& .()'’/-]+", name) for name in issuers):
            raise ValueError("Supply two issuer names")
        if words(issuers[0]) == words(issuers[1]):
            raise ValueError("Compare two distinct issuers")
        if type(a) is not int or type(b) is not int or not (1900 <= a <= b <= 2100 and b-a < 12):
            raise ValueError("Supply an inclusive window of at most twelve fiscal years")
        if not isinstance(deps, list) or len(deps) > 4 or any(not isinstance(dep, str) or not dep.strip() for dep in deps):
            raise ValueError("Invalid dependency list")
        dependencies = list(dict.fromkeys(normalize(dep) if dep not in known_tasks else dep for dep in deps))
        if set(dependencies) - set(known_tasks):
            raise ValueError("Dependencies must name existing or concurrently assigned issuer tasks")
        plan = {"metric": metric, "issuers": issuers, "first_year": a, "last_year": b,
                "depends_on": dependencies}
        if plan not in self.plans:
            if len(self.plans) >= 2:
                raise ValueError("At most two comparisons per episode")
            self.plans.append(plan)
            if len(self.plans) == 1 and self.enabled:
                reserved = self.tools.budget.hold_comparison_search()
                self.tools.journal.event("comparison_search_reserved", actor="calculator", reserved=reserved)
        return {"status": "queued", "plan": plan}

    def resolve(self, jobs=None):
        """Run the dependent operation after the last acquisition wave."""
        try:
            self._resolve_plans(jobs)
        finally:
            if self.plans and self.enabled:
                self.tools.budget.release_comparison_search()

    def _resolve_plans(self, jobs):
        by_id = jobs or {}
        for plan in self.plans:
            outcome = dict(plan)
            if not self.enabled:
                outcome.update(status="disabled")
            elif any(by_id.get(dep, {}).get("status") != "completed" for dep in plan["depends_on"]):
                outcome.update(status="blocked", reason="A declared issuer assignment did not finish")
            else:
                self.tools.journal.event("comparison_started", actor="calculator", plan=plan)
                try:
                    self.tools.budget.remaining_seconds()
                    outcome.update(self._compute(plan))
                except (ValueError, BudgetExceeded) as exc:
                    outcome.update(status="unresolved", reason=str(exc))
                self.tools.journal.event("comparison_finished", actor="calculator", result=outcome)
            self.results.append(outcome)
        if self.plans:
            self.tools.journal.write_json("financial_comparisons.json", self.results)

    def _series(self, plan, periods):
        with self.tools.lock:
            sources = [source.copy() for source in self.tools.sources.values()]
        return [series_for(sources, issuer, plan["metric"], periods) for issuer in plan["issuers"]]

    def _compute(self, plan):
        metric = plan["metric"]
        quarters = ("Q1", "Q2", "Q3", "Q4") if metric == "quarterly_gross_margin" else ("",)
        periods = [str(y) + q for y in range(plan["first_year"], plan["last_year"]+1) for q in quarters]
        series = self._series(plan, set(periods))
        missing = [i for i, s in enumerate(series) if len(s) != len(periods)]
        # One acquisition retry for one concrete missing issuer, with the same corpus and budgets.
        if missing and self.retry_available:
            self.retry_available = False
            issuer = plan["issuers"][missing[0]]
            period, denominator, numerator = METRICS[metric]
            query = f"{issuer} SEC US GAAP {period} {denominator} {numerator}"[:128]
            self.tools.journal.event("comparison_evidence_retry", actor="calculator", issuer=issuer, query=query)
            self.tools.execute("search", {"query": query}, "comparison_evidence")
            series = self._series(plan, set(periods))
        gaps = [dict(issuer=name, missing_periods=[p for p in periods if p not in s])
                for name, s in zip(plan["issuers"], series) if len(s) != len(periods)]
        if gaps:
            return {"status": "unresolved", "gaps": gaps}
        if any(series[0][p]["source_id"] == series[1][p]["source_id"] for p in periods):
            return {"status": "unresolved", "reason": "Both issuers matched the same reporting series"}
        left, right = map(ratios, series)
        def row(p):
            return {"period": p, "percent": [round(float(left[p]), 8), round(float(right[p]), 8)],
                    "gap_pp": round(float(left[p] - right[p]), 8), "operands": [s[p] for s in series]}
        if metric == "liability_to_assets":
            return {"status": "checked", "rows": [row(p) for p in periods]}
        left_low, right_low = min(left.values()), min(right.values())
        left_periods = [p for p in periods if left[p] == left_low]
        right_periods = [p for p in periods if right[p] == right_low]
        return {"status": "checked", "rows": [row(p) for p in periods],
                "first_minimum_periods": left_periods, "second_minimum_periods": right_periods}

    def visible(self):
        # Keep operands and coverage in the trace, and send only the result needed by the writer.
        return [{k: v for k, v in r.items() if k != "rows"} | {
            "rows": [{"period": row["period"], "percent": row["percent"], "gap_pp": row["gap_pp"],
                      "source_ids": [o["source_id"] for o in row["operands"]]} for row in r.get("rows", [])]
        } for r in self.results if r["status"] != "disabled"]


def render_comparisons(article, comparisons, language):
    """Place code-derived values with their citations in the user-facing article."""
    blocks = []
    ru = language == "ru"
    for result in comparisons:
        if result["status"] != "checked":
            continue
        left, right = [name.replace("|", "\\|") for name in result["issuers"]]
        rows = result["rows"]
        period_label = "Период" if ru else "Period"
        if result["metric"] == "liability_to_assets":
            caption = "Доля обязательств в активах по годам (US GAAP)" if ru else "Liabilities-to-assets ratio by fiscal year (US GAAP)"
            gap = "Разница, п. п." if ru else "Gap, percentage points"
            formula = "**Расчёт.** Обязательства / активы × 100. Разница считается как первая доля минус вторая." if ru else "**Calculation.** Total liabilities / total assets × 100. The gap is the first ratio minus the second."
            selected = rows
        else:
            caption = "Минимальная квартальная валовая маржа (US GAAP)" if ru else "Lowest quarterly gross margin (US GAAP)"
            gap = None
            p1, p2 = [", ".join(result[k]) for k in ("first_minimum_periods", "second_minimum_periods")]
            formula = (f"Валовая прибыль / выручка × 100 за отдельный квартал. Минимум {left} — {p1}. Минимум {right} — {p2}." if ru else
                       f"Gross profit / revenue × 100 for a single quarter. {left}'s low was {p1}. {right}'s low was {p2}.")
            formula += (" Рассмотрены кварталы с " if ru else " Coverage includes every fiscal quarter from ") + rows[0]["period"] + (" по " if ru else " through ") + rows[-1]["period"] + "."
            selected = [row for row in rows if row["period"] in result["first_minimum_periods"] + result["second_minimum_periods"]]
        header = [period_label, left, right] + ([gap] if gap else [])
        table = ["| " + " | ".join(header) + " |", "|" + "|".join(["---"] * len(header)) + "|"]
        for row in selected:
            values = [row["period"]] + [f"{v:.2f}% [{o['source_id']}]" for v, o in zip(row["percent"], row["operands"])]
            if gap:
                values.append(f"{row['gap_pp']:+.2f}")
            table.append("| " + " | ".join(values) + " |")
        blocks.append("\n".join([f"## {caption}", "", *table, "", formula]))
    if not blocks:
        return article
    result = "\n\n".join(blocks)
    heading, separator, body = article.strip().partition("\n")
    if separator and heading.startswith("# "):
        return heading + "\n\n" + result + "\n\n" + body.lstrip()
    title = "# Проверенное сравнение" if ru else "# Verified comparison"
    return title + "\n\n" + result + ("\n\n" + article.strip() if article.strip() else "")
