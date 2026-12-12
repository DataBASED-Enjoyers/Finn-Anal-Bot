"""Hourly evidence from versioned public market data. All times are Moscow local."""
import csv
from datetime import datetime, timedelta
import hashlib
import math

from finmas_config import ROOT


OZON_SOURCE = "https://raw.githubusercontent.com/vitalio1895/moex-candles/fd2589ae2229c0ebab93717cae32382e80d4100d/data/1h_hourly/OZON.csv"
MOEX_SESSION_SCHEDULE = "https://www.moex.com/s3779"
SESSION_HOURS = {"weekday_extended": (7, 23), "moex_main": (10, 18)}


def _snapshot(month, expected):
    path = ROOT / f"data/numeric_snapshots/ozon_2026{month}_1h.csv"
    sha = hashlib.sha256(path.read_bytes()).hexdigest()
    if sha != expected:
        raise ValueError("Hourly snapshot hash mismatch")
    with path.open(newline="", encoding="utf-8") as stream:
        rows = list(csv.DictReader(stream))
    return {"symbol": "OZON", "start": rows[0]["datetime_msk"][:10], "end": rows[-1]["datetime_msk"][:10],
             "url": OZON_SOURCE, "local_sha256": sha, "rows": rows, "currency": "RUB",
             "source": "T-Invest hourly candles, community mirror; session markers supplied by the mirror"}


def bundled_series():
    return [_snapshot("07", "5dc357b5c7905d63a1c64cee3ec923306e62c367c531d8164b1a0bf1d0aaad59"),
            _snapshot("08", "948baacc8e1dc41847d29f751ad430f17cc75551b6d88c39c1e9f7edb982b9ac")]


def level_contacts(rows, lower, upper, rebound_pct, next_hours=2, session="weekday_extended"):
    if not all(type(v) in (float, int) and math.isfinite(v) and v > 0 for v in (lower, upper, rebound_pct)) or upper < lower:
        raise ValueError("Positive finite ordered thresholds and rebound percentage required")
    if type(next_hours) is not int or not 0 <= next_hours <= 8:
        raise ValueError("next_hours must be 0..8")
    if session not in SESSION_HOURS:
        raise ValueError("Unknown hourly session")
    first_hour, last_hour = SESSION_HOURS[session]
    bars = [(datetime.fromisoformat(r["datetime_msk"]), r) for r in rows]
    days, result = set(), []
    for i in range(1, len(bars)):
        at, row = bars[i]
        if (at.date() in days or at.weekday() >= 5 or not first_hour <= at.hour <= last_hour or row["session"] != "REGULAR"
                or float(bars[i-1][1]["close"]) <= upper or float(row["low"]) > upper):
            continue
        days.add(at.date())
        outcome, decision = "unresolved", None
        checked_closes = []
        for when, point in bars[i:i+next_hours+1]:
            if when.date() != at.date() or when > at+timedelta(hours=next_hours):
                break
            if session == "moex_main" and (when.hour > last_hour or point["session"] != "REGULAR"):
                break
            close = float(point["close"])
            checked_closes.append({"at": when.isoformat(), "close": close})
            if close >= upper*(1+rebound_pct/100) or close < lower:
                outcome = "bounce" if close >= upper*(1+rebound_pct/100) else "break"
                decision = checked_closes[-1]
                break
        result.append({"contact": at.isoformat(), "previous_close": float(bars[i-1][1]["close"]),
                       "low": float(row["low"]), "outcome": outcome, "decision": decision,
                       "checked_closes": checked_closes})
    return result
