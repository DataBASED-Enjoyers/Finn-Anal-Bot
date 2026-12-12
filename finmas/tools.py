"""The same tools for workflow, a single agent and every MAS role."""
from __future__ import annotations
import ast
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo
from uuid import uuid4
import hashlib
from html import unescape
import json
from io import BytesIO
import math
from pathlib import Path
import re
import threading
from urllib.parse import urlencode, urlsplit, urldefrag, unquote
from time import perf_counter
import xml.etree.ElementTree as ET

from .core import BudgetExceeded, ProviderError, trace_span, utc_now
from .net import safe_url
from .timepolicy import TimePolicy
from .evidence import focused_excerpt
from .market_analysis import equity_return, scan_coinbase


def tool_schema(name, description, properties, required):
    return {"type": "function", "function": {"name": name, "description": description,
        "parameters": {"type": "object", "properties": properties, "required": required, "additionalProperties": False}}}


TEXT = {"type": "string"}
PROVENANCE = ("summary_method", "raw_sha256", "raw_bytes", "date_limit", "direct_access_status", "date_provenance_url")
SOURCE_STRENGTH = {"search_summary": 1, "official_search_excerpt": 2,
                   "snapshot": 2, "curated_primary_facts": 3,
                   "full_page": 4, "extracted_pdf": 4, "structured_api": 5}
SCHEMAS = [
    tool_schema("search", "Search public evidence. Query <=128 characters. Prefer primary sources and explicit dates.",
                {"query": TEXT}, ["query"]),
    tool_schema("read", "Read a search source by S-ID, or an HTTP(S) URL. A search snippet alone is not the full page.",
                {"source": TEXT, "focus": TEXT, "page": {"type": "integer", "minimum": 1}}, ["source"]),
    tool_schema("market_data", "MOEX or US equity daily prices. Explicitly set market=us_shares for US tickers (Yahoo Finance, USD, split-adjusted close excluding dividends). Window up to 31 days.",
                {"symbol": TEXT, "start": TEXT, "end": TEXT, "market": {"type": "string", "enum": ["shares", "index", "bonds", "us_shares"]}, "board": TEXT,
                 "interval": {"type":"string","enum":["1d","1h"],"description":"For Ozon, use MOEX symbol OZON with interval=1h in the available historical archive."},
                 "level_test": {"type":"object","description":"For 1h, first daily approach from above. Previous close uses the immediately preceding bar of the full series. Set session=moex_main for an explicit MOEX main session (основная сессия); weekday_extended is the default for the 07:00–23:00 rule.",
                                "properties":{"lower":{"type":"number"},"upper":{"type":"number"},"rebound_pct":{"type":"number","description":"Percent above upper, e.g. 1 for 1%"},"next_hours":{"type":"integer"},
                                              "session":{"type":"string","enum":["moex_main","weekday_extended"],"description":"moex_main uses full hourly bars starting 10:00–18:00 MSK in July–August 2026 for both touches and their outcomes."}},
                                "required":["lower","upper","rebound_pct"],"additionalProperties":False}},
                ["symbol", "start", "end"]),
    tool_schema("cbr_data", "Official CBR FX rates or key rate for one ISO date. FX includes nominal and RUB per currency unit.",
                {"date": TEXT, "kind": {"type": "string", "enum": ["fx", "key_rate"]}, "currency": TEXT}, ["date", "kind"]),
    tool_schema("calculate", "Calculate a numerical expression using + - * / ** and parentheses; no Python execution.",
                {"expression": TEXT}, ["expression"]),
    tool_schema("price_streaks", "Scan the full Coinbase spot daily UTC close series for consecutive increases. "
                "Use the day before the first increase for percentage gain; the threshold is strict and overlapping windows count.",
                {"symbol": TEXT, "start": TEXT, "end": TEXT, "up_days": {"type": "integer", "minimum": 1, "maximum": 90},
                 "min_gain_pct": {"type": "number", "minimum": 0}}, ["symbol", "start", "end", "up_days", "min_gain_pct"]),
    tool_schema("holding_period_return", "Calculate price and cash total returns from verified, unadjusted regular MOEX closes. "
                "Enter and exit at the exact session closes. Total requires complete verified cash-dividend coverage in the archive.",
                {"symbol": TEXT, "start": TEXT, "end": TEXT, "board": {"type": "string", "enum": ["TQBR"]},
                 "session": {"type":"string", "enum":["REGULAR"]}}, ["symbol", "start", "end"]),
]


def benchmark_artifact(url, title="", text=""):
    """Keep public benchmark copies and their answer payloads out of solver evidence."""
    name = re.sub(r"[^a-z0-9]", "", unquote(url + " " + title).casefold())
    return ("finsearchcomp" in name or
            ("prompt_id" in text and ("judge_prompt_template" in text or "response_reference" in text)))


def calculate(expression):
    if not isinstance(expression, str) or len(expression) > 200:
        raise ValueError("Expression must have at most 200 characters")
    tree = ast.parse(expression, mode="eval")
    if len(list(ast.walk(tree))) > 60:
        raise ValueError("Expression is too complex")
    def visit(node):
        if isinstance(node, ast.Constant) and type(node.value) in {int, float}:
            value = node.value
        elif isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.UAdd, ast.USub)):
            value = visit(node.operand) * (-1 if isinstance(node.op, ast.USub) else 1)
        elif isinstance(node, ast.BinOp):
            left, right = visit(node.left), visit(node.right)
            if isinstance(node.op, ast.Add):
                value = left + right
            elif isinstance(node.op, ast.Sub):
                value = left - right
            elif isinstance(node.op, ast.Mult):
                value = left * right
            elif isinstance(node.op, ast.Div):
                value = left / right
            elif isinstance(node.op, ast.Pow) and abs(right) <= 12 and abs(left) <= 1e12:
                value = left ** right
            else:
                raise ValueError("Unsupported operator")
        else:
            raise ValueError("Only numeric arithmetic is supported")
        if type(value) not in {int, float} or not math.isfinite(value) or abs(value) > 1e30:
            raise ValueError("Numerical result is outside the supported range")
        return value
    return {"expression": expression, "result": visit(tree.body)}


class Tools:
    def __init__(self, client, corpus=None, as_of=None):
        self.client, self.budget, self.journal = client, client.budget, client.journal
        self.lock = threading.RLock()
        self.sources = {}
        self.url_ids = {}
        self.records = []
        self.read_cache = {}
        self.errors = []
        self.time_policy = TimePolicy(as_of)
        self.corpus = None
        self.corpus_sha256 = None
        if corpus:
            raw = Path(corpus).read_bytes()
            self.corpus_sha256 = hashlib.sha256(raw).hexdigest()
            self.corpus = json.loads(raw)
            if self.corpus.get("schema") != 1 or not isinstance(self.corpus.get("documents"), list):
                raise ValueError("Unsupported corpus schema")
            scope = self.corpus.get("task_index", {}).get(getattr(client.journal, "meta", {}).get("task_id"))
            if scope is not None:
                documents = self.corpus["documents"]
                if "document_indices" in scope:
                    self.corpus["documents"] = [documents[i] for i in scope["document_indices"]]
                else:
                    allowed_urls = set(scope["urls"])
                    self.corpus["documents"] = [d for d in documents if d["url"] in allowed_urls]
                records = self.corpus.get("structured_records", [])
                self.corpus["structured_records"] = [records[i] for i in scope.get("structured_indices", [])]

    def register(self, url, title="", text="", **metadata):
        safe_url(url)
        if benchmark_artifact(url, title, text):
            self.journal.event("source_excluded", url=url, reason="benchmark_artifact")
            raise ValueError("benchmark_artifact: answer datasets are outside the evidence corpus")
        discovered_url, url = url, urldefrag(url)[0]
        with self.lock:
            source_id = self.url_ids.get(url)
            if source_id is None:
                source_id = "S" + str(len(self.sources) + 1)
                self.url_ids[url] = source_id
                self.sources[source_id] = {"id": source_id, "url": url, "title": title or url, "text": ""}
            source = self.sources[source_id]
            old_level = source.get("retrieval_level", "")
            strength = SOURCE_STRENGTH.get(metadata.get("retrieval_level", old_level), 0)
            old_strength = SOURCE_STRENGTH.get(old_level, 0)
            replaces_text = bool(text) and (strength > old_strength or strength == old_strength and (strength >= 4 or len(text) >= len(source["text"])))
            if replaces_text:
                if old_level == "search_summary" and strength > old_strength:
                    source["search_summary"] = source["text"]
                source.update(text=text, title=title or source["title"])
            elif strength < old_strength:
                metadata.pop("retrieval_level", None)
                for key in PROVENANCE:
                    metadata.pop(key, None)
            if discovered_url != url:
                source.setdefault("discovered_url", discovered_url)
            source.update({key: value for key, value in metadata.items() if value is not None})
            source.update(self.time_policy.assess(source))
            source["text_sha256"] = hashlib.sha256(source["text"].encode()).hexdigest()
            self.journal.write_json("sources.json", list(self.sources.values()))
            return source_id

    def execute(self, name, arguments, actor="single"):
        with trace_span(tool_span_id=uuid4().hex):
            return self._execute(name, arguments, actor)

    def _execute(self, name, arguments, actor):
        started = perf_counter()
        self.journal.event("tool_started", actor=actor, tool=name, arguments=arguments)
        try:
            if name not in {x["function"]["name"] for x in SCHEMAS}:
                raise ValueError("Unknown tool: " + str(name))
            if not isinstance(arguments, dict):
                raise ValueError("Tool arguments must be an object")
            self.budget.take_tool(name, comparison_search=name == "search" and actor == "comparison_evidence")
            result = getattr(self, name)(**arguments, _actor=actor)
        except Exception as error:
            result = {"error": getattr(error, "state", "budget_exceeded" if isinstance(error, BudgetExceeded) else type(error).__name__),
                      "message": self.client.settings.redact(error)}
            with self.lock:
                self.errors.append({"actor": actor, "tool": name, **result})
        with self.lock:
            self.records.append({"name": name, "arguments": arguments, "result": result, "actor": actor})
        self.journal.event("tool_finished", actor=actor, tool=name, result=result,
                           elapsed_seconds=perf_counter() - started, budget=self.budget.snapshot())
        self.journal.write_json("live_metrics.json", self.client.metrics())
        return result

    def _compact(self, source_id):
        with self.lock:
            source = self.sources[source_id].copy()
        source["text"] = source.get("model_text", source["text"])[:self.budget.limits.tool_text_chars]
        source.pop("model_text", None)
        source.pop("observed_excerpts", None)
        source.pop("search_summary", None)
        source["text_is_truncated"] = len(self.sources[source_id]["text"]) > len(source["text"])
        source.update(self.time_policy.assess(source))
        return source

    def search(self, query, _actor="tools"):
        if not isinstance(query, str) or not query.strip() or len(query) > 128:
            raise ValueError("Search query must be 1..128 characters")
        if self.corpus is not None:
            # Rank short, specific evidence higher than long pages repeating generic
            # query words. IDF reduces the influence of terms common to the corpus.
            from collections import Counter
            documents = self.corpus["documents"]
            documents = [d for d in documents if not benchmark_artifact(d["url"], d.get("title", ""), d.get("text", ""))]
            terms = set(re.findall(r"[a-z][a-z0-9.-]+|\w{3,}", query.casefold()))
            def tokens(value):
                return set(re.findall(r"[a-z][a-z0-9.-]+|\w{3,}", value.casefold()))
            frequency = Counter()
            for document in documents:
                frequency.update(tokens(document.get("title", "") + " " + document.get("url", "") + " " + document.get("text", "")) & terms)
            scored = []
            for document in documents:
                title = tokens(document.get("title", "") + " " + document.get("url", ""))
                body = (document.get("text") or "").casefold()
                body_tokens = tokens(body)
                matches = terms & (title | body_tokens)
                if not matches:
                    continue
                score = sum((1 + math.log((len(documents) + 1) / (frequency[t] + 1))) *
                            (6 if t in title else 1) for t in matches)
                # Prefer query coverage over repeated incidental mentions.
                score += 3 * len(matches) / max(len(terms), 1)
                scored.append((score, document))
            documents = [item[1] for item in sorted(scored, key=lambda x: (-x[0], x[1]["url"]))]
        else:
            if not self.client.settings.web_api_key or not self.client.settings.web_base_url:
                raise ValueError("Web API key/endpoint missing; set web in config.yaml and .env")
            data = self.client.request(self.client.settings.web_base_url + "/v1/tools/search",
                {"query": self.time_policy.query(query), "count": 5, "need_content": False}, self.client.settings.web_api_key, "search", _actor)
            if not isinstance(data.get("results"), list):
                raise ProviderError("invalid_payload", "Search response has no results list")
            documents = [{"url": row["url"], "title": row.get("title") or row["url"],
                          "text": row.get("summary") or row.get("snippet") or "", "date": row.get("date"),
                          "retrieval_level": "search_summary"} for row in data["results"]]
        results = []
        excluded = 0
        for document in documents:
            if self.time_policy.assess(document)["temporal_status"] == "after_cutoff":
                excluded += 1
                self.journal.event("source_excluded", actor=_actor, url=document.get("url"), reason="after_cutoff")
                continue
            if len(results) >= 5:
                continue
            try:
                source_id = self.register(document["url"], document["title"], document.get("text", ""),
                    date=document.get("date"), retrieval_level=document.get("retrieval_level", "snapshot"),
                    retrieved_at=document.get("retrieved_at", utc_now()),
                    published_at=document.get("published_at"), observation_end=document.get("observation_end"),
                    **{k: document[k] for k in PROVENANCE if k in document})
            except (ValueError, KeyError):
                continue
            compact = self._compact(source_id)
            if self.corpus is not None:
                compact["text"] = focused_excerpt(document.get("text", ""), query, 1600)
            compact["text"] = compact["text"][:1600]
            with self.lock:
                seen = self.sources[source_id].setdefault("observed_excerpts", [])
                if compact["text"] and compact["text"] not in seen:
                    seen.append(compact["text"])
            results.append(compact)
        self.journal.write_json("sources.json", list(self.sources.values()))
        return {"results": results, "excluded_after_cutoff": excluded,
                "retrieval": "frozen_lexical" if self.corpus is not None else "live_deepseek",
                "date_limit": "Unknown source dates are explicitly marked; day search filters do not prove point-in-time availability"}

    def _extract_pdf(self, raw):
        from pypdf import PdfReader
        pages = []
        for page in PdfReader(BytesIO(raw)).pages:
            self.budget.remaining_seconds()
            pages.append(page.extract_text() or "")
        if not any(body.strip() for body in pages):
            raise ValueError("pdf_no_extractable_text")
        full = "\n\n".join(f"[Page {number}]\n{body}" for number, body in enumerate(pages, 1))
        return full, pages

    def read(self, source, focus="", page=None, _actor="tools"):
        if not isinstance(focus, str) or len(focus) > 200 or page is not None and (type(page) is not int or page < 1):
            raise ValueError("focus <=200 characters; page is a positive integer")
        with self.lock:
            registered = self.sources.get(source, {})
            original = registered.get("discovered_url") or registered.get("url") or source
        safe_url(original)
        url, fragment = urldefrag(original)
        pdf_page = re.fullmatch(r"page=([1-9][0-9]{0,5})", fragment)
        if benchmark_artifact(url):
            self.journal.event("source_excluded", actor=_actor, url=url, reason="benchmark_artifact")
            raise ValueError("benchmark_artifact: answer datasets are outside the evidence corpus")
        candidate = next((s for s in self.sources.values() if s["url"] == url), {"url": url})
        if self.time_policy.assess(candidate)["temporal_status"] == "after_cutoff":
            raise ValueError("after_cutoff: source publication is later than the cutoff")
        pages = None
        if url in self.read_cache:
            text, title, level, pages = self.read_cache[url]
            document = candidate
        elif self.corpus is not None:
            document = next((d for d in self.corpus["documents"] if urldefrag(d["url"])[0] == url), None)
            if document is None:
                raise ValueError("snapshot_miss: URL absent from frozen evidence; no live fallback")
            if self.time_policy.assess(document)["temporal_status"] == "after_cutoff":
                raise ValueError("after_cutoff: source publication is later than the cutoff")
            text, title = document["text"], document["title"]
            level = document.get("retrieval_level", "snapshot")
            if level == "extracted_pdf":
                # Page markers survive corpus export; no duplicated page array.
                pieces = re.split(r"(?m)^\[Page \d+\]\n", text)
                if len(pieces) > 1:
                    pages = pieces[1:]
        elif urlsplit(url).path.lower().endswith(".pdf"):
            raw = self.client.request(url, kind="public_binary", actor=_actor, public_source=True)
            text, pages = self._extract_pdf(raw)
            title, level = url.rsplit("/", 1)[-1], "extracted_pdf"
        else:
            if not self.client.settings.web_api_key:
                raise ValueError("Web API key missing")
            try:
                data = self.client.request(self.client.settings.web_base_url + "/v1/tools/fetch", {"url": url},
                                           self.client.settings.web_api_key, "fetch", _actor)
            except ProviderError as error:
                if error.status not in {403, 404, 408, 429, 500, 502, 503, 504} and error.state not in {"timeout", "dns_error", "connection_reset"}:
                    raise
                # A Fetch API 404 does not establish that the target URL is dead.
                # Try a direct GET once, with the same proxy/CA/budget settings.
                self.journal.event("read_fallback", actor=_actor, url=url,
                    backend="direct_html", previous_http_status=error.status, previous_state=error.state)
                body = self.client.request(url, kind="public", actor=_actor, retry=False, public_source=True)
                if isinstance(body, bytes):
                    content, pages = self._extract_pdf(body)
                    data = {"title": candidate.get("title") or url, "content": content}
                else:
                    from bs4 import BeautifulSoup
                    page_body = BeautifulSoup(body, "html.parser")
                    for node in page_body.select("script,style,nav,header,footer,noscript"):
                        node.decompose()
                    title = page_body.title.get_text(" ", strip=True) if page_body.title else url
                    for table in page_body.find_all("table"):
                        rows = [" | ".join(cell.get_text(" ", strip=True) for cell in row.find_all(["th", "td"], recursive=False))
                                for row in table.find_all("tr")]
                        table.replace_with("\n" + "\n".join(row for row in rows if row) + "\n")
                    data = {"title": title, "content": page_body.get_text("\n", strip=True)}
            text, title = data.get("content"), data.get("title") or url
            if not isinstance(text, str) or not text.strip():
                raise ValueError("empty_content")
            # Mutable related-post blocks can contain news published after the
            # original article. Keep their raw response in the HTTP journal.
            related = re.search(r"(?im)^\s*#{1,4}\s*(?:также\s+читайте|related\s+(?:articles|posts)|also\s+read)\b", text)
            if related:
                text = text[:related.start()].rstrip()
            level = "extracted_pdf" if pages is not None else "full_page"
        self.read_cache[url] = (text, title, level, pages)
        captured = document.get("retrieved_at", self.corpus.get("created_at")) if self.corpus is not None else utc_now()
        date_meta = document if self.corpus is not None else candidate
        source_id = self.register(original, title, text, retrieval_level=level, retrieved_at=captured, accessed_at=utc_now(),
            date=date_meta.get("date"), published_at=date_meta.get("published_at"), observation_end=date_meta.get("observation_end"),
            **{k: date_meta[k] for k in PROVENANCE if k in date_meta})
        if self.sources[source_id]["temporal_status"] == "after_cutoff":
            self.journal.event("source_excluded", actor=_actor, source_id=source_id, url=url, reason="after_cutoff_discovered_on_read")
            raise ValueError("after_cutoff: publication date discovered while reading " + source_id)
        excerpt = text
        if page is None and pdf_page and pages is not None:
            page = int(pdf_page[1])
        if page is not None:
            if pages is None or page > len(pages):
                raise ValueError("Requested page is outside the extracted PDF pages; total=" + str(len(pages) if pages else 0))
            excerpt = f"[Page {page}]\n" + pages[page-1]
        if focus:
            excerpt = focused_excerpt(excerpt, focus, self.budget.limits.tool_text_chars)
        excerpt = excerpt[:self.budget.limits.tool_text_chars]
        with self.lock:
            record = self.sources[source_id]
            record["model_text"] = excerpt
            excerpts = record.setdefault("observed_excerpts", [])
            if excerpt not in excerpts:
                excerpts.append(excerpt)
            self.journal.write_json("sources.json", list(self.sources.values()))
            return self._compact(source_id)

    def _structured(self, name, arguments, url, actor):
        if self.corpus is not None:
            def matches(record):
                if record["name"] != name:
                    return False
                original = record["arguments"]
                if name == "market_data":
                    return (all(original[k] == arguments[k] for k in ("symbol", "market", "board"))
                            and original["start"] <= arguments["start"] <= arguments["end"] <= original["end"])
                return original["date"] == arguments["date"] and original["kind"] == arguments["kind"]
            match = next((r for r in self.corpus.get("structured_records", []) if matches(r)), None)
            if match is None:
                raise ValueError("snapshot_miss: structured request absent; no live fallback")
            value = match["value"]
        else:
            value = self.client.request(url, kind="public", actor=actor)
        return value

    def _us_history(self, symbol, start, end, board, actor):
        if not isinstance(symbol, str) or not re.fullmatch(r"[A-Za-z][A-Za-z0-9.-]{0,11}", symbol):
            raise ValueError("Invalid US ticker")
        if board and board != "US":
            raise ValueError("Use board US or omit it for us_shares")
        first, last = date.fromisoformat(start), date.fromisoformat(end)
        if not 0 <= (last - first).days <= 30:
            raise ValueError("US daily history requires 1..31 calendar days")
        self.time_policy.check_observation(end)
        symbol = symbol.upper()
        args = dict(symbol=symbol, start=start, end=end, market="us_shares", board="US")
        zone = ZoneInfo("America/New_York")
        def epoch(day):
            return int(datetime.combine(day, datetime.min.time(), zone).timestamp())
        url = "https://query1.finance.yahoo.com/v8/finance/chart/" + symbol + "?" + urlencode({
            "period1": epoch(first), "period2": epoch(last + timedelta(days=1)),
            "interval": "1d", "events": "history"})
        raw = self._structured("market_data", args, url, actor)
        if self.corpus is None:
            chart = json.loads(raw)["chart"]
            if chart.get("error") or not chart.get("result"):
                raise ValueError("US daily price series unavailable")
            entry = chart["result"][0]
            meta = entry["meta"]
            if (meta.get("symbol", "").upper() != symbol or meta.get("currency") != "USD"
                    or meta.get("exchangeTimezoneName") != "America/New_York"):
                raise ValueError("Unexpected instrument, currency or exchange timezone")
            quote = entry["indicators"]["quote"][0]
            rows = []
            for i, stamp in enumerate(entry.get("timestamp") or []):
                day = datetime.fromtimestamp(stamp, zone).date().isoformat()
                if start <= day <= end and quote["close"][i] is not None:
                    row = {k: quote[k][i] for k in ("open", "high", "low", "close", "volume")}
                    rows.append({"date": day, **row})
            raw = {"exchange": meta.get("exchangeName"), "currency": "USD", "rows": rows}
        result = {**raw, "rows": [row for row in raw["rows"] if start <= row["date"] <= end]}
        result["price_basis"] = "Yahoo OHLC, split-adjusted by vendor; close excludes dividend adjustment. Check splits for as-traded comparisons."
        source = self.register(url, f"{symbol} US daily prices {start} to {end}", json.dumps(result),
                               retrieval_level="structured_api", observation_end=end)
        with self.lock:
            self.records.append({"structured": True, "name": "market_data", "arguments": args, "value": result})
        return {"source_id": source, "symbol": symbol, **result}

    def market_data(self, symbol, start, end, market="shares", board="", _actor="tools", interval="1d", level_test=None):
        if interval == "1h":
            from .hourly import MOEX_SESSION_SCHEDULE, SESSION_HOURS, bundled_series, level_contacts
            if market != "shares" or board not in ("", "TQBR") or date.fromisoformat(start) > date.fromisoformat(end):
                raise ValueError("Invalid hourly equity request")
            self.time_policy.check_observation(end)
            series = self.corpus.get("hourly_records", []) if self.corpus is not None else bundled_series()
            entry = next((r for r in series if r["symbol"] == symbol.upper() and r["start"] <= start <= end <= r["end"]), None)
            if entry is None:
                raise ValueError("snapshot_miss: hourly series unavailable for this symbol and period")
            cutoff = self.time_policy.cutoff
            history = [r for r in entry["rows"] if r["datetime_msk"][:10] <= end and
                       (not cutoff or datetime.fromisoformat(r["datetime_msk"]) + timedelta(hours=1) <= cutoff)]
            rows = [r for r in history if r["datetime_msk"][:10] >= start]
            result = {"count": len(rows), "currency": entry["currency"], "provenance": entry["source"], "interval": "1h"}
            if level_test is None:
                if len(rows) > 60:
                    raise ValueError("Use a shorter window (<=60 bars) or supply level_test for a full-period event study")
                result["rows"] = rows
            else:
                session = level_test.get("session", "weekday_extended")
                if session == "moex_main" and not "2026-07-01" <= start <= end <= "2026-08-31":
                    raise ValueError("This main-session calendar is documented only for July–August 2026")
                # Keep the prior bar on the first requested day, without looking beyond the requested end.
                result["contacts"] = [c for c in level_contacts(history, **level_test) if c["contact"][:10] >= start]
                result["counts"] = {outcome: sum(e["outcome"] == outcome for e in result["contacts"])
                                    for outcome in ("bounce", "break", "unresolved")}
                result["rule"] = {**level_test, "session": session}
                result["session_bar_start_hours_msk"] = SESSION_HOURS[session]
                result["limits"] = "OHLCV shows price and aggregate volume. It cannot identify a trader, algorithm, or intent."
                if session == "moex_main":
                    result["session_schedule_id"] = self.register(
                        MOEX_SESSION_SCHEDULE, "MOEX stock trading sessions",
                        "In July–August 2026 the main session included the 09:50 opening auction and trading from 10:00 MSK. "
                        "Evening trading starts separately at 19:00 MSK. For this main-session rule use hour bars beginning 10:00–18:00 MSK, "
                        "which excludes the 09:00 bar containing morning trades and the 19:00 evening bar.",
                        retrieval_level="curated_primary_facts", observation_end=end)
            url = entry["url"] + "?start=" + start + "&end=" + end + ("&" + urlencode(sorted(level_test.items())) if level_test else "")
            source = self.register(url, f"{symbol} hourly history {start} to {end}", json.dumps(result),
                                   retrieval_level="structured_api", observation_end=end, raw_sha256=entry["local_sha256"])
            return {"source_id": source, **result}
        if interval != "1d" or level_test is not None:
            raise ValueError("level_test requires interval=1h")
        if market == "us_shares":
            return self._us_history(symbol, start, end, board, _actor)
        if market not in {"shares", "index", "bonds"}:
            raise ValueError("Unknown market")
        for identifier in [symbol, board or "X"]:
            if not isinstance(identifier, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,30}", identifier):
                raise ValueError("Invalid exchange identifier")
        # Do not use MOEX as a proxy for US-listed historical closes.
        us_listed = {"AAPL", "AMZN", "BA", "GS", "TSLA", "TSM", "MSFT", "NVDA", "GOOGL", "GOOG", "META", "IBM", "JPM", "WMT", "NFLX"}
        if symbol.upper() in us_listed:
            raise ValueError("wrong_exchange: US-listed ticker; set market=us_shares for US daily history")
        start_date, end_date = date.fromisoformat(start), date.fromisoformat(end)
        self.time_policy.check_observation(end)
        if (end_date - start_date).days < 0:
            raise ValueError("History start must be on or before end")
        if (end_date - start_date).days > 30:
            raise ValueError("History window exceeds 31 days: split into <=31-day calls; do not silently truncate")
        board = board or {"shares": "TQBR", "index": "SNDX", "bonds": "TQOB"}[market]
        arguments = dict(symbol=symbol.upper(), start=start, end=end, market=market, board=board)
        url = f"https://iss.moex.com/iss/history/engines/stock/markets/{market}/boards/{board}/securities/{symbol.upper()}.json?" + urlencode({"from": start, "till": end, "iss.meta": "off"})
        raw = self._structured("market_data", arguments, url, _actor)
        data = json.loads(raw) if isinstance(raw, str) else raw
        columns, rows = data["history"]["columns"], data["history"]["data"]
        if self.corpus is not None and "TRADEDATE" in columns:
            date_column = columns.index("TRADEDATE")
            rows = [row for row in rows if start <= row[date_column] <= end]
        selected = {"TRADEDATE", "SECID", "BOARDID", "CLOSE", "LEGALCLOSEPRICE", "ACCINT", "FACEVALUE", "FACEUNIT", "YIELDCLOSE", "COUPONPERCENT", "COUPONVALUE", "CURRENCYID", "TRADINGSESSION", "SHORTNAME"}
        result = [{column: row[i] for i, column in enumerate(columns) if column in selected} for row in rows]
        source_id = self.register(url, f"MOEX {symbol.upper()} {start} — {end}",
                                  json.dumps(data, ensure_ascii=False), retrieval_level="structured_api", observation_end=end)
        with self.lock:
            self.records.append({"structured": True, "name": "market_data", "arguments": arguments, "value": data})
        return {"source_id": source_id, "url": url, "rows": result[:100], "empty": not result,
                "warning": "CLOSE is used only for the specified board and session. Bond prices are percent of face value; ACCINT is separate. At most one API page."}

    def cbr_data(self, date, kind, currency="USD", _actor="tools"):
        from datetime import date as Date
        day = Date.fromisoformat(date)
        self.time_policy.check_observation(date)
        if kind not in {"fx", "key_rate"}:
            raise ValueError("Unknown CBR data kind")
        currency = currency.upper()
        arguments = dict(date=date, kind=kind, currency=currency)
        if kind == "fx":
            url = "https://www.cbr.ru/scripts/XML_daily.asp?" + urlencode({"date_req": day.strftime("%d/%m/%Y")})
        else:
            url = "https://www.cbr.ru/hd_base/KeyRate/?" + urlencode({"UniDbQuery.Posted": "True", "UniDbQuery.From": day.strftime("%d.%m.%Y"), "UniDbQuery.To": day.strftime("%d.%m.%Y")})
        raw = self._structured("cbr_data", arguments, url, _actor)
        if isinstance(raw, dict):
            value = raw
        elif kind == "fx":
            # XML may contain an encoding declaration. Decode bytes through ElementTree.
            root = ET.fromstring(re.sub(r"<\?xml[^>]*\?>", "", raw) if isinstance(raw, str) else raw)
            node = next((item for item in root if item.findtext("CharCode") == currency), None)
            if node is None:
                raise ValueError("Currency is missing in CBR response")
            nominal = int(node.findtext("Nominal"))
            rubles = float(node.findtext("Value").replace(",", "."))
            value = {"requested_date": date, "effective_date": root.attrib.get("Date"), "currency": currency,
                     "nominal": nominal, "rubles_per_nominal": rubles, "rubles_per_unit": rubles / nominal}
        else:
            text = unescape(re.sub("<[^>]+>", " ", raw))
            match = re.search(re.escape(day.strftime("%d.%m.%Y")) + r"\s+(\d+[,.]\d+)", text)
            if not match:
                raise ValueError("Requested key-rate date is absent in the CBR table")
            value = {"date": date, "key_rate_percent_per_year": float(match.group(1).replace(",", "."))}
        source_id = self.register(url, "Банк России · " + kind + " · " + date,
                                  json.dumps(value, ensure_ascii=False), retrieval_level="structured_api", observation_end=date)
        with self.lock:
            self.records.append({"structured": True, "name": "cbr_data", "arguments": arguments, "value": raw})
        return {**value, "source_id": source_id, "url": url}

    def calculate(self, expression, _actor="tools"):
        return calculate(expression)

    def price_streaks(self, symbol, start, end, up_days, min_gain_pct, _actor="tools"):
        return scan_coinbase(self, symbol, start, end, up_days, min_gain_pct, _actor)

    def holding_period_return(self, symbol, start, end, board="TQBR", session="REGULAR", _actor="tools"):
        return equity_return(self, symbol, start, end, board, session)

    def evidence(self, include_excluded=False):
        with self.lock:
            values = [self._compact(source_id) for source_id in self.sources]
            return values if include_excluded else [s for s in values if s["temporal_status"] != "after_cutoff"]

    def export_corpus(self):
        with self.lock:
            structured = [{"name": r["name"], "arguments": r["arguments"], "value": r["value"]} for r in self.records if r.get("structured")]
            return {"schema": 1, "created_at": utc_now(), "documents": list(self.sources.values()),
                    "structured_records": structured, "collection_errors": self.errors}
