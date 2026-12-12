import json
from pathlib import Path
from threading import RLock
from dataclasses import replace
import unittest
from unittest.mock import Mock, patch

from finmas.comparisons import PLAN_TOOL, read_rows
from finmas.core import Budget, BudgetExceeded, Limits
from finmas.coordinator import Coordinator
from finmas.experiments import seeded_numeric_records
from finmas.pipeline import revise_candidate, run_research
from test_coordinator import call, task
import test_runtime as fixtures
from finmas_config import Settings


class HandoffAndComparisonTests(unittest.TestCase):
    def setUp(self):
        self.fx = fixtures.RuntimeTests()
        self.fx.setUp()
        self.addCleanup(self.fx.doCleanups)

    @staticmethod
    def answer(text=None, calls=None):
        return {"role": "assistant", "content": text, **({"tool_calls": calls} if calls else {})}

    def corpus(self, name, documents=(), records=()):
        path = self.fx.root / name
        path.write_text(json.dumps({"schema": 1, "documents": list(documents),
                                    "structured_records": list(records)}), encoding="utf-8")
        return path

    def test_calculation_waits_for_both_issuer_workers_and_renders_sourced_rows(self):
        docs = [{"url": "https://example.org/" + issuer.lower(), "title": issuer + " 10-K US GAAP",
                 "published_at": "2025-02-12", "retrieval_level": "curated_primary_facts",
                 "text": "USD, fiscal year, total assets, total liabilities\n2023,300," + amount}
                for issuer, amount in [("Acme", "150"), ("Other", "120")]]
        corpus = self.corpus("issuers.json", docs)
        def respond(payload):
            system = payload["messages"][0]["content"]
            messages = payload["messages"]
            if "research coordinator and final editor" in system:
                if any(m["role"] == "tool" for m in messages):
                    return self.answer("Ready")
                plan = call(PLAN_TOOL, {"metric": "liability_to_assets", "issuers": ["Acme", "Other"],
                                       "first_year": 2023, "last_year": 2023, "depends_on": ["acme", "other"]}, "join")
                return self.answer(calls=[plan, task("acme", "reports", "acme.assets"),
                                          task("other", "reports", "other.assets")])
            if "Only address your assignment" in system:
                issuer = "acme" if messages[1]["content"].startswith("Question: acme") else "other"
                return self.answer(calls=[call("read", {"source": "https://example.org/" + issuer}, "filing")])
            return self.answer("# Acme and Other\n\nThe periods and accounting definitions are aligned.")
        self.fx.model_script = respond
        result = run_research(self.fx.settings, "Compare 2023 liabilities/assets for Acme and Other", "coordinated",
                              "2025-06-23T23:59:59+03:00", "en", self.fx.runs, corpus=corpus)
        self.assertEqual(result["state"], "completed", result.get("error"))
        p = Path(result["path"])
        events = [json.loads(line) for line in (p / "events.jsonl").read_text(encoding="utf-8").splitlines()]
        joined = next(e for e in events if e["kind"] == "comparison_started")
        self.assertEqual(len([e for e in events if e["kind"] == "task_finished" and e["seq"] < joined["seq"]]), 2)
        checks = json.loads((p / "financial_comparisons.json").read_bytes())
        self.assertEqual(checks[0]["rows"][0]["gap_pp"], 10)
        self.assertEqual({r["line"] for r in checks[0]["rows"][0]["operands"]}, {"2023,300,150", "2023,300,120"})
        for name in ["first_candidate.md", "draft.md"]:
            text = (p / name).read_text(encoding="utf-8")
            self.assertIn("+10.00", text)
            self.assertIn("50.00% [S", text)
            self.assertIn("40.00% [S", text)
            self.assertEqual(text.count("Liabilities-to-assets ratio by fiscal year"), 1)
            self.assertLess(text.index("The periods and accounting definitions are aligned."),
                            text.index("Liabilities-to-assets ratio by fiscal year"))

    def test_unadjusted_quarterly_series_requires_declared_period_and_gaap(self):
        source = {"id": "S1", "title": "Example GAAP", "temporal_status": "within_cutoff",
                  "retrieval_level": "curated_primary_facts", "text_sha256": "sha",
                  "text": "USD, fiscal quarter, revenue, gross profit\n2023Q1,200,45"}
        self.assertEqual(read_rows(source, "quarterly_gross_margin")["2023Q1"]["numerator"], 45)
        self.assertFalse(read_rows({**source, "temporal_status": "after_cutoff"}, "quarterly_gross_margin"))
        self.assertFalse(read_rows({**source, "text": "TTM " + source["text"]}, "quarterly_gross_margin"))
        self.assertFalse(read_rows({**source, "text": "Non-GAAP " + source["text"]}, "quarterly_gross_margin"))

    def test_comparison_can_retry_after_parallel_workers_use_ordinary_search_quota(self):
        budget = Budget(Limits(search_calls=2, tool_calls=4))
        budget.take_tool(PLAN_TOOL)
        self.assertTrue(budget.hold_comparison_search())
        budget.take_tool("search")
        budget.take_tool("read")
        with self.assertRaises(BudgetExceeded):
            budget.take_tool("search")
        with self.assertRaises(BudgetExceeded):
            budget.take_tool("read")
        budget.take_tool("search", comparison_search=True)
        self.assertEqual(budget.snapshot()["search_calls"], 2)
        self.assertEqual(budget.snapshot()["tool_calls"], 4)

    def test_revision_receives_handoffs_and_verified_values_after_empty_candidate(self):
        tools, client = Mock(), Mock()
        tools.lock, tools.sources = RLock(), {}
        client.agent_catalog.report_instruction = "write the answer"
        client.agent_catalog.common = "common"
        client.settings.params = {}
        client.settings.model_identity.return_value = {"documented_version": "fixture"}
        client.final_finish_reasons = {"coordinator": "length"}
        context = {"coordination": {"tasks": [{"task_id": "acme"}]},
                   "shared_structured_results": [{"result_json_excerpt": '{"result":10}'}],
                   "checked_calculations": [{"status": "checked", "rows": [{"source_ids": ["S1", "S2"]}]}]}
        def repaired(*args, **kwargs):
            self.assertTrue(kwargs["disable_thinking"])
            body = json.loads(args[0][-1]["content"])
            self.assertEqual(body["research_state"], context)
            client.final_finish_reasons["coordinator"] = "stop"
            return {"content": "# Rebuilt"}
        client.chat.side_effect = repaired
        text = revise_candidate(client, tools, "Compare the issuers", "", "coordinator", True, research_context=context)
        self.assertEqual(text, "# Rebuilt")

    def test_unavailable_reviewer_tries_author_revision_and_retains_valid_fallback(self):
        tools, client = Mock(), Mock()
        tools.lock = RLock()
        tools.sources = {"S1": {"id":"S1", "url":"https://example.org/notice", "text":"Published filing",
                                "temporal_status":"within_cutoff", "retrieval_level":"full_page"}}
        client.agent_catalog.common = "common"
        client.agent_catalog.report_instruction = "write the answer"
        client.settings.params = {}
        client.settings.model_identity.return_value = {}
        client.budget = Budget(Limits())
        candidate = "# Report\n\nThe filing was published [S1]."
        corrected = "# Report\n\nThe filing was published in February [S1]."
        context = {"coordination": {"tasks": []}}
        for revision, expected, retained in (
            (corrected, corrected, None),
            ("The report asserted an unknown citation [S9].", candidate, "revision_degraded_citations"),
            ("The filing was published in February.", candidate, "revision_degraded_citations"),
            (None, candidate, "revision_failed"),
        ):
            with self.subTest(revision=revision):
                client.reset_mock()
                client.final_finish_reasons = {"coordinator": "stop"}

                def respond(messages, *, actor, **kwargs):
                    if actor == "candidate_reviewer":
                        client.final_finish_reasons[actor] = "length"
                        return {"content": "Incomplete critique"}
                    self.assertEqual(actor, "coordinator")
                    editor_context = json.loads(messages[-1]["content"])
                    self.assertNotIn("independent_review", editor_context)
                    self.assertEqual(editor_context["research_state"], context)
                    if revision is None:
                        raise BudgetExceeded("model_calls_reserved_for_final")
                    return {"content": revision}

                client.chat.side_effect = respond
                text = revise_candidate(client, tools, "Verify the filing", candidate, "coordinator", True,
                                        research_context=context)
                self.assertEqual(text, expected)
                self.assertEqual([call.kwargs["actor"] for call in client.chat.call_args_list],
                                 ["candidate_reviewer", "coordinator"])
                self.assertEqual(client.final_finish_reasons["coordinator"], "stop")
                if retained:
                    self.assertTrue(any(call.args == ("candidate_retained",) and call.kwargs["reason"] == retained
                                        for call in client.journal.event.call_args_list))

    def test_delivered_acceptance_can_keep_sourced_candidate_without_revision(self):
        tools, client = Mock(), Mock()
        tools.lock = RLock()
        tools.sources = {"S1": {"id": "S1", "url": "https://example.org/filing", "text": "Published filing"}}
        client.budget = Budget(Limits())
        client.final_finish_reasons = {"coordinator": "stop", "candidate_reviewer": "stop"}
        client.chat.return_value = {"content": "ACCEPT"}
        candidate = "# Report\n\nThe filing was published [S1]."
        self.assertEqual(revise_candidate(client, tools, "Verify the filing", candidate, "coordinator", True,
                                          research_context={"coordination": {"tasks": []}}), candidate)
        client.chat.assert_called_once()

    def test_custom_report_format_still_gets_a_bounded_writer(self):
        corpus = self.corpus("notice.json", [{"url":"https://example.org/notice", "title":"Notice",
                             "text":"Filing delivered", "published_at":"2025-01-02", "retrieval_level":"full_page"}])
        def respond(payload):
            if payload.get("tools"):
                if any(m["role"] == "tool" for m in payload["messages"]):
                    return self.answer("Ready")
                return self.answer(calls=[call("search", {"query":"Notice"}, "filing")])
            return self.answer("# Filing\n\nFiling delivered [S1].")
        self.fx.model_script = respond
        settings = replace(self.fx.settings, params={**self.fx.settings.params, "thinking":{"type":"enabled"}})
        with patch.object(Settings, "model_identity", return_value={"documented_version":"fixture"}):
            result = run_research(settings, "Verify a filing", "coordinated", "2026-10-20T23:59:59+03:00",
                                  runs_root=self.fx.runs, corpus=corpus,
                                  output_instruction="Give a concise article under 120 words.")
        self.assertEqual(result["state"], "completed", result.get("error"))
        writer = [body for _, body, _ in self.fx.observed if not body.get("tools")][-1]
        self.assertEqual(writer["thinking"], {"type":"disabled"})
        self.assertIn("under 120 words", writer["messages"][0]["content"])

    def test_truncated_note_keeps_only_evidence_from_completed_tool_calls(self):
        truncated = {"issues":["worker_output_truncated"], "summary":"broken memo", "findings":[{"claim":"incomplete"}],
                     "warnings":["written after truncation"], "source_ids":["S1"],
                     "structured_results":[{"name":"calculate","arguments":{"expression":"2+2"},"result":{"result":4}}]}
        clean = Coordinator.compact_handoff(truncated)
        self.assertEqual(clean["findings"], [])
        self.assertEqual(clean["summary"], "")
        self.assertEqual(clean["source_ids"], ["S1"])
        self.assertEqual(json.loads(clean["structured_results"][0]["result_excerpt"])["result"], 4)

    def test_fixed_workflow_repairs_market_request_before_writing(self):
        corpus = self.corpus("quotes.json", records=seeded_numeric_records())
        def respond(payload):
            if payload.get("tools"):
                return self.answer(calls=[call("market_data", {"symbol": "SBER", "start": "2026-10-19",
                                                               "end": "2026-10-21"}, "prices")])
            return self.answer("# Close\n\n293.45 [S1]")
        self.fx.model_script = respond
        result = run_research(self.fx.settings, "Как изменилась цена с 19 по 20 октября 2026 года?", "workflow",
                              "2026-10-20T23:59:59+03:00", runs_root=self.fx.runs, corpus=corpus)
        self.assertEqual(result["state"], "completed", result.get("error"))
        events = [json.loads(line) for line in (Path(result["path"]) / "events.jsonl").read_text(encoding="utf-8").splitlines()]
        repairs = [e for e in events if e.get("stage") == "repair_market_request"]
        self.assertEqual(len(repairs), 1)
        self.assertEqual(repairs[0]["next_request"]["end"], "2026-10-20")
        self.assertEqual(result["metrics"]["budget"]["model_calls"], 2)

    def test_uncited_note_is_flagged_and_suppressed_without_failing_supported_article(self):
        corpus = self.corpus("notice.json", [{"url": "https://example.org/notice", "title": "Notice",
                             "text": "Filing delivered", "published_at": "2025-01-02", "retrieval_level": "full_page"}])
        def respond(payload):
            messages = payload["messages"]
            system = messages[0]["content"]
            if "research coordinator and final editor" in system:
                if any(m["role"] == "tool" for m in messages):
                    self.assertNotIn("unsubstantiated assertion", json.dumps(messages))
                    return self.answer("Ready")
                return self.answer(calls=[task("notice", "reports", "acme.notice", calls=2)])
            if "Only address your assignment" in system:
                if payload.get("tools"):
                    return self.answer(calls=[call("read", {"source": "https://example.org/notice"}, "notice")])
                return self.answer(json.dumps({"summary": "unsubstantiated assertion",
                    "findings": [{"claim": "Filing delivered", "source_ids": ["S1"]},
                                 {"claim": "unsubstantiated assertion", "source_ids": []}]}))
            self.assertNotIn("unsubstantiated assertion", json.dumps(messages))
            return self.answer("# Filing\n\nThe filing was delivered [S1].")
        self.fx.model_script = respond
        result = run_research(self.fx.settings, "Verify a filing", "coordinated", "2026-10-20T23:59:59+03:00",
                              runs_root=self.fx.runs, corpus=corpus)
        self.assertEqual(result["state"], "completed", result.get("error"))
        self.assertEqual(result["validation"]["handoff_issues"], {"notice": ["uncited_finding"]})
        self.assertFalse(result["validation"]["protocol_passed"])
