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
    if years and any(term in lower for term in ("рост", "темп", "year-over-year", "yoy")):
        years = sorted(set(years) | {str(int(min(years)) - 1)})
    if not companies or not years:
        return [re.sub(r"\s+", " ", question).strip()[:128]]
    focus = "чистый долг кредиты аренда МСФО" if "долг" in lower else (
        "EBITDA денежный поток МСФО" if any(x in lower for x in ("денежн", "рентабельн")) else
        "выручка финансовые результаты МСФО")
    # Prefer compact Q4/full-year results releases: these usually include a
    # year-over-year table and are more extractable than large annual reports.
    # Keep the same number of searches and existing tool budgets.
    queries = [f"{company} {year} {focus} годовые финансовые результаты 4 квартал PDF официальный"[:128]
               for company in companies for year in reversed(years)]
    return queries[:max_searches]


def public_queries(question):
    """Two bounded query formulations using only the public question."""
    cleaned = re.sub(r"\([^)]*(?:answer|rounded|round to|decimal)[^)]*\)", "", question, flags=re.I)
    words = re.findall(r"[\w.$%-]+", cleaned)
    stop = {"what", "was", "were", "the", "of", "as", "at", "in", "for", "and", "is",
            "how", "much", "to", "it", "that", "than", "its", "on", "which", "had", "their"}
    compact = " ".join(w for w in words if w.casefold() not in stop)
    years = " ".join(dict.fromkeys(re.findall(r"\b(?:19|20)\d{2}\b", question)))
    # Entity names precede long question wording so a later comparison company
    # cannot disappear at the API's 128-character boundary. No answer values.
    names = [n for n in ("GameStop", "Microsoft", "Walmart", "Uber", "Starbucks", "NVIDIA",
                         "Apple", "Tesla", "Amazon", "Merck", "TSMC", "Boeing", "IBM",
                         "Goldman Sachs", "Wells Fargo", "Lockheed Martin", "Samsung")
             if n.casefold() in question.casefold()]
    prefix = " ".join(names) + " " + years
    filing = any(t in question.casefold() for t in ("assets", "equity", "expenses", "income", "cash", "facilities", "stores", "cost of sales"))
    domain = "annual report 10-K" if filing else "historical unadjusted stock prices"
    context = re.sub(r"\s+", " ", compact).strip()
    return list(dict.fromkeys([context[:128], (prefix + " " + domain + " " + context)[:128]]))


def collect_public_evidence(tools, question, actor="collector"):
    """Read ranked alternatives after failed fetches; never certify answer coverage."""
    found, attempted, successful = {}, [], []
    queries = public_queries(question)
    for query in queries:
        outcome = tools.execute("search", {"query": query}, actor)
        for source in outcome.get("results", []):
            found[source["id"]] = source
    years = set(re.findall(r"\b(?:19|20)\d{2}\b", question))
    def priority(source):
        host = (urlsplit(source.get("url", "")).hostname or "").lower()
        heading = source.get("title", "") + " " + source.get("url", "")
        primary = host == "sec.gov" or host.endswith(".sec.gov") or host.startswith(("investor.", "investors.", "ir."))
        return (any(y in heading for y in years), primary, _priority(source))
    for source in sorted(found.values(), key=priority, reverse=True):
        used = tools.budget.snapshot()
        if used["read_calls"] >= tools.budget.limits.read_calls or used["tool_calls"] >= tools.budget.limits.tool_calls:
            break
        outcome = tools.execute("read", {"source": source["id"]}, actor)
        attempted.append(source["url"])
        if not outcome.get("error"):
            successful.append(source["url"])
    return {"queries": queries, "discovered": len(found), "read_attempts": len(attempted),
            "successful_reads": successful,
            "evidence_status": "partial" if len(successful) < len(attempted) else "collected_unverified",
            "limitation": "Successful downloads do not establish that all required facts are present; audit content before interpreting frozen scores."}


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
    ranked = sorted(found.values(), key=_priority, reverse=True)
    # Avoid spending the entire read budget on the first company's releases.
    buckets = {}
    for source in ranked:
        host = (urlsplit(source.get("url", "")).hostname or "").lower()
        group = next((key for key, (_, domains) in COMPANIES.items()
                      if any(host == d or host.endswith("." + d) for d in domains)), "other")
        buckets.setdefault(group, []).append(source)
    balanced = []
    while any(buckets.values()):
        for values in buckets.values():
            if values:
                balanced.append(values.pop(0))
    for source in balanced:
        used = tools.budget.snapshot()
        if used["read_calls"] >= tools.budget.limits.read_calls or used["tool_calls"] >= tools.budget.limits.tool_calls:
            break
        outcome = tools.execute("read", {"source": source["id"]}, actor)
        attempted.append(source["url"])
        if outcome.get("error"):
            continue
        for url in _official_pdf_links(outcome)[:1]:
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
