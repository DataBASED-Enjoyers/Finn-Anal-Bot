"""Regression cases from the real failed runs; only local scripted HTTP is used."""
from io import BytesIO
import json
from pathlib import Path
import unittest
from unittest.mock import patch

import test_runtime as fixtures
import test_coordinator as helpers
from finmas.coordinator import Coordinator
from finmas.core import Budget, Client, Journal, Limits, ProviderError
from finmas.evidence import evidence_view
from finmas.pipeline import run_research
from finmas.tools import Tools


class HarnessFixTests(unittest.TestCase):
    def setUp(self):
        self.fx = fixtures.RuntimeTests()
        self.fx.setUp()
        self.addCleanup(self.fx.doCleanups)
        self.fx.settings.runtime["limits"].update(model_calls=10, model_http_attempts=12, output_tokens=12000)

    def tools(self, documents):
        corpus = self.fx.root / "long-documents.json"
        corpus.write_text(json.dumps({"schema": 1, "documents": documents}))
        client = Client(self.fx.settings, Budget(Limits()), Journal(self.fx.runs, self.fx.settings, {}))
        return Tools(client, corpus=corpus)

    def test_long_report_tail_can_be_searched_and_read_without_losing_stored_text(self):
        body = "General report introduction. " * 4000 + "\nNVIDIA FY2022 total deferred tax assets 1408 million.\n"
        tools = self.tools([{"url": "https://example.org/annual", "title": "Annual report", "text": body}])
        result = tools.search("NVIDIA FY2022 deferred tax assets")
        self.assertIn("1408", result["results"][0]["text"])
        read = tools.read("S1", focus="NVIDIA FY2022 deferred tax assets")
        self.assertIn("1408", read["text"])
        self.assertEqual(tools.sources["S1"]["text"], body)

    def test_frozen_pdf_preserves_page_access_after_page_40(self):
        body = "\n\n".join(f"[Page {i}]\nTeaching table page {i}." for i in range(1, 46))
        tools = self.tools([{"url": "https://example.org/annual.pdf", "title": "Annual",
                            "retrieval_level": "extracted_pdf", "text": body}])
        read = tools.read("https://example.org/annual.pdf", page=45)
        self.assertIn("Teaching table page 45", read["text"])
        linked = tools.read("https://example.org/annual.pdf#page=45")
        self.assertIn("Teaching table page 45", linked["text"])
        self.assertTrue(tools.sources["S1"]["discovered_url"].endswith("#page=45"))
        excerpt = self.tools([{"url": "https://example.org/annual.pdf#page=45", "title": "Selected row",
                               "retrieval_level": "curated_primary_facts", "text": "Revenue in 2024: 250."}])
        self.assertIn("2024: 250", excerpt.read("https://example.org/annual.pdf#page=45")["text"])

    def test_live_pdf_extracts_beyond_page_40(self):
        from pypdf import PdfWriter
        pdf, data = PdfWriter(), BytesIO()
        for _ in range(45):
            pdf.add_blank_page(width=100, height=100)
        pdf.write(data)
        tools = self.tools([])
        tools.corpus = None
        with patch.object(tools.client, "request", return_value=data.getvalue()), \
             patch("pypdf._page.PageObject.extract_text", return_value="Teaching financial table"):
            read = tools.read("https://example.org/annual.pdf", page=45)
        self.assertIn("[Page 45]", read["text"])

    def test_failed_fetch_uses_direct_html_without_losing_table_columns(self):
        tools = self.tools([])
        tools.corpus = None
        html = "<title>Teaching balance</title><script>noise</script><table><tr><th>Year</th><th>Assets</th></tr><tr><td>2022</td><td>2598.8</td></tr></table>"
        with patch.object(tools.client, "request", side_effect=[ProviderError("http_error", "Fetch failed", 404), html]) as request:
            read = tools.read("https://example.org/balance")
        self.assertIn("2022 | 2598.8", read["text"])
        self.assertNotIn("noise", read["text"])
        self.assertEqual(request.call_args.kwargs["kind"], "public")
        self.assertFalse(request.call_args.kwargs["retry"])
        self.assertTrue(request.call_args.kwargs["public_source"])

    def test_final_view_keeps_later_sources_nonempty_and_prioritizes_owned_evidence(self):
        sources = [{"id": f"S{i}", "text": f"Source {i}. " + "Context " * 1100,
                    "retrieval_level": "full_page"} for i in range(1, 21)]
        sources[-1]["observed_excerpts"] = ["Old opening " * 1000,
            "The decisive debt reconciliation figure is 67933 million RUB."]
        view = evidence_view(sources, "debt reconciliation 67933", preferred_ids=["S20"])
        self.assertTrue(all(s["text"] for s in view))
        self.assertLessEqual(sum(len(s["text"]) for s in view), 24000)
        self.assertIn("67933", view[-1]["text"])
        self.assertGreater(len(sources[0]["text"]), 4000)

    def test_normalized_ids_keep_dependencies_and_final_call(self):
        tools = self.tools([{"url": "https://example.org/notice", "title": "Notice",
                            "text": "A teaching notice.", "retrieval_level": "full_page"}])
        coordinator = Coordinator(tools.client, tools, "Research the notice", None, "en")
        calls = [helpers.task("issuer.reports.fy2025", "reports", "issuer.revenue", calls=3),
                 helpers.task("compose.report", "writer", "issuer.summary", calls=1,
                              depends_on=["issuer.reports.fy2025"])]
        seen = []
        def work(job):
            seen.append(job["task_id"])
            job["status"] = "completed"
            return coordinator.job_result(job)
        with patch.object(coordinator, "worker", side_effect=work):
            coordinator.dispatch(calls)
        self.assertEqual(seen, ["issuer-reports-fy2025", "compose-report"])
        self.assertEqual(coordinator.jobs["compose-report"]["depends_on"], ["issuer-reports-fy2025"])
        self.assertEqual(coordinator.rejections, [])

    def test_omitted_transport_fields_are_assigned_without_model_repair(self):
        tools = self.tools([])
        coordinator = Coordinator(tools.client, tools, "Research", None, "en")
        request = helpers.call("delegate_research", {"role": "reports", "goal": "Issuer annual revenue",
            "owns": ["issuer.revenue"]}, "one")
        with patch.object(coordinator, "worker", return_value={"status": "completed"}):
            result = coordinator.dispatch([request])
        self.assertNotIn("error", json.loads(result[0]["content"]))
        self.assertEqual(len(coordinator.jobs), 1)
        self.assertEqual(next(iter(coordinator.jobs.values()))["max_calls"], 3)

    def test_same_normalized_prefix_cannot_merge_two_tasks(self):
        tools = self.tools([])
        coordinator = Coordinator(tools.client, tools, "Research", None, "en")
        self.assertNotEqual(coordinator.task_id("issuer.report"), coordinator.task_id("issuer-report"))

    def test_no_delegation_keeps_public_tools_and_rejects_unavailable_assignments(self):
        tools = self.tools([])
        coordinator = Coordinator(tools.client, tools, "Research", None, "en", ablation="no-delegation")
        call = helpers.call("delegate_research", {"role": "reports", "goal": "Find issuer revenue",
                            "owns": ["issuer.revenue"]}, "attempt")
        rejected = coordinator.dispatch([call])
        self.assertIn("Delegation is disabled", rejected[0]["content"])
        self.assertFalse(coordinator.jobs)
        with patch.object(tools.client, "chat", return_value={"role": "assistant", "content": "Report"}) as chat:
            self.assertEqual(coordinator.run(), "Report")
        public_tools = {schema["function"]["name"] for schema in chat.call_args_list[0].kwargs["tools"]}
        self.assertIn("search", public_tools)
        self.assertIn("read", public_tools)
        self.assertNotIn("delegate_research", public_tools)

    def test_global_quote_worker_can_search_and_read_a_dated_table(self):
        corpus = self.fx.root / "prices.json"
        corpus.write_text(json.dumps({"schema": 1, "documents": [{"url": "https://example.org/price",
            "title": "Teaching TSLA history", "text": "Teaching TSLA close 2025-05-23 339.34 USD",
            "retrieval_level": "full_page"}]}))
        planning, received = 0, []
        def respond(data):
            nonlocal planning
            system = data["messages"][0]["content"]
            if "research coordinator and final editor" in system:
                planning += 1
                return helpers.CoordinatorTests.assistant([helpers.task("tsla.price", "quotes", "tsla.close", calls=3)]) if planning == 1 else helpers.CoordinatorTests.assistant(content="Ready")
            if "Only address your assignment" in system:
                if not data.get("tools"):
                    return helpers.CoordinatorTests.assistant(content=json.dumps({"summary": "Teaching close 339.34 USD [S1]",
                        "findings": [], "missing_evidence": [], "warnings": []}))
                tool_messages = [m for m in data["messages"] if m["role"] == "tool"]
                if not tool_messages:
                    received.append({s["function"]["name"] for s in data["tools"]})
                    return helpers.CoordinatorTests.assistant([helpers.call("search", {"query": "TSLA close 2025-05-23"}, "find")])
                return helpers.CoordinatorTests.assistant([helpers.call("read", {"source": "S1"}, "read-price")])
            if "Acquisition is finished" in data["messages"][-1].get("content", ""):
                return helpers.CoordinatorTests.assistant(content=json.dumps({"summary": "Teaching close 339.34 USD [S1]",
                    "findings": [], "missing_evidence": [], "warnings": []}))
            return helpers.CoordinatorTests.assistant(content="# Teaching price\n\n339.34 USD [S1]")
        self.fx.model_script = respond
        result = run_research(self.fx.settings, "Teaching TSLA close", "coordinated",
            "2026-10-20T23:59:59+03:00", runs_root=self.fx.runs, corpus=corpus)
        self.assertEqual(result["state"], "completed", result.get("error"))
        self.assertTrue({"search", "read"} <= received[0])
        events = (Path(result["path"]) / "events.jsonl").read_text()
        self.assertNotIn('"kind": "role_tool_denied"', events)
