"""The same tools for workflow, a single agent and every MAS role."""
from __future__ import annotations
import ast
from datetime import date
import hashlib
from html import unescape
import ipaddress
import json
from io import BytesIO
import math
from pathlib import Path
import re
import threading
from urllib.parse import urlencode, urlsplit, urldefrag
import xml.etree.ElementTree as ET

from .core import BudgetExceeded, ProviderError, utc_now
from .timepolicy import TimePolicy
from .evidence import focused_excerpt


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
    tool_schema("market_data", "MOEX Russian-listed securities ONLY. US stocks (TSLA, AAPL, AMZN, GS, BA, TSM, etc.) must use search/read for their actual exchange; an empty MOEX lookup does not imply no US trade. Specify dates, max 31 days per call.",
                {"symbol": TEXT, "start": TEXT, "end": TEXT, "market": {"type": "string", "enum": ["shares", "index", "bonds"]}, "board": TEXT},
                ["symbol", "start", "end"]),
    tool_schema("cbr_data", "Official CBR FX rates or key rate for one ISO date. FX includes nominal and RUB per currency unit.",
                {"date": TEXT, "kind": {"type": "string", "enum": ["fx", "key_rate"]}, "currency": TEXT}, ["date", "kind"]),
    tool_schema("calculate", "Calculate a numerical expression using + - * / ** and parentheses; no Python execution.",
                {"expression": TEXT}, ["expression"]),
]


def safe_url(value):
    if not isinstance(value, str) or len(value) > 8192:
        raise ValueError("Expected a public HTTP(S) URL")
    parsed = urlsplit(value)
    if parsed.scheme not in {"https", "http"} or not parsed.hostname or parsed.username or parsed.password:
        raise ValueError("Expected a public HTTP(S) URL without credentials")
    if parsed.hostname.lower() in {"localhost", "localhost.localdomain"} or parsed.hostname.lower().endswith((".local", ".internal", ".localhost")):
        raise ValueError("Local addresses are not public research sources")
    try:
        address = ipaddress.ip_address(parsed.hostname)
    except ValueError:
        return value
    if not address.is_global:
        raise ValueError("Local addresses are not public research sources")
    return value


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

    def register(self, url, title="", text="", **metadata):
        safe_url(url)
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
        self.journal.event("tool_started", actor=actor, tool=name, arguments=arguments)
        try:
            if name not in {x["function"]["name"] for x in SCHEMAS}:
                raise ValueError("Unknown tool: " + str(name))
            if not isinstance(arguments, dict):
                raise ValueError("Tool arguments must be an object")
            self.budget.take_tool(name)
            result = getattr(self, name)(**arguments, _actor=actor)
        except Exception as error:
            result = {"error": getattr(error, "state", "budget_exceeded" if isinstance(error, BudgetExceeded) else type(error).__name__),
                      "message": self.client.settings.redact(error)}
            with self.lock:
                self.errors.append({"actor": actor, "tool": name, **result})
        with self.lock:
            self.records.append({"name": name, "arguments": arguments, "result": result, "actor": actor})
        self.journal.event("tool_finished", actor=actor, tool=name, result=result)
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

    def read(self, source, focus="", page=None, _actor="tools"):
        if not isinstance(focus, str) or len(focus) > 200 or page is not None and (type(page) is not int or page < 1):
            raise ValueError("focus <=200 characters; page is a positive integer")
        with self.lock:
            url = self.sources[source]["url"] if source in self.sources else source
        safe_url(url)
        url = urldefrag(url)[0]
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
            from pypdf import PdfReader
            raw = self.client.request(url, kind="public_binary", actor=_actor)
            reader = PdfReader(BytesIO(raw))
            pages = []
            for pdf_page in reader.pages:
                self.budget.remaining_seconds()
                pages.append(pdf_page.extract_text() or "")
            if not any(body.strip() for body in pages):
                raise ValueError("pdf_no_extractable_text: OCR is not available")
            text = "\n\n".join(f"[Page {i+1}]\n{body}" for i, body in enumerate(pages))
            title, level = url.rsplit("/", 1)[-1], "extracted_pdf"
        else:
            if not self.client.settings.web_api_key:
                raise ValueError("Web API key missing")
            try:
                data = self.client.request(self.client.settings.web_base_url + "/v1/tools/fetch", {"url": url},
                                           self.client.settings.web_api_key, "fetch", _actor)
            except ProviderError as error:
                if error.status not in {403, 404}:
                    raise
                # A Fetch API 404 does not establish that the target URL is dead.
                # Try a direct GET once, with the same proxy/CA/budget settings.
                self.journal.event("read_fallback", actor=_actor, url=url,
                    backend="direct_html", previous_http_status=error.status)
                body = self.client.request(url, kind="public", actor=_actor, retry=False)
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
            level = "full_page"
        self.read_cache[url] = (text, title, level, pages)
        captured = document.get("retrieved_at", self.corpus.get("created_at")) if self.corpus is not None else utc_now()
        date_meta = document if self.corpus is not None else candidate
        source_id = self.register(url, title, text, retrieval_level=level, retrieved_at=captured, accessed_at=utc_now(),
            date=date_meta.get("date"), published_at=date_meta.get("published_at"), observation_end=date_meta.get("observation_end"),
            **{k: date_meta[k] for k in PROVENANCE if k in date_meta})
        if self.sources[source_id]["temporal_status"] == "after_cutoff":
            self.journal.event("source_excluded", actor=_actor, source_id=source_id, url=url, reason="after_cutoff_discovered_on_read")
            raise ValueError("after_cutoff: publication date discovered while reading " + source_id)
        excerpt = text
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

    def market_data(self, symbol, start, end, market="shares", board="", _actor="tools"):
        if market not in {"shares", "index", "bonds"}:
            raise ValueError("Unknown market")
        for identifier in [symbol, board or "X"]:
            if not isinstance(identifier, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,30}", identifier):
                raise ValueError("Invalid exchange identifier")
        # Do not use MOEX as a proxy for US-listed historical closes.
        us_listed = {"AAPL", "AMZN", "BA", "GS", "TSLA", "TSM", "MSFT", "NVDA", "GOOGL", "GOOG", "META", "IBM", "JPM", "WMT", "NFLX"}
        if symbol.upper() in us_listed:
            raise ValueError("wrong_exchange: US-listed ticker; use search/read for dated primary exchange history, not MOEX")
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

    def evidence(self, include_excluded=False):
        with self.lock:
            values = [self._compact(source_id) for source_id in self.sources]
            return values if include_excluded else [s for s in values if s["temporal_status"] != "after_cutoff"]

    def export_corpus(self):
        with self.lock:
            structured = [{"name": r["name"], "arguments": r["arguments"], "value": r["value"]} for r in self.records if r.get("structured")]
            return {"schema": 1, "created_at": utc_now(), "documents": list(self.sources.values()),
                    "structured_records": structured, "collection_errors": self.errors}
