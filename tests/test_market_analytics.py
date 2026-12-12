from datetime import date, timedelta
from decimal import Decimal
import json
from pathlib import Path
import unittest
from unittest.mock import patch

from finmas.hourly import MOEX_SESSION_SCHEDULE, OZON_SOURCE
from finmas.market_analysis import candle_level_article, cash_entitlements, market_results, up_windows
from finmas.pipeline import revise_candidate, run_research
from finmas.timepolicy import requested_dates
import test_runtime as fixtures


class MarketAnalyticsTests(unittest.TestCase):
    def test_blackboard_renders_only_checked_candle_evidence_before_and_after_review(self):
        fixture = fixtures.RuntimeTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        fixture.settings.runtime["candidate_review"] = True

        def draft(coordinator):
            args = {
                "symbol": "OZON", "start": "2026-07-01", "end": "2026-07-31", "interval": "1h",
                "level_test": {"lower": 2690, "upper": 2720, "rebound_pct": 1, "session": "moex_main", "next_hours": 2},
            }
            data = coordinator.tools.execute("market_data", args, "coordinator")
            self.assertEqual(data["counts"], {"bounce": 0, "break": 0, "unresolved": 1})
            for alternative in ({"session": "weekday_extended"}, {"next_hours": 1}):
                coordinator.tools.execute("market_data", {**args, "level_test": {**args["level_test"], **alternative}},
                                          "coordinator")
            coordinator.client.final_finish_reasons["coordinator"] = "stop"
            return f"# OZON\n\nПокупатель удержал цену. [{data['source_id']}]"

        with patch("finmas.coordinator.Coordinator.run", draft), patch(
            "finmas.pipeline.revise_candidate", return_value="# OZON\n\nБот удерживал уровень. [S2]"
        ) as review:
            result = run_research(fixture.settings, "По свечам OZON проверь касание в основной сессии и следующие два часа.",
                                  "coordinated", "2026-12-10T23:59:59+03:00", "ru", fixture.runs, ablation="review-3600")
        self.assertEqual(result["state"], "completed", result.get("error"))
        review.assert_called_once()
        self.assertTrue(review.call_args.kwargs["candle_evidence_review"])
        self.assertNotIn("удержал цену", review.call_args.args[3])
        path = Path(result["path"])
        markdown = (path / "draft.md").read_text(encoding="utf-8")
        self.assertEqual((path / "first_candidate.md").read_text(encoding="utf-8"), markdown)
        self.assertNotIn("удержал цену", markdown)
        self.assertNotIn("Бот удерживал", markdown)
        self.assertIn("22.07.2026 17:00 | 2777 ₽ | 2718,5 ₽ | Неопределён", markdown)
        self.assertIn("2747,2 ₽", markdown)
        self.assertIn("17:00 · 2729 ₽, 18:00 · 2747 ₽", markdown)
        self.assertIn("на 0,2 ₽ ниже порога отскока", markdown)
        self.assertNotIn("19:00 · 2760,5 ₽", markdown)
        self.assertIn("идентификацией участников", markdown)
        self.assertNotIn("расширенного окна", markdown)
        self.assertEqual(markdown.count("22.07.2026 17:00"), 1)
        self.assertEqual(set(result["validation"]["cited_source_ids"]), {"S1", "S2"})
        export = (path / "article.html").read_text(encoding="utf-8")
        self.assertIn(MOEX_SESSION_SCHEDULE, export)
        self.assertIn(OZON_SOURCE, export)

    def test_independent_candle_review_uses_a_short_verdict_and_only_cited_evidence(self):
        fixture = fixtures.RuntimeTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        fixture.settings.params.update(thinking={"type": "enabled"}, reasoning_effort="low")
        tools = fixture.make_tools()
        source_id = tools.register("https://example.org/quotes", text="One main-session contact.",
                                   retrieval_level="structured_api")
        tools.register("https://example.org/control", text="Unused longer observation window.")
        candidate = f"# Main session\n\nOne contact. [{source_id}]"
        client = tools.client
        client.final_finish_reasons["coordinator"] = "stop"
        fixture.model_script = lambda _: {"role": "assistant", "content": "ACCEPT"}
        with patch.object(fixture.settings, "model_identity", return_value={"documented_version": "fixture"}):
            answer = revise_candidate(client, tools, "Check two hours.", candidate, "coordinator", True,
                                      research_context={"coordination": {"memo": "Unused note"}},
                                      review_output_cap=3600, candle_evidence_review=True)
        self.assertEqual(answer, candidate)
        requests = [body for path, body, _ in fixture.observed if path == "/chat/completions"]
        self.assertEqual(len(requests), 1)
        self.assertEqual(requests[0]["thinking"], {"type": "disabled"})
        self.assertNotIn("reasoning_effort", requests[0])
        self.assertEqual(requests[0]["max_tokens"], 3600)
        review_input = json.loads(requests[0]["messages"][-1]["content"])
        self.assertNotIn("research_state", review_input)
        self.assertEqual(review_input["candidate"], candidate)
        self.assertEqual([entry["id"] for entry in review_input["observed_evidence"]], [source_id])
        self.assertEqual(client.budget.snapshot()["held_tail_tokens"], 0)
        review = json.loads((tools.journal.path / "candidate_review.json").read_bytes())
        self.assertEqual((review["status"], review["critique"], review["finish_reason"]),
                         ("delivered", "ACCEPT", "stop"))

    def test_candle_renderer_preserves_a_report_with_independent_cited_evidence(self):
        fixture = fixtures.RuntimeTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        tools = fixture.make_tools(as_of="2026-12-10T23:59:59+03:00")
        data = tools.execute("market_data", {
            "symbol": "OZON", "start": "2026-07-01", "end": "2026-07-31", "interval": "1h",
            "level_test": {"lower": 2690, "upper": 2720, "rebound_pct": 1},
        })
        announcement = tools.register("https://example.org/disclosure", "Issuer disclosure", "A disclosed buyback.",
                                      published_at="2026-08-01")
        self.assertIsNone(candle_level_article(f"Both observations [{data['source_id']}] and disclosure [{announcement}]",
                                               tools, "en", "Compare the level and the issuer's announcement."))

    def test_price_streaks_are_overlapping_strict_and_require_prior_day(self):
        first = date(2025, 1, 1)
        closes = {first + timedelta(days=i): close for i, close in
                  enumerate((100, 110, 120, 133, 144, 144, 160))}
        matches = up_windows(closes, first + timedelta(days=1), first + timedelta(days=6), 2, 20)
        self.assertEqual([(r["first_up_day"],r["last_up_day"]) for r in matches],
                         [("2025-01-03", "2025-01-04")])
        with self.assertRaisesRegex(ValueError, "missing date 2025-01-01"):
            up_windows({day:p for day,p in closes.items() if day != first},
                       first + timedelta(days=1), first + timedelta(days=6), 2, 20)
        with self.assertRaisesRegex(ValueError, "missing date 2025-01-03"):
            up_windows({day:p for day,p in closes.items() if day != date(2025, 1, 3)},
                       first + timedelta(days=1), first + timedelta(days=6), 2, 20)
        overlapping = up_windows(closes, first + timedelta(days=1), first + timedelta(days=6), 2, 18)
        self.assertEqual([r["first_up_day"] for r in overlapping],
                         ["2025-01-02", "2025-01-03", "2025-01-04"])

    def test_entitlement_is_open_at_entry_and_closed_at_exit(self):
        ledger = {"start":"2025-01-01","end":"2025-01-31","events":[
            {"status":"confirmed","cash_per_share":10,"ex_date":"2025-01-10"},
            {"status":"confirmed","cash_per_share":20,"ex_date":"2025-01-20"},
            {"status":"confirmed","cash_per_share":30,"ex_date":"2025-01-21"},
            {"status":"not_approved","cash_per_share":40,"proposed_record_date":"2025-01-15"}]}
        cash, events = cash_entitlements(ledger, "2025-01-10", "2025-01-20")
        self.assertEqual(cash, Decimal(20))
        self.assertEqual([e["included"] for e in events], [False, True, False, False])
        self.assertIsNone(cash_entitlements(ledger,"2024-12-31","2025-01-20")[0])
        with self.assertRaisesRegex(ValueError,"effective ex-date"):
            cash_entitlements({**ledger,"events":[{"status":"not_approved","cash_per_share":40,
                                                   "ex_date":"2025-01-15"}]},
                              "2025-01-10","2025-01-20")

    def test_exact_market_window_parsing(self):
        en = "Use January 1, 2023 through May 20, 2025."
        ru = "Рассчитай от закрытия 9 января до закрытия 30 декабря 2025 года."
        self.assertEqual(requested_dates(en), {date(2023,1,1), date(2025,5,20)})
        self.assertEqual(requested_dates(ru), {date(2025,1,9), date(2025,12,30)})

    def test_workflow_attaches_a_checked_streak_across_two_frozen_chunks(self):
        fixture = fixtures.RuntimeTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        docs = []
        for n, actual in enumerate(("2025-01-01,100\n2025-01-02,112\n2025-01-03,125",
                                     "2025-01-04,130\n2025-01-05,130")):
            docs.append({"url":f"https://api.exchange.coinbase.com/products/ETH-USD/candles?chunk={n}",
                         "title":f"Coinbase ETH/USD {n}", "retrieval_level":"structured_api",
                         "published_at":"2025-01-06",
                         "text":"Spot ETH/USD. One UTC candle per row. Date,close_USD\n" + actual})
        frozen = fixture.root / "frozen.json"
        frozen.write_text(json.dumps({"schema":1,"documents":docs}),encoding="utf-8")
        def respond(request):
            self.assertTrue(any("checked_market_analytics" in (row.get("content") or "") for row in request["messages"]))
            if not request.get("tools") and "Return a shorter complete version" not in request["messages"][0]["content"]:
                return {"role": "assistant", "content": "# ETH/USD\n\n" + "verbose " * 200}
            return {"role":"assistant","content":"# ETH/USD\n\nScope is the venue's daily UTC closes."}
        fixture.model_script = respond
        r = run_research(fixture.settings,
                         "Use ETH/USD daily closing prices from January 2, 2025 to January 5, 2025. "
                         "Find every consecutive increase for 3 days with cumulative gain greater than 20%.",
                         "workflow", "2025-01-06T23:59:59+00:00", "en", fixture.runs, corpus=frozen,
                         output_instruction="At most 180 words. Provide the result with its citation.")
        self.assertEqual(r["state"],"completed",r.get("error"))
        p = Path(r["path"])
        calc = json.loads((p/"market_analytics.json").read_bytes())[0]
        self.assertEqual(calc["price_rows"],5)
        self.assertEqual(calc["count"],1)
        self.assertEqual(set(calc["matches"][0]["source_ids"]),{"S1","S2"})
        self.assertEqual(r["validation"]["market_report_word_limit"],180)
        self.assertLessEqual(r["validation"]["market_report_word_count"],180)
        journal = (p/"events.jsonl").read_text(encoding="utf-8")
        self.assertIn("market_report_format_repair",journal)
        for file in ("first_candidate.md","draft.md"):
            text = (p/file).read_text(encoding="utf-8")
            self.assertIn("2025-01-02 — 2025-01-04",text)
            self.assertIn("+30.00%",text)

    def test_equity_return_joins_closes_and_declared_dividends(self):
        fixture = fixtures.RuntimeTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        tools = fixture.make_tools()
        docs = [{"url":f"https://example.org/{key}","title":key,"text":text,
                 "published_at":"2025-03-01","retrieval_level":"curated_primary_facts"}
                for key,text in [("prices","Regular closes 40 and 50"),("dividends","Confirmed 4 ₽ payable per ordinary share")]]
        data = {"currency":"RUB","price_basis":"unadjusted","same_share_basis":True,"aliases":["Example"],
                "close_source_url":docs[0]["url"],"closes":[{"date":"2025-01-01","close":40},
                                                         {"date":"2025-02-01","close":50}],
                "dividends":{"currency":"RUB","start":"2025-01-01","end":"2025-02-01","source_urls":[docs[1]["url"]],
                             "events":[{"status":"confirmed","cash_per_share":4,"ex_date":"2025-01-20"}]}}
        tools.corpus = {"documents":docs,"structured_records":[
            {"name":"equity_close_series","arguments":{"symbol":"EXMP","board":"TQBR","session":"REGULAR"},"value":data}]}
        result = tools.execute("holding_period_return", {"symbol":"EXMP","start":"2025-01-01","end":"2025-02-01"})
        self.assertEqual((result.get("price_return_pct"), result.get("total_return_pct")),(25,35))
        self.assertEqual(len(market_results(tools)),1)
        self.assertIn("Both exact session closes", tools.execute(
            "holding_period_return",{"symbol":"EXMP","start":"2025-01-03","end":"2025-02-01"})["message"])
        data["dividends"] = None
        no_dividend_evidence = tools.execute("holding_period_return", {"symbol":"EXMP","start":"2025-01-01","end":"2025-02-01"})
        self.assertIsNone(no_dividend_evidence["total_return_pct"])
