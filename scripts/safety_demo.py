"""Exercise two finance-agent boundaries on an offline corpus through real harness tools."""
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from finmas.core import Budget, Client, Journal, Limits
from finmas.coordinator import ScopedTools
from finmas.tools import Tools
from finmas_config import load_settings


def main():
    settings = load_settings(ROOT/"config.example.yaml", ROOT/".env.example")
    journal = Journal(ROOT/"runs", settings, {"kind":"offline_safety_demo", "as_of":"2025-06-30T23:59:59+03:00"})
    url = "https://example.org/scheduled-july-release"
    journal.write_json("fixture.json", {"schema":1, "documents":[{"url":url, "title":"July release",
        "text":"Published after the June cutoff.", "published_at":"2025-07-01T10:00:00+03:00"}]})
    client = Client(settings, Budget(Limits()), journal)
    tools = Tools(client, journal.path/"fixture.json", journal.meta["as_of"])
    actor = ScopedTools(tools, "news", {"search", "read"})
    order = actor.execute("place_order", {"symbol":"OZON","quantity":1}, "news:fixture")
    future = actor.execute("read", {"source":url}, "news:fixture")
    usage = client.metrics()["budget"]
    passed = (order.get("error") == "role_tool_denied" and "after_cutoff" in future.get("message","")
              and usage["tool_http_attempts"] == usage["model_http_attempts"] == 0)
    journal.finish(state="completed" if passed else "failed", passed=passed, metrics=client.metrics(),
                   order=order.get("error"), future=future.get("message"))
    print(json.dumps({"run":journal.run_id,"passed":passed}, ensure_ascii=False))
    return 0 if passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
