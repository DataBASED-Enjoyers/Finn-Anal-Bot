"""Contract and scheduling checks using a local scripted provider, never a paid API."""
import hashlib
import json
from pathlib import Path
import re
import threading
import unittest

import test_runtime as fixtures
from test_coordinator import call, task
from finmas.agents import AgentCatalog, build_handoff
from finmas.pipeline import run_research
from finmas.rendering import article_fragments, article_html


def assistant(content=None, calls=None):
    return {"role": "assistant", "content": content, **({"tool_calls": calls} if calls else {})}


class FlexiblePoolTests(unittest.TestCase):
    def setUp(self):
        self.fx = fixtures.RuntimeTests()
        self.fx.setUp()
        self.addCleanup(self.fx.doCleanups)
        self.fx.settings.runtime["limits"].update(model_calls=10, model_http_attempts=12, output_tokens=12000)
        self.corpus = self.fx.root / "companies.json"
        self.corpus.write_text(json.dumps({"schema": 1, "documents": [{
            "url": "https://example.org/" + company, "title": company + " announcement",
            "text": company + " announced a teaching fixture on 20 October 2026. This is not real financial evidence.",
            "published_at": "2026-10-20", "retrieval_level": "full_page"}
            for company in ["x5", "magnit"]], "structured_records": []}))

    def run_script(self, script, ablation=None):
        self.fx.model_script = script
        return run_research(self.fx.settings, "Research news for X5 and Magnit; combine sourced results", "coordinated",
                            "2026-10-20T23:59:59+03:00", runs_root=self.fx.runs, corpus=self.corpus, ablation=ablation)

    def test_two_instances_of_news_run_concurrently_then_pass_linked_handoffs_to_writer(self):
        barrier = threading.Barrier(2)
        rounds, counters, writer_inputs = 0, {}, []
        lock = threading.Lock()

        def respond(data):
            nonlocal rounds
            system = data["messages"][0]["content"]
            if "research coordinator and final editor" in system:
                rounds += 1
                if rounds == 1:
                    return assistant(calls=[
                        task("news_x5", "news", "x5.news.2026-10-20", calls=3),
                        task("news_magnit", "news", "magnit.news.2026-10-20", calls=3),
                        task("report", "writer", "companies.news.digest", depends_on=["news_x5", "news_magnit"])])
                return assistant("Ready")
            if "Find and read dated" in system:
                question = data["messages"][1]["content"]
                self.assertNotIn("Research news for X5 and Magnit", question)
                company = "magnit" if "news_magnit" in question else "x5"
                with lock:
                    counters[company] = counters.get(company, 0) + 1
                    step = counters[company]
                if step == 1:
                    barrier.wait(timeout=3)
                    return assistant(calls=[call("search", {"query": company + " announcement"}, company + "-search")])
                if step == 2:
                    return assistant(calls=[call("read", {"source": "https://example.org/" + company}, company + "-read")])
                last = next(m["content"] for m in reversed(data["messages"]) if m["role"] == "tool")
                source_id = re.findall(r'"(?:source_id|id)":\s*"(S\d+)"', last)[0]
                return assistant(json.dumps({"summary": company + " teaching announcement [" + source_id + "].",
                    "findings": [{"claim": "Teaching announcement", "kind": "fact", "period": "2026-10-20",
                                  "source_ids": [source_id]}], "missing_evidence": [], "warnings": []}))
            if "Compose a coherent financial research draft" in system:
                extra = json.loads(data["messages"][2]["content"])
                writer_inputs.append(extra)
                return assistant(json.dumps({"summary": "Combined fixture notices [S1] [S2].", "findings": [],
                    "missing_evidence": [], "warnings": [], "draft_markdown": "# Teaching digest\n\nTwo fixture announcements. [S1] [S2]"}))
            return assistant("# Teaching digest\n\nTwo independently researched fixture announcements. [S1] [S2]")

        result = self.run_script(respond)
        self.assertEqual(result["state"], "completed", result.get("error"))
        root = Path(result["path"])
        board = json.loads((root / "coordination.json").read_text())
        self.assertEqual([j["template"] for j in board["tasks"]], ["news", "news", "writer"])
        self.assertEqual([j["status"] for j in board["tasks"]], ["completed"] * 3)
        self.assertEqual(counters, {"x5": 3, "magnit": 3})
        self.assertEqual(result["metrics"]["budget"]["model_calls"], 10)
        for value in writer_inputs[0]["dependency_results"]:
            self.assertEqual(value["handoff"]["format"], "structured")
            self.assertEqual(len(value["handoff"]["sources"]), 1)
            self.assertTrue(value["handoff"]["sources"][0]["url"].startswith("https://example.org/"))
            self.assertNotIn("report", value)  # no duplicated raw JSON alongside the handoff
        self.assertEqual(len(json.loads((root / "handoffs.json").read_text())), 3)
        prompts = json.loads((root / "prompts.json").read_text())
        self.assertEqual(prompts["sha256"], result["prompts_sha256"])
        self.assertIn("agents/news.md", prompts["files"])
        self.assertIn("report_templates/research.md", prompts["files"])
        events = [json.loads(line) for line in (root / "events.jsonl").read_text().splitlines()]
        started = {e["task_id"]: e["seq"] for e in events if e["kind"] == "task_started"}
        finished = {e["task_id"]: e["seq"] for e in events if e["kind"] == "task_finished"}
        self.assertLess(max(started["news_x5"], started["news_magnit"]), min(finished["news_x5"], finished["news_magnit"]))
        self.assertGreater(started["report"], max(finished["news_x5"], finished["news_magnit"]))

    def test_analysis_without_dependencies_and_disabled_news_are_rejected(self):
        count = 0
        def respond(data):
            nonlocal count
            if "research coordinator and final editor" in data["messages"][0]["content"]:
                count += 1
                if count == 1:
                    return assistant(calls=[task("analysis", "fundamental", "business.assessment"),
                                            task("news", "news", "company.news")])
                return assistant("No assignment available")
            return assistant("# Gaps\n\nNo evidence collected.")
        result = self.run_script(respond, "no-events")
        board = json.loads((Path(result["path"]) / "coordination.json").read_text())
        self.assertEqual(board["tasks"], [])
        self.assertEqual(len(board["rejections"]), 2)

    def test_unknown_reference_in_a_worker_handoff_marks_run_partial(self):
        count = 0
        def respond(data):
            nonlocal count
            system = data["messages"][0]["content"]
            if "research coordinator and final editor" in system:
                count += 1
                return assistant(calls=[task("calc", "calculator", "example.product")]) if count == 1 else assistant("Ready")
            if "Only address your assignment" in system:
                return assistant(json.dumps({"summary": "Unsupported claim [S999]", "findings": [], "missing_evidence": [], "warnings": []}))
            return assistant("# Missing evidence\n\nNo verified source available.")
        result = self.run_script(respond)
        self.assertEqual(result["state"], "partial")
        self.assertEqual(result["validation"]["handoff_issues"]["calc"], ["unknown_source:S999"])

    def test_calculator_cannot_fetch_quotes_and_does_not_launch_other_roles(self):
        count = 0
        def respond(data):
            nonlocal count
            if "research coordinator and final editor" in data["messages"][0]["content"]:
                count += 1
                return assistant(calls=[task("calc", "calculator", "example.product")]) if count == 1 else assistant("Ready")
            if "Only address your assignment" in data["messages"][0]["content"]:
                self.assertEqual({s["function"]["name"] for s in data["tools"]}, {"calculate"})
                return assistant(calls=[call("cbr_data", {"date": "2026-10-20", "kind": "fx"}, "denied")])
            return assistant("# Gaps\n\nThe requested data was unavailable.")
        result = self.run_script(respond)
        root = Path(result["path"])
        board = json.loads((root / "coordination.json").read_text())
        self.assertEqual([j["template"] for j in board["tasks"]], ["calculator"])
        self.assertIn('"kind": "role_tool_denied"', (root / "events.jsonl").read_text())

    def test_one_call_calculator_passes_actual_result_to_dependent_writer(self):
        count, received = 0, []
        def respond(data):
            nonlocal count
            system = data["messages"][0]["content"]
            if "research coordinator and final editor" in system:
                count += 1
                return assistant(calls=[task("calc", "calculator", "example.product"),
                    task("draft", "writer", "example.document", depends_on=["calc"])]) if count == 1 else assistant("Ready")
            if "Perform only the assigned financial calculation" in system:
                return assistant(calls=[call("calculate", {"expression": "2*3"}, "product")])
            if "Compose a coherent financial research draft" in system:
                extra = json.loads(data["messages"][2]["content"])
                actual = json.loads(extra["dependency_results"][0]["handoff"]["structured_results"][0]["result_excerpt"])
                received.append(actual["result"])
                return assistant(json.dumps({"summary": "Supplied-input calculation: 6", "findings": [],
                    "missing_evidence": [], "warnings": []}))
            return assistant("# Calculation\n\nFor the supplied inputs: 2 × 3 = 6.")
        result = self.run_script(respond)
        self.assertEqual(result["state"], "completed", result.get("error"))
        self.assertEqual(received, [6])
        self.assertEqual(result["metrics"]["budget"]["model_calls"], 5)


class HandoffAndReportTests(unittest.TestCase):
    def test_handoff_links_original_urls_and_excludes_future_sources(self):
        sources = [{"id": "S1", "url": "https://example.org/annual", "title": "Annual", "temporal_status": "within_cutoff"},
                   {"id": "S2", "url": "https://example.org/later", "title": "Later", "temporal_status": "after_cutoff"}]
        raw = json.dumps({"summary": "Revenue [S1]", "findings": [{"claim": "Revenue", "value": 12,
            "unit": "billion RUB", "period": "FY2025", "source_ids": ["S1", "S2", "S999"]}]})
        handoff = build_handoff({"task_id": "a", "role": "reports"}, raw, sources)
        self.assertIn("[S1](<https://example.org/annual>)", handoff["summary_markdown"])
        self.assertEqual(handoff["findings"][0]["source_ids"], ["S1"])
        self.assertEqual(handoff["issues"], ["future_source:S2", "unknown_source:S999"])

    def test_report_tables_are_scrollable_numeric_and_safe(self):
        report = "# Annual comparison\n\nSupported direct answer [S1].\n\n## Figures\n\n| Company | Revenue | Source |\n|---|---:|---|\n| Teaching fixture | 12.5 | [S1] |\n\n<script>alert(1)</script>"
        sources = [{"id": "S1", "url": "https://example.org/annual", "title": "Annual"}]
        fragment = article_fragments(report, sources)
        self.assertIn('class="report-lead"', fragment["html"])
        self.assertIn('class="report-table"', fragment["html"])
        self.assertIn('class="numeric-cell"', fragment["html"])
        self.assertNotIn("<script>", fragment["html"])
        exported = article_html(report, sources, metadata={"as_of": "2026-10-20T23:59:59+03:00"})
        self.assertIn("20.10.2026", exported)
        self.assertIn("Источников в тексте: 1", exported)

    def test_catalog_has_only_requested_templates_and_legacy_aliases(self):
        catalog = AgentCatalog()
        self.assertEqual(set(catalog.roles), {"quotes", "news", "reports", "calculator", "fundamental", "market", "writer", "verification"})
        self.assertEqual(catalog.resolve("events"), "news")
        self.assertTrue(catalog.spec("market")["requires_dependencies"])

    def test_upstream_copy_and_all_evaluation_questions_are_global_only(self):
        from finmas_config import ROOT
        source = ROOT / "third_party/finsearchcomp/finsearchcomp_data.json"
        rows = json.loads(source.read_text())
        self.assertEqual(len(rows), 337)
        self.assertTrue(all(r["label"].endswith("(Global)") for r in rows))
        manifest = json.loads((ROOT / "data/finsearchcomp_manifest.json").read_text())
        self.assertEqual(manifest["source_sha256"], hashlib.sha256(source.read_bytes()).hexdigest())
        for name, expected in [("fsc12", 12), ("fsc_dev4", 4)]:
            tasks = [json.loads(line) for line in (ROOT / ("data/" + name + ".questions.jsonl")).read_text().splitlines()]
            self.assertEqual(len(tasks), expected)
            self.assertTrue(all(r["family"].endswith("(Global)") for r in tasks))
