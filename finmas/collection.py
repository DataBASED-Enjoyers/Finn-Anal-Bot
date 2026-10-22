"""Public-question-only, deterministic evidence discovery for complex finance tasks."""
import re
from urllib.parse import urlsplit

from .pipeline import fixed_retrieval


COMPANIES = {
    "x5": ("X5", ("x5.ru",)),
    "магнит": ("Магнит", ("magnit.com", "magnit.ru")),
}


def research_queries(question, max_searches=6):
    """Select targeted queries from entities and dates present in the public question.

    Does not use task IDs, answer keys, or reference documents.
    """
    lower = question.lower()
    companies = [label for key, (label, _) in COMPANIES.items() if key in lower]
    years = sorted(set(re.findall(r"\b20\d{2}\b", question)))
    years = [year for year in years if 2000 <= int(year) <= 2030]
    # Explicit ranges such as 2023–2025 are expanded; no future cutoff changes.
    ranges = re.findall(r"\b(20\d{2})\s*[–—-]\s*(20\d{2})\b", question)
    for start, end in ranges:
        if 0 <= int(end) - int(start) <= 5:
            years = sorted(set(years) | {str(y) for y in range(int(start), int(end) + 1)})
    if not companies or not years:
        return [re.sub(r"\s+", " ", question).strip()[:128]]
    focus = "чистый долг кредиты аренда МСФО" if "долг" in lower else (
        "EBITDA денежный поток МСФО" if any(x in lower for x in ("денежн", "рентабельн")) else
        "выручка финансовые результаты МСФО")
    queries = [f"{company} {year} {focus} годовой отчет официальный PDF"[:128]
               for company in companies for year in years]
    return queries[:max_searches]


def _priority(source):
    url = source.get("url", "")
    host = (urlsplit(url).hostname or "").lower()
    title = source.get("title", "").lower()
    primary = any(host == domain or host.endswith("." + domain)
                  for _, domains in COMPANIES.values() for domain in domains)
    filing = any(word in title or word in url.lower() for word in
                 ("финансов", "financial", "annual", "годов", "отчет", "results", ".pdf"))
    return (int(primary), int(filing), int(url.lower().endswith(".pdf")))


def collect_complex_evidence(tools, question, actor="collector"):
    """Search multiple public subquestions, then read high-priority unique sources.

    All reads pass through normal time-policy, budget, and provenance checks.
    Failed searches and reads are retained by Tools.execute.
    """
    queries = research_queries(question)
    found = {}
    for query in queries:
        result = tools.execute("search", {"query": query}, actor)
        for source in result.get("results", []):
            found[source["id"]] = source
    for source in sorted(found.values(), key=_priority, reverse=True):
        used = tools.budget.snapshot()
        if used["read_calls"] >= tools.budget.limits.read_calls or used["tool_calls"] >= tools.budget.limits.tool_calls:
            break
        tools.execute("read", {"source": source["id"]}, actor)
    return {"queries": queries, "discovered": len(found), "read_attempts": min(len(found), tools.budget.limits.read_calls)}
