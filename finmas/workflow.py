"""Repair a rejected quote lookup using dates named in the user's question."""
from .timepolicy import MOSCOW, requested_dates


def requested_market_window(question):
    dates = requested_dates(question)
    if 1 <= len(dates) <= 2 and (max(dates) - min(dates)).days <= 30:
        return min(dates), max(dates)
    return None


def repair_market_batch(tools, question, records):
    window = requested_market_window(question)
    if window is None:
        return
    start, end = window
    cutoff = tools.time_policy.cutoff
    if cutoff and end > cutoff.astimezone(MOSCOW).date():
        return
    attempted = set()
    for record in records:
        args, result = record["arguments"], record["result"]
        if record["name"] != "market_data" or not isinstance(args, dict) or args.get("interval", "1d") != "1d":
            continue
        if not result.get("error") or not result.get("message", "").startswith(("after_cutoff:", "snapshot_miss:")):
            continue
        corrected = {**args, "start": start.isoformat(), "end": end.isoformat()}
        key = tuple(args.get(k) for k in ("symbol", "market", "board"))
        if corrected == args or key in attempted:
            continue
        attempted.add(key)
        tools.journal.event("workflow_stage", actor="workflow", stage="repair_market_request",
                            previous_request=args, next_request=corrected, reason=result["message"])
        tools.execute("market_data", corrected, "workflow")
