"""Conservative date checks. Missing dates stay unknown, never become verified."""
from datetime import date, datetime, timedelta, timezone
import re
from urllib.parse import parse_qs, urlsplit

MOSCOW = timezone(timedelta(hours=3))
MONTHS = {name: i + 1 for i, name in enumerate([
    "января", "февраля", "марта", "апреля", "мая", "июня", "июля", "августа",
    "сентября", "октября", "ноября", "декабря"])}
DATE_TEXT = r"\d{1,2}(?:\.\d{1,2}\.\d{4}|\s+(?:" + "|".join(MONTHS) + r")\s+\d{4})"
ENGLISH_MONTHS = {name: i for i, name in enumerate(
    "january february march april may june july august september october november december".split(), 1)}


def requested_dates(question):
    """Extract explicit dates, using a shared year only when it is unambiguous."""
    dates = set()
    text = question.casefold()
    ru_months, en_months = "|".join(MONTHS), "|".join(ENGLISH_MONTHS)
    try:
        for y, m, d in re.findall(r"\b(\d{4})-(\d{2})-(\d{2})\b", text):
            dates.add(date(int(y), int(m), int(d)))
        for d, m, y in re.findall(r"\b(\d{1,2})\.(\d{1,2})\.(\d{4})\b", text):
            dates.add(date(int(y), int(m), int(d)))
        for m, d, y in re.findall(rf"\b({en_months})\s+(\d{{1,2}}),?\s+(\d{{4}})\b", text):
            dates.add(date(int(y), ENGLISH_MONTHS[m], int(d)))
        mentions = re.findall(rf"\b(\d{{1,2}})\s+({ru_months})(?:\s+(\d{{4}}))?\b", text)
        years = {str(d.year) for d in dates} | {year for _, _, year in mentions if year}
        common = next(iter(years)) if len(years) == 1 else None
        for day, month, year in mentions:
            if year or common:
                dates.add(date(int(year or common), MONTHS[month], int(day)))
        if common:
            for first, last, month in re.findall(rf"\b(\d{{1,2}})\s*(?:по|[-–—])\s*(\d{{1,2}})\s+({ru_months})\b", text):
                dates.update(date(int(common), MONTHS[month], int(day)) for day in (first, last))
    except ValueError:
        return set()
    return dates


def visible_publication_date(document):
    """Read explicit publication markers, not arbitrary forecast dates in prose."""
    text = (document.get("title", "") + "\n" + document.get("text", "")[:1800]).replace("\\", "")
    patterns = [
        r"(?im)(?:опубликовано|дата публикации|published(?: on)?)\s*[:—-]?\s*(" + DATE_TEXT + r")",
        r"(?im)^\s*(" + DATE_TEXT + r")(?:\s*(?:г\.)?\s*[, ]\s*\d{1,2}:\d{2})?\s*$",
        # A dated publication label appended to a search title, as in VZ's index.
        r"(?im)[—-]\s*(" + DATE_TEXT + r")\s*,\s*\d{1,2}:\d{2}\s*[•|]",
    ]
    for pattern in patterns:
        match = re.search(pattern, text)
        if not match:
            continue
        value = match[1].lower()
        try:
            if "." in value:
                return datetime.strptime(value, "%d.%m.%Y").replace(tzinfo=MOSCOW)
            day, month, year = value.split()
            return datetime(int(year), MONTHS[month], int(day), tzinfo=MOSCOW)
        except (ValueError, KeyError):
            continue
    return None


def timestamp(value):
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=MOSCOW)


class TimePolicy:
    def __init__(self, as_of=None):
        self.cutoff = timestamp(as_of)
        if as_of is not None and self.cutoff is None:
            raise ValueError("Invalid evidence cutoff")

    def check_observation(self, value):
        observed = date.fromisoformat(value)
        if self.cutoff and observed > self.cutoff.astimezone(MOSCOW).date():
            raise ValueError("after_cutoff: requested observation " + value)

    def assess(self, document):
        url = urlsplit(document.get("url", ""))
        query = parse_qs(url.query)
        # Historical API captures are observations, not publication archives.
        # A company's reporting period is not proof that a mutable web page was
        # published then. Only numerical API captures use observation_end as date.
        observation = document.get("observation_end") if document.get("retrieval_level") == "structured_api" else None
        if not observation and url.hostname == "iss.moex.com":
            observation = query.get("till", [None])[0]
        if not observation and "/XML_daily.asp" in url.path:
            try:
                observation = datetime.strptime(query["date_req"][0], "%d/%m/%Y").date().isoformat()
            except (ValueError, KeyError):
                pass
        if not observation and url.hostname in {"cbr.ru", "www.cbr.ru"} and "/hd_base/keyrate" in url.path.lower():
            try:
                observation = datetime.strptime(query["UniDbQuery.To"][0], "%d.%m.%Y").date().isoformat()
            except (ValueError, KeyError):
                pass
        if observation:
            stamp = timestamp(observation)
            basis = "historical_observation_not_publication_archive"
        else:
            stamp = timestamp(document.get("published_at") or document.get("date"))
            basis = "declared_publication_date" if document.get("published_at") else "search_provider_date_unverified"
            visible = visible_publication_date(document)
            if visible:
                stamp, basis = visible, "visible_publication_marker"
            if url.hostname in {"cbr.ru", "www.cbr.ru"}:
                match = re.match(r"(\d{8})_(\d{6})", query.get("file", [""])[0])
                if match:
                    try:
                        stamp = datetime.strptime("".join(match.groups()), "%d%m%Y%H%M%S").replace(tzinfo=MOSCOW)
                        basis = "cbr_release_filename"
                    except ValueError:
                        pass
                decision = re.search(r"/dir_decisions/rsd_(\d{4}-\d{2}-\d{2})", url.path)
                if decision:
                    stamp, basis = timestamp(decision[1]), "cbr_decision_url"
        if stamp is None:
            return {"temporal_status": "unknown", "date_basis": "no_reliable_date",
                    "temporal_limit": "Retrieved now; publication availability at cutoff is not established"}
        future = bool(self.cutoff and stamp > self.cutoff)
        return {"temporal_status": "after_cutoff" if future else "within_cutoff",
                "source_date": stamp.isoformat(), "date_basis": basis}

    def query(self, text):
        if not self.cutoff:
            return text[:128]
        # Day filtering is only a retrieval aid; source checks still apply.
        end = self.cutoff.astimezone(MOSCOW).date() + timedelta(days=1)
        explicit = re.findall(r"\bbefore:(\d{4}-\d{2}-\d{2})", text)
        for value in explicit:
            try:
                end = min(end, date.fromisoformat(value))
            except ValueError:
                pass
        text = re.sub(r"\bbefore:\S+", "", text).strip()
        suffix = " before:" + end.isoformat()
        return text[:128-len(suffix)].rstrip() + suffix
