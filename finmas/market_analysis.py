"""Compute market results from identified, date-checked observations."""
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
import hashlib
import json
import re
from urllib.parse import urlencode, urlsplit

from .article import CITATION_GROUP, cited_source_ids, insert_checked_sections
from .timepolicy import MOSCOW, requested_dates


CLOSE_RECORD = "equity_close_series"
ANALYSIS_TOOLS = {"price_streaks", "holding_period_return"}
MARKET_INSTRUCTION = (
    "Checked market results will be placed after the opening answer. Use their scope for the conclusion, "
    "and leave their numbers and dates to the inserted table. Do not repeat the same quote search or "
    "argue that those inputs are missing. For a broader comparison, spend the answer on the other "
    "requested evidence and show accounting definitions and relevant limitations."
)

DAY = timedelta(days=1)


def decimal(value):
    try:
        number = Decimal(str(value))
    except InvalidOperation as exc:
        raise ValueError("Invalid numeric market observation") from exc
    if not number.is_finite() or abs(number) > Decimal("1e18"):
        raise ValueError("Invalid numeric market observation")
    return number


def up_windows(closes, start, end, up_days, threshold):
    """Compare N closes to their predecessors, counting every qualifying window."""
    if type(up_days) is not int or not 1 <= up_days <= 90 or start > end:
        raise ValueError("Invalid up-day window")
    threshold = decimal(threshold)
    if threshold < 0:
        raise ValueError("The gain threshold must be nonnegative")
    dates = [start - DAY + i * DAY for i in range((end - start).days + 2)]
    missing = [day.isoformat() for day in dates if day not in closes]
    if missing:
        raise ValueError(f"Incomplete daily series ({len(missing)} missing); first missing date {missing[0]}")
    prices = [decimal(closes[d]) for d in dates]
    if min(prices) <= 0:
        raise ValueError("Daily closes must be positive")
    run, matches = 0, []
    for i in range(1, len(dates)):
        run = run + 1 if prices[i] > prices[i - 1] else 0
        if run < up_days:
            continue
        base = i - up_days
        delta = (prices[i] - prices[base]) * 100
        if delta > prices[base] * threshold:
            matches.append({"first_up_day": dates[base + 1].isoformat(), "last_up_day": dates[i].isoformat(),
                            "baseline_date": dates[base].isoformat(), "baseline_close": float(prices[base]),
                            "last_close": float(prices[i]), "gain_pct": float(delta / prices[base])})
    return matches


def coinbase_parts(tools, symbol, first, last, actor):
    """Return raw daily rows and their origin, using frozen sources when provided."""
    caption = f"Spot {symbol.replace('-', '/')}. "
    if tools.corpus is not None:
        for doc in tools.corpus["documents"]:
            url = urlsplit(doc["url"])
            if (url.hostname, url.path) != ("api.exchange.coinbase.com", f"/products/{symbol}/candles"):
                continue
            if doc.get("retrieval_level") != "structured_api" or tools.time_policy.assess(doc)["temporal_status"] != "within_cutoff":
                continue
            text = doc["text"]
            lines = text.splitlines()
            if not lines or not lines[0].startswith(caption) or "UTC candle per row" not in lines[0] or "Date,close_" not in lines[0]:
                continue
            parsed = {}
            for line in lines[1:]:
                day, close = line.split(",", 1)
                day = date.fromisoformat(day)
                if first <= day <= last:
                    value = decimal(close)
                    if day in parsed and parsed[day] != value:
                        raise ValueError("Conflicting closes in one archived chunk")
                    parsed[day] = value
            if parsed:
                yield doc, parsed
        return
    chunk = first
    while chunk <= last:
        stop = min(last + DAY, chunk + 290 * DAY)
        query = urlencode({"granularity": 86400, "start": chunk.isoformat() + "T00:00:00Z",
                           "end": stop.isoformat() + "T00:00:00Z"})
        url = f"https://api.exchange.coinbase.com/products/{symbol}/candles?{query}"
        raw = tools.client.request(url, kind="public", actor=actor)
        data = json.loads(raw, parse_float=Decimal)
        if not isinstance(data, list):
            raise ValueError("Expected a Coinbase candles array")
        rows = {}
        for item in data:
            if not isinstance(item, list) or len(item) < 5 or type(item[0]) is not int or item[0] % 86400:
                raise ValueError("Expected an aligned UTC daily candle")
            day = datetime.fromtimestamp(item[0], timezone.utc).date()
            if chunk <= day < stop:
                value = decimal(item[4])
                if day in rows and rows[day] != value:
                    raise ValueError("Conflicting Coinbase candles")
                rows[day] = value
        if rows:
            text = caption + "UTC candle per row. Date,close_" + symbol.split("-")[1] + "\n"
            text += "\n".join(f"{d},{rows[d]}" for d in sorted(rows))
            yield {"url": url, "title": f"Coinbase Exchange {symbol} daily closes, {min(rows)} to {max(rows)}",
                   "text": text, "retrieval_level": "structured_api", "observation_end": max(rows).isoformat(),
                   "raw_sha256": hashlib.sha256(raw.encode()).hexdigest()}, rows
        chunk = stop


def observe(tools, doc, excerpt):
    published = tools.time_policy.assess(doc)
    if published["temporal_status"] != "within_cutoff":
        raise ValueError("Market source availability is outside the cutoff or undated")
    fields = ("retrieval_level", "published_at", "observation_end", "raw_sha256", "retrieved_at")
    sid = tools.register(doc["url"], doc["title"], doc["text"], **{k: doc[k] for k in fields if k in doc})
    with tools.lock:
        source = tools.sources[sid]
        observations = source.setdefault("observed_excerpts", [])
        if excerpt not in observations:
            observations.append(excerpt)
        source["model_text"] = excerpt
        tools.journal.write_json("sources.json", list(tools.sources.values()))
    return sid


def scan_coinbase(tools, symbol, start, end, up_days, min_gain_pct, actor):
    symbol = symbol.upper().replace("/", "-")
    if not re.fullmatch(r"[A-Z0-9]{2,12}-[A-Z0-9]{2,12}", symbol):
        raise ValueError("Expected a Coinbase product such as ASSET-USD")
    a, b = date.fromisoformat(start), date.fromisoformat(end)
    if not 0 <= (b - a).days <= 1829 or a < date(2010, 1, 2):
        raise ValueError("Use a window of up to 1830 calendar days")
    if tools.time_policy.cutoff and b >= tools.time_policy.cutoff.astimezone(timezone.utc).date():
        raise ValueError("The final UTC candle must have closed by the cutoff")
    closes, parts = {}, list(coinbase_parts(tools, symbol, a - DAY, b, actor))
    for _, rows in parts:
        for day, close in rows.items():
            if day in closes and closes[day] != close:
                raise ValueError("Conflicting closes across archive chunks")
            closes[day] = close
    matches = up_windows(closes, a, b, up_days, min_gain_pct)
    anchors = defaultdict(set)
    for index, match in enumerate(matches):
        first, last = map(date.fromisoformat, (match["baseline_date"], match["last_up_day"]))
        for day in (first + i * DAY for i in range((last - first).days + 1)):
            anchors[day].add(index)
    sources = []
    for doc, rows in parts:
        excerpt = doc["text"].splitlines()[0] + f"\nCovered {len(rows)} dates from {min(rows)} to {max(rows)}."
        shown = [d for d in sorted(rows) if d in anchors]
        if shown:
            excerpt += "\n" + "\n".join(f"{d},{rows[d]}" for d in shown)
        sid = observe(tools, doc, excerpt)
        if sid not in sources:
            sources.append(sid)
        for index in {i for day in shown for i in anchors[day]}:
            cited = matches[index].setdefault("source_ids", [])
            if sid not in cited:
                cited.append(sid)
    result = {"kind": "price_streaks", "symbol": symbol, "start": start, "end": end, "timezone": "UTC",
              "venue": "Coinbase Exchange", "price_rows": len(closes), "windows_tested": max(0, (b-a).days+2-up_days),
              "up_days": up_days, "min_gain_pct": float(decimal(min_gain_pct)), "count": len(matches),
              "source_ids": sources, "matches": matches}
    return result


def equity_records(corpus):
    return [r for r in (corpus or {}).get("structured_records", []) if r["name"] == CLOSE_RECORD]


def cash_entitlements(ledger, start, end):
    """Only confirmed ex-dates in (start, end] affect a buy-at-close position."""
    events = []
    if not ledger or not ledger["start"] <= start < end <= ledger["end"]:
        return None, events
    seen, cash = set(), Decimal(0)
    for source_event in ledger["events"]:
        event = dict(source_event)
        status = event["status"]
        if status not in {"confirmed", "not_approved", "proposed"}:
            raise ValueError("Unknown dividend status")
        amount = decimal(event["cash_per_share"])
        if amount <= 0:
            raise ValueError("A cash event must have a positive amount")
        dt = event.get("ex_date")
        if status == "confirmed":
            if not dt or date.fromisoformat(dt).isoformat() != dt:
                raise ValueError("Confirmed cash events require an exact ex-date")
            if dt in seen:
                raise ValueError("Duplicate confirmed ex-date for the same instrument")
            seen.add(dt)
        elif dt is not None:
            raise ValueError("An unapproved dividend has no effective ex-date")
        event_date = dt or event.get("proposed_record_date")
        if not event_date:
            continue
        included = status == "confirmed" and start < dt <= end
        event["included"] = included
        event["cash_per_share"] = float(amount)
        if included:
            cash += amount
        events.append(event)
    return cash, events


def equity_return(tools, symbol, start, end, board, session):
    a, b = date.fromisoformat(start), date.fromisoformat(end)
    if a >= b:
        raise ValueError("Holding-period return requires two ordered closing sessions")
    start, end = a.isoformat(), b.isoformat()
    if tools.time_policy.cutoff and b >= tools.time_policy.cutoff.astimezone(MOSCOW).date():
        raise ValueError("The archive has no intraday publication time for the final close on the cutoff date")
    symbol = symbol.upper()
    records = [r["value"] for r in equity_records(tools.corpus)
               if r["arguments"] == {"symbol":symbol, "board":board, "session":session}]
    if len(records) != 1:
        raise ValueError("snapshot_miss: one unambiguous close series with corporate-action coverage is required")
    data = records[0]
    if data["price_basis"] != "unadjusted" or not data["same_share_basis"]:
        raise ValueError("Comparable unadjusted closes for the same share class are required")
    prices = {day: [decimal(q["close"]) for q in data["closes"] if q["date"] == day] for day in (start, end)}
    if any(len(v) != 1 or v[0] <= 0 for v in prices.values()):
        raise ValueError("Both exact session closes must be available and positive")
    p0, p1 = prices[start][0], prices[end][0]
    docs = {d["url"]: d for d in tools.corpus["documents"]}
    quote = docs[data["close_source_url"]]
    quote_id = observe(tools, quote, quote["text"])
    ledger = data.get("dividends")
    if ledger and ledger["currency"] != data["currency"]:
        raise ValueError("Dividend currency must match the price currency")
    cash, events = cash_entitlements(ledger, start, end)
    dividend_ids = []
    if cash is not None:
        if not ledger["source_urls"]:
            raise ValueError("A complete dividend ledger needs source evidence")
        registered = {url: observe(tools, docs[url], docs[url]["text"]) for url in ledger["source_urls"]}
        dividend_ids = list(registered.values())
        for event in events:
            event["source_ids"] = [registered[u] for u in event.pop("source_urls", ledger["source_urls"])]
    return {"kind": "holding_period_return", "symbol": symbol, "start": start, "end": end, "board": board,
            "session": session, "currency": data["currency"], "start_close": float(p0), "end_close": float(p1),
            "price_return_pct": float((p1-p0)*100/p0), "price_source_id": quote_id,
            "dividends_per_share": float(cash) if cash is not None else None,
            "total_return_pct": float((p1+cash-p0)*100/p0) if cash is not None else None,
            "dividend_source_ids": dividend_ids, "dividend_events": events,
            "source_ids": list(dict.fromkeys([quote_id, *dividend_ids]))}


def prepare_market_analyses(tools, question):
    """Execute explicitly specified operations before different solvers consume them."""
    lowered = question.casefold()
    dates = sorted(requested_dates(question))
    if len(dates) != 2:
        return
    start, end = [d.isoformat() for d in dates]
    pair = re.search(r"\b([A-Z][A-Z0-9]{1,11})[/-]([A-Z][A-Z0-9]{1,11})\b", question)
    seq = re.search(r"\bconsecutive\s+(?:increase|increases|rises?)\s+(?:for|over)\s+(\d{1,2})\s+days?\b", lowered)
    gain = re.search(r"\b(?:greater\s+than|more\s+than|exceed(?:s|ed)?)\s+(\d+(?:\.\d+)?)\s*%", lowered)
    if pair and seq and gain and "daily" in lowered and "clos" in lowered:
        tools.execute("price_streaks", {"symbol": "-".join(pair.groups()), "start":start, "end":end,
                                       "up_days":int(seq[1]), "min_gain_pct":float(gain[1])}, "market_preparation")
    if not re.search(r"(?:доходност|total return|holding.period return)", lowered) or not re.search(r"(?:закрыти|clos[ei])", lowered):
        return
    seen = set()
    for stock in equity_records(tools.corpus):
        args = stock["arguments"]
        labels = [args["symbol"], *stock["value"].get("aliases", [])]
        if args["symbol"] not in seen and any(re.search(r"(?<!\w)" + re.escape(v.casefold()) + r"(?!\w)", lowered) for v in labels):
            seen.add(args["symbol"])
            tools.execute("holding_period_return", {**args, "start":start, "end":end}, "market_preparation")


def market_results(tools):
    with tools.lock:
        records = [r for r in tools.records if r.get("name") in ANALYSIS_TOOLS and r.get("result", {}).get("kind")]
    prepared = {r["name"] for r in records if r["actor"] == "market_preparation"}
    unique = {}
    for record in records:
        if record["name"] in prepared and record["actor"] != "market_preparation":
            continue
        item = record["result"]
        key = (record["name"], item["symbol"], item["start"], item["end"], item.get("up_days"), item.get("min_gain_pct"))
        unique.setdefault(key, item)
    return list(unique.values())


def model_market_context(results):
    return {"checked_market_analytics": [
        {**r, "matches": r["matches"][:12]} if "matches" in r else r for r in results
    ], "instruction": MARKET_INSTRUCTION}


def article_word_limit(instruction):
    match = re.search(r"(?:\bдо |\bat most |\bup to |\bunder |\bno more than )(\d+)\s+(?:слов\b|words?\b)",
                      instruction, re.IGNORECASE)
    return int(match[1]) if match else None


def markdown_word_count(text):
    text = CITATION_GROUP.sub("", text)
    return sum(any(char.isalnum() for char in token) for token in text.split())


def market_writing_instruction(instruction, results):
    limit = article_word_limit(instruction)
    if not limit:
        return MARKET_INSTRUCTION
    reserved = max(markdown_word_count(render_market_analyses("", results, lang)) for lang in ("ru", "en"))
    allowed = max(1, (limit - reserved) * 4 // 5)
    return (f"{MARKET_INSTRUCTION} The output limit includes the program's table. "
            f"Keep your own Markdown to {allowed} words or fewer, counting the heading, numerals and any table cells. "
            "Use a compact comparison for the other requested figures, with source IDs, and a short conclusion.")


def candle_level_article(article, tools, language, question):
    """Render price-level studies whose cited evidence consists of OHLCV and its schedule."""
    with tools.lock:
        hourly = [record for record in tools.records
                  if record["name"] == "market_data" and record.get("result", {}).get("interval") == "1h"]
        sources = dict(tools.sources)
    studies = {}
    candle_ids = set()
    for record in hourly:
        result = record["result"]
        candle_ids.add(result["source_id"])
        if "rule" not in result:
            continue
        if schedule := result.get("session_schedule_id"):
            candle_ids.add(schedule)
        args, rule = record["arguments"], result["rule"]
        key = (args["symbol"].upper(), args["start"], args["end"], rule["session"], rule["lower"],
               rule["upper"], rule["rebound_pct"], rule.get("next_hours", 2))
        studies.setdefault(key, result)
    if not studies:
        return None
    candle_urls = {urlsplit(sources[sid]["url"])[:3] for sid in candle_ids}
    cited = cited_source_ids(article)
    if any(urlsplit(sources[sid]["url"])[:3] not in candle_urls for sid in cited & sources.keys()):
        return None

    ru = language == "ru"
    heading = "# Проверка ценовой зоны по часовым свечам" if ru else "# Hourly price-zone study"
    attribution = ("Свечи показывают цену и суммарный объём. Для вывода о том, кто покупал и удерживал ли "
                   "кто-либо цену, нужны отдельные данные о сделках с идентификацией участников или раскрытие, "
                   "подтверждающее их действия." if ru else
                   "Candles show price and aggregate volume. Identifying a buyer or establishing that anyone "
                   "held the price requires attributed trade records or a disclosure confirming their actions.")
    # Diagnostic calls can change a session or horizon. An explicit condition in the question governs the answer.
    question = question.casefold()
    main_session = re.search(r"\b(?:основн\w* (?:торгов\w* )?сесси\w*|main (?:trading )?session)\b", question)
    other_sessions = re.search(r"\b(?:(?:утренн|вечерн|расширенн|дополнительн)\w* сесси\w*|"
                               r"(?:morning|evening|extended|after-hours) (?:trading )?session)\b", question)
    words = {"один": 1, "два": 2, "три": 3, "четыре": 4, "пять": 5, "шесть": 6, "семь": 7, "восемь": 8,
             "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8}
    horizons = {int(token) if token.isdecimal() else words.get(token) for token in re.findall(
        r"\b(?:следующ\w*|ближайш\w*|next|following)\s+(\w+)\s+(?:ч(?:ас\w*)?|hours?)\b", question)}
    horizons.discard(None)
    if main_session and not other_sessions:
        studies = {key: result for key, result in studies.items() if key[3] == "moex_main"}
    if len(horizons) == 1:
        studies = {key: result for key, result in studies.items() if key[-1] in horizons}
    if not studies:
        gap = ("В доступном расчёте использованы другие параметры торговой сессии или окна наблюдения."
               if ru else "The available calculation used a different trading session or observation window.")
        return "\n\n".join((heading, gap, attribution))
    sections = [heading]
    outcome_labels = ({"bounce": "Отскок", "break": "Пробой", "unresolved": "Неопределён"}
                      if ru else {"bounce": "Bounce", "break": "Break", "unresolved": "Unresolved"})

    def amount(value):
        text = f"{decimal(value).normalize():f}"
        return text.replace(".", ",") if ru else text

    for (symbol, start, end, session, lower, upper, rebound_pct, hours), result in studies.items():
        source = f"[{result['source_id']}]"
        schedule = f"[{result['session_schedule_id']}]" if result.get("session_schedule_id") else ""
        counts = result["counts"]
        currency = "₽" if ru and result["currency"] == "RUB" else result["currency"]
        first_hour, last_hour = result["session_bar_start_hours_msk"]
        timing = f"{first_hour:02d}:00–{last_hour:02d}:00"
        rebound = decimal(upper) * (1 + decimal(rebound_pct) / 100)
        bounces, breaks, unresolved = (counts[key] for key in ("bounce", "break", "unresolved"))
        title = f"{symbol}, {start} — {end} · {amount(lower)}–{amount(upper)} {currency}"
        section_depth = "##" if len(studies) == 1 else "###"
        if len(studies) == 1:
            sections[0] = "# " + title
        else:
            sections.append("## " + title)
        if ru:
            sections.append(f"Касаний **{len(result['contacts'])}**. Отскоков **{bounces}**, пробоев **{breaks}**, "
                            f"неопределённых исходов **{unresolved}**. {source}")
            sections.append(f"{section_depth} Как проверяли уровень")
            scope = ("Свечи основной сессии" if session == "moex_main" else "Свечи буднего расширенного окна")
            sections.append(f"{scope} начинаются в {timing} МСК. {schedule}".rstrip())
            sections.append(f"На каждый будний день берётся первое касание: предыдущее закрытие выше {amount(upper)} {currency}, "
                            f"минимум свечи не выше этой границы. В час касания и следующие {hours} ч "
                            f"закрытие от {amount(rebound)} {currency} означает отскок, а закрытие ниже "
                            f"{amount(lower)} {currency} — пробой. Учитывается первый исход внутри заданного окна. {source}")
            columns = "| Касание (МСК) | Пред. закрытие | Минимум свечи | Исход |"
        else:
            sections.append(f"**{len(result['contacts'])}** touches, **{bounces}** bounces, "
                            f"**{breaks}** breaks, **{unresolved}** unresolved. {source}")
            sections.append(f"{section_depth} How the level was tested")
            scope = "Main-session bars" if session == "moex_main" else "Weekday extended-window bars"
            sections.append(f"{scope} start at {timing} Moscow time. {schedule}".rstrip())
            sections.append(f"Each weekday uses its first touch: the prior close must be above {amount(upper)} {currency}, "
                            f"and the low at or below it. "
                            f"On the touch bar and up to {hours} hours later, the first close at or above "
                            f"{amount(rebound)} {currency} counts as a bounce and the first close below "
                            f"{amount(lower)} {currency} counts as a break, within the specified window. {source}")
            columns = "| Touch (Moscow) | Prior close | Bar low | Outcome |"
        show_closes = any(row.get("checked_closes") for row in result["contacts"])
        if show_closes:
            columns += " Закрытия в окне |" if ru else " Closes in the window |"
        table = [columns, "|" + "---|" * (4 + show_closes)]
        for row in result["contacts"]:
            at = datetime.fromisoformat(row["contact"])
            timestamp = at.strftime("%d.%m.%Y %H:%M" if ru else "%Y-%m-%d %H:%M")
            outcome = outcome_labels[row["outcome"]]
            if decision := row["decision"]:
                outcome += f" ({datetime.fromisoformat(decision['at']).strftime('%H:%M')}, {amount(decision['close'])} {currency})"
            line = (f"| {timestamp} | {amount(row['previous_close'])} {currency} | "
                    f"{amount(row['low'])} {currency} | {outcome} {source} |")
            if show_closes:
                checked = [f"{datetime.fromisoformat(bar['at']).strftime('%H:%M')} · {amount(bar['close'])} {currency}"
                           for bar in row.get("checked_closes", [])]
                line += " " + (", ".join(checked) or "—") + " |"
            table.append(line)
        if result["contacts"]:
            heading = "Касания и исходы по свечам" if ru else "Touches and observed outcomes"
            sections.append(f"{section_depth} {heading}")
            sections.append("\n".join(table))
        if unresolved and show_closes:
            # Illustrate the first unresolved window from the observed closes.
            sample = next(row for row in result["contacts"] if row["outcome"] == "unresolved")
            if closes := sample.get("checked_closes"):
                high = max(decimal(bar["close"]) for bar in closes)
                gap = rebound - high
                if gap > 0:
                    day = datetime.fromisoformat(sample["contact"]).strftime("%d.%m.%Y" if ru else "%Y-%m-%d")
                    text = (f"{day} самое высокое закрытие в окне было {amount(high)} {currency}, "
                            f"на {amount(gap)} {currency} ниже порога отскока. {source}" if ru else
                            f"On {day}, the highest close in the window was {amount(high)} {currency}, "
                            f"{amount(gap)} {currency} below the bounce threshold. {source}")
                    sections.append(text)
        if not result["contacts"]:
            sections.append(("В этом периоде не было наблюдений реакции после касания." if ru else
                             "This period contains no observed price response to a qualifying touch.") + " " + source)
    sections.extend(("## Что позволяет заключить проверка" if ru else "## What the study establishes", attribution))
    return "\n\n".join(sections)


def render_market_analyses(article, results, language):
    if not results:
        return article
    ru = language == "ru"
    blocks = []
    equities = defaultdict(list)
    cite = lambda ids: "".join(f"[{sid}]" for sid in ids)
    amount_text = lambda value: f"{Decimal(str(value)).normalize():f}"
    for result in results:
        if result["kind"] == "holding_period_return":
            equities[result["start"], result["end"], result["currency"]].append(result)
            continue
        a, b = result["start"], result["end"]
        symbol = result["symbol"].replace("-", "/")
        days, count, threshold = result["up_days"], result["count"], result["min_gain_pct"]
        heading = "Проверка дневного ряда" if ru else "Daily close analysis"
        claim = (f"**{symbol}, {a} — {b} (UTC). Найдено {count} окон** " if ru else
                 f"**{symbol}, {a} to {b} (UTC). Found {count} qualifying windows** ")
        scope = (f"Проверено {result['windows_tested']} окон из {days} повышений подряд со строгим порогом > {threshold:g}%."
                 if ru else f"Scanned {result['windows_tested']} windows of {days} consecutive up days with a strict threshold above {threshold:g}%.")
        method = ("Прирост — последнее закрытие / закрытие перед первым повышением − 1. Проверены и пересекающиеся окна."
                  if ru else "Gain = last close / close before the first increase − 1. Overlapping windows were checked.")
        table = (["| Даты повышений | Базовое закрытие | Последнее закрытие | Прирост |", "|---|---|---|---|"]
                 if ru else ["| Up dates (inclusive) | Prior close | Last close | Gain |", "|---|---|---|---|"])
        for m in result["matches"]:
            table.append(f"| {m['first_up_day']} — {m['last_up_day']} | {m['baseline_date']} ({amount_text(m['baseline_close'])}) | "
                         f"{amount_text(m['last_close'])} | {m['gain_pct']:+.2f}% {cite(m['source_ids'])} |")
        blocks.append("\n\n".join([f"## {heading}", claim + cite(result["source_ids"]), scope + " " + method]
                                  + (["\n".join(table)] if result["matches"] else [])))
    for (start, end, currency), rows in equities.items():
        heading = "Доходность от закрытия до закрытия" if ru else "Close-to-close stock returns"
        table = (["| Бумага | Закрытия, {ccy} | Дивиденды в окне | Ценовая | Полная |", "|---|---|---|---|---|"]
                 if ru else ["| Share | Closes ({ccy}) | Eligible dividends | Price return | Total return |", "|---|---|---|---|---|"])
        table[0] = table[0].format(ccy=currency)
        notes = []
        for row in rows:
            cash = row["dividends_per_share"]
            d = (f"{amount_text(cash)} {currency} {cite(row['dividend_source_ids'])}" if cash is not None else "—")
            ret = f"{row['total_return_pct']:+.2f}%" if cash is not None else "—"
            table.append(f"| {row['symbol']} | {amount_text(row['start_close'])} → {amount_text(row['end_close'])} [{row['price_source_id']}] | "
                         f"{d} | {row['price_return_pct']:+.2f}% | {ret} |")
            if cash is None:
                notes.append((f"Полная доходность {row['symbol']} требует подтверждения выплат за весь интервал." if ru else
                              f"Total return for {row['symbol']} requires cash coverage for the full window."))
            for event in row["dividend_events"]:
                amount, dt, refs = event["cash_per_share"], event.get("ex_date"), cite(event["source_ids"])
                if event["status"] == "not_approved":
                    label = "выплата не утверждена" if ru else "the proposal was not approved"
                elif event["included"]:
                    label = (f"экс-дата {dt}, выплата включена" if ru else f"ex-date {dt}, included")
                elif dt:
                    label = (f"экс-дата {dt}, выплата вне окна" if ru else f"ex-date {dt}, outside the holding window")
                else:
                    label = "предложенная выплата" if ru else "proposed distribution"
                notes.append(f"{row['symbol']} {amount_text(amount)} {currency} — {label} {refs}.")
        text = (f"{start} — {end}, основная сессия. Ценовая = (P₁ − P₀) / P₀, полная = (P₁ + D − P₀) / P₀. "
                "Учитываются утверждённые дивиденды после входа и до конца окна, без налогов, комиссий и реинвестирования."
                if ru else f"{start} to {end}, regular session. Price return = (P₁ − P₀) / P₀, total return = (P₁ + D − P₀) / P₀. "
                "Cash entitlement is measured after entry through the last date, before taxes and fees, without reinvestment.")
        blocks.append("\n\n".join([f"## {heading}", text, "\n".join(table)] + ([" ".join(notes)] if notes else [])))
    heading = "# Анализ рынка" if ru else "# Market analysis"
    return insert_checked_sections(article, blocks, heading)
