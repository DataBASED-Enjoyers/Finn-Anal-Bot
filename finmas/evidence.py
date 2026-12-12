"""Bounded evidence views without silently privileging document prefixes."""
import json
import math
import re


def tool_calculations(tools, total_chars=6000):
    """Carry successful numerical tool results into a fresh writing request."""
    with tools.lock:
        records = list(tools.records)
    out, remaining = [], total_chars
    for record in records:
        result = record.get("result")
        if record.get("name") not in {"calculate", "cbr_data", "market_data"} or not result or result.get("error"):
            continue
        raw = json.dumps(result, ensure_ascii=False)
        excerpt = raw[:min(3000, remaining)]
        if not excerpt:
            break
        out.append({"tool": record["name"], "arguments": record["arguments"],
                    "result_json_excerpt": excerpt, "is_truncated": len(excerpt) < len(raw)})
        remaining -= len(excerpt)
    return out


def focused_excerpt(text, focus, limit):
    """Select literal contiguous windows; numbers and quotes are never rewritten."""
    if len(text) <= limit:
        return text
    terms = set(re.findall(r"[a-z][a-z0-9.-]+|\w{3,}", focus.casefold()))
    if not terms:
        return text[:limit]
    width = min(1800, limit)
    windows = [(start, text[start:start + width])
               for start in range(0, len(text), max(1, width - 300))]
    lowered = [body.casefold() for _, body in windows]
    frequency = {term: sum(term in body for body in lowered) for term in terms}
    weights = {term: 1 + math.log((len(windows) + 1) / (count + 1))
               for term, count in frequency.items()}
    ranked = sorted(range(len(windows)), key=lambda i: (
        -sum(weights[t] for t in terms if t in lowered[i]), i))
    if not any(t in lowered[ranked[0]] for t in terms):
        return text[:limit]
    selected, used = [], 0
    for index in ranked:
        start, body = windows[index]
        if not any(t in lowered[index] for t in terms):
            break
        if any(abs(start - previous) < width for previous, _ in selected):
            continue
        cost = len(body) + (5 if selected else 0)
        if used + cost > limit:
            continue
        selected.append((start, body))
        used += cost
        if limit - used < width:
            break
    # Original order keeps financial tables and chronology understandable.
    return "\n\n…\n\n".join(body for _, body in sorted(selected))[:limit]


def evidence_view(sources, focus, total_chars=24000, per_source_chars=4000,
                  preferred_ids=(), observed_only=False):
    """Give every nonempty source a fair floor, then prioritize cited primary data.

    The full documents remain in sources.json/the corpus. This view is only a
    prompt budget. observed_only prevents the judge from seeing unseen pages.
    """
    preferred_ids = set(preferred_ids)
    entries = []
    for source in sources:
        item = source.copy()
        observations = list(dict.fromkeys(source.get("observed_excerpts", [])))
        # Newest focused reads must not disappear behind an earlier page prefix.
        if observations:
            body = "\n\n".join(reversed(observations))
        elif source.get("model_text"):
            body = source["model_text"]
        else:
            body = source.get("text", "")
            # Legacy search-only records do not prove that a full filing was read.
            if observed_only and source.get("retrieval_level") != "structured_api":
                body = body[:1600]
        item.pop("model_text", None)
        item.pop("observed_excerpts", None)
        item.pop("search_summary", None)
        entries.append((item, body))
    nonempty = [i for i, (_, body) in enumerate(entries) if body]
    allocations = [0] * len(entries)
    floor = min(800, total_chars // max(1, len(nonempty)))
    for i in nonempty:
        allocations[i] = min(len(entries[i][1]), floor, per_source_chars)
    remaining = total_chars - sum(allocations)
    strengths = {"structured_api": 5, "full_page": 4, "extracted_pdf": 4,
                 "official_search_excerpt": 2, "search_summary": 1}
    priority = sorted(nonempty, key=lambda i: (
        entries[i][0].get("id") not in preferred_ids,
        -strengths.get(entries[i][0].get("retrieval_level"), 0), i))
    for i in priority:
        extra = min(remaining, max(0, min(per_source_chars, len(entries[i][1])) - allocations[i]))
        allocations[i] += extra
        remaining -= extra
    result = []
    for (item, body), allocation in zip(entries, allocations):
        item["text"] = focused_excerpt(body, focus, allocation) if allocation else ""
        item["text_is_truncated"] = bool(item.get("text_is_truncated")) or len(item["text"]) < len(body)
        item["evidence_view"] = "observed_focus_v1"
        result.append(item)
    return result
