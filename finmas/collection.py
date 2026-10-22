"""Public-question-only, deterministic evidence discovery for complex finance tasks."""
import re
from urllib.parse import urlsplit, urljoin, unquote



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
    # Prefer compact Q4/full-year results releases: these usually include a
    # year-over-year table and are more extractable than large annual reports.
    # Keep the same number of searches and existing tool budgets.
    queries = [f"{company} {year} {focus} годовые финансовые результаты 4 квартал PDF официальный"[:128]
               for company in companies for year in years]
    return queries[:max_searches]


def _priority(source):
    url = source.get("url", "")
    host = (urlsplit(url).hostname or "").lower()
    title = source.get("title", "").lower()
    primary = any(host == domain or host.endswith("." + domain)
                  for _, domains in COMPANIES.values() for domain in domains)
    subject = title + " " + url.lower()
    release = any(word in subject for word in ("financial_results", "financial-results",
                                               "финансовые результаты", "q4_", "q4-",
                                               "fy202", "результаты за"))
    filing = any(word in subject for word in
                 ("финансов", "financial", "annual", "годов", "отчет", "results", ".pdf"))
    pdf = urlsplit(url).path.lower().endswith(".pdf")
    # Official concise disclosures first, then annual filings and landing pages.
    return (int(primary), int(release and pdf), int(pdf), int(filing))


def _official_pdf_links(source):
    """Find literal PDF URLs in already retrieved official page text.

    Never invent destinations. Only follow URLs on the same official domain.
    """
    from html import unescape
    host = (urlsplit(source.get("url", "")).hostname or "").lower()
    if not any(host == d or host.endswith("." + d)
               for _, domains in COMPANIES.values() for d in domains):
        return []
    body = unescape(source.get("text", "") or "")
    candidates = re.findall(r'https?://[^\s<>"\']+?\.pdf(?:\?[^\s<>"\']*)?', body, flags=re.I)
    candidates += re.findall(r'(?:href|src)=["\']([^"\']+?\.pdf(?:\?[^"\']*)?)["\']', body, flags=re.I)
    links = []
    for value in candidates:
        url = urljoin(source["url"], value.rstrip(').,;'))
        target = (urlsplit(url).hostname or "").lower()
        if target == host and url not in links:
            links.append(url)
    return links[:6]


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
    attempted = []
    followed = []
    # Following a landing page immediately avoids exhausting the read budget
    # on low-value search results before inspecting its document links.
    for source in sorted(found.values(), key=_priority, reverse=True):
        used = tools.budget.snapshot()
        if used["read_calls"] >= tools.budget.limits.read_calls or used["tool_calls"] >= tools.budget.limits.tool_calls:
            break
        outcome = tools.execute("read", {"source": source["id"]}, actor)
        attempted.append(source["url"])
        if outcome.get("error"):
            continue
        for url in _official_pdf_links(outcome):
            if url in attempted or url in followed:
                continue
            used = tools.budget.snapshot()
            if used["read_calls"] >= tools.budget.limits.read_calls or used["tool_calls"] >= tools.budget.limits.tool_calls:
                break
            followed.append(url)
            tools.execute("read", {"source": url}, actor)
    return {"queries": queries, "discovered": len(found),
            "read_attempts": len(attempted) + len(followed),
            "followed_pdf_urls": followed}
