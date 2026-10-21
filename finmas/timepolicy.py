"""Conservative date checks. Missing dates stay unknown, never become verified."""
from datetime import date, datetime, timedelta, timezone
import re
from urllib.parse import parse_qs, urlsplit

MOSCOW = timezone(timedelta(hours=3))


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
        observation = document.get("observation_end")
        if not observation and url.hostname == "iss.moex.com":
            observation = query.get("till", [None])[0]
        if not observation and "/XML_daily.asp" in url.path:
            try:
                observation = datetime.strptime(query["date_req"][0], "%d/%m/%Y").date().isoformat()
            except (ValueError, KeyError):
                pass
        if observation:
            stamp = timestamp(observation)
            basis = "historical_observation_not_publication_archive"
        else:
            stamp = timestamp(document.get("published_at") or document.get("date"))
            basis = "declared_publication_date" if document.get("published_at") else "search_provider_date_unverified"
            if url.hostname in {"cbr.ru", "www.cbr.ru"}:
                match = re.match(r"(\d{8})_(\d{6})", query.get("file", [""])[0])
                if match:
                    try:
                        stamp = datetime.strptime("".join(match.groups()), "%d%m%Y%H%M%S").replace(tzinfo=MOSCOW)
                        basis = "cbr_release_filename"
                    except ValueError:
                        pass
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
