import contextlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
from pathlib import Path
import socket
import ssl
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
import urllib.error
import urllib.request
import yaml

from finmas_config import load_settings
from finmas.core import Budget, BudgetExceeded, Client, Journal, Limits, cache_accounting
from finmas.experiments import evaluate_batch, numeric_grade, prepare_corpus, run_benchmark, seeded_numeric_records
from finmas.net import classify_network_error
from finmas.pipeline import article_html, run_research, validate_citations
from finmas.server import make_server
from finmas.tools import Tools, calculate, safe_url
from finmas.timepolicy import TimePolicy


class RuntimeTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.observed, self.fail_model = [], False
        self.early_ready = self.truncate_research = self.truncate_final = False
        self.model_script = None
        owner = self

        class API(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_POST(self):
                data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                owner.observed.append((self.path, data, self.headers.get("Authorization")))
                status = 200
                if self.path == "/chat/completions":
                    if owner.fail_model:
                        status, response = 500, {"error": "fixture-provider-failure"}
                    else:
                        system = data["messages"][0]["content"]
                        if owner.model_script is not None:
                            message = owner.model_script(data)
                        elif "blind evaluator" in system:
                            content = json.dumps({"task_correct": True, "facts_score": 4, "citations_score": 4,
                                "numeric_values": {"revenue_2025": 4642.034, "revenue_growth": 18.8},
                                "critical_errors": [], "reason": "protocol fixture"})
                            message = {"role": "assistant", "content": content}
                        elif data.get("tools") and not owner.early_ready and not any(m["role"] == "tool" for m in data["messages"]) and "researcher_memos" not in data["messages"][-1].get("content", ""):
                            message = {"role": "assistant", "content": None, "tool_calls": [
                                {"id": "fixture-search", "type": "function", "function": {
                                    "name": "search", "arguments": '{"query":"X5 revenue annual report"}'}}]}
                        else:
                            message = {"role": "assistant", "content": "# Fixture research\n\nX5 revenue: 4642.034 billion RUB. [S1]\n\nProtocol test, not a measured model result."}
                        truncated = not message.get("tool_calls") and (owner.truncate_research if data.get("tools") else owner.truncate_final)
                        response = {"model": "fixture-returned-model", "choices": [{"message": message, "finish_reason": "length" if truncated else "stop"}],
                            "usage": {"prompt_tokens": 100, "prompt_cache_hit_tokens": 80, "prompt_cache_miss_tokens": 20, "completion_tokens": 20}}
                elif self.path == "/v1/tools/search":
                    response = {"results": [{"title": "X5 Annual report", "url": "https://example.org/x5",
                        "summary": "X5 revenue annual report: 4642.034 billion RUB", "date": "2026-03-20T00:00:00Z"}]}
                elif self.path == "/v1/tools/fetch":
                    response = {"title": "X5 Annual report", "content": "X5 revenue annual report: 4642.034 billion RUB. Fixture primary page."}
                else:
                    status, response = 404, {}
                body = json.dumps(response).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        self.api = ThreadingHTTPServer(("127.0.0.1", 0), API)
        threading.Thread(target=self.api.serve_forever, daemon=True).start()
        self.addCleanup(self.api.server_close)
        self.addCleanup(self.api.shutdown)
        base = f"http://127.0.0.1:{self.api.server_port}"
        config = {"default_model": "fixture", "models": {"fixture": {
            "base_url": base, "model": "fixture-model", "api_key": "${FINMAS_TEST_KEY}",
            "timeout_seconds": 3, "params": {"thinking": {"type": "disabled"}, "max_tokens": 4096}}},
            "web": {"base_url": base, "api_key": "${FINMAS_WEB_TEST_KEY}"},
            "network": {"use_env_proxy": False},
            # Preserve the original six-call stress protocol independently of
            # the interactive defaults. Flexible-pool tests select their own cap.
            "runtime": {"limits": {"model_calls": 6, "model_http_attempts": 8,
                "tool_calls": 12, "search_calls": 4, "read_calls": 6,
                "tool_http_attempts": 16, "output_tokens": 8000}}}
        self.config_path = self.root / "config.yaml"
        self.config_path.write_text(yaml.safe_dump(config))
        (self.root / ".env").write_text("FINMAS_TEST_KEY=fixture-private-model-key\nFINMAS_WEB_TEST_KEY=fixture-private-web-key\n")
        self.settings = load_settings(self.config_path)
        self.runs = self.root / "runs"

    def make_tools(self, corpus=None, as_of=None):
        journal = Journal(self.runs, self.settings, {"fixture": True})
        return Tools(Client(self.settings, Budget(Limits()), journal), corpus, as_of)

    def test_journal_retries_atomic_replacement_when_windows_reader_is_open(self):
        journal = Journal(self.runs, self.settings, {"state": "queued"})
        target = journal.path / "run.json"
        original_replace = Path.replace
        sharing_error = PermissionError("File is in use")
        sharing_error.winerror = 5
        observed = []

        def replace(temporary, destination):
            observed.append(json.loads(destination.read_text(encoding="utf-8"))["state"])
            if len(observed) == 1:
                raise sharing_error
            return original_replace(temporary, destination)

        with patch.object(Path, "replace", replace):
            journal.write_json("run.json", {"state": "running"})
        self.assertEqual(observed, ["queued", "queued"])
        self.assertEqual(json.loads(target.read_text(encoding="utf-8"))["state"], "running")
        self.assertFalse(target.with_suffix(".json.tmp").exists())

    def test_early_readiness_still_gets_a_separate_full_final_call(self):
        self.early_ready = True
        result = run_research(self.settings, "X5 report", "single", runs_root=self.runs)
        calls = [body for path, body, _ in self.observed if path == "/chat/completions"]
        self.assertEqual([c["max_tokens"] for c in calls], [900, 4096])
        self.assertTrue(calls[0].get("tools"))
        self.assertNotIn("tools", calls[-1])
        self.assertEqual(result["validation"]["final_finish_reason"], "stop")

    def test_truncated_readiness_can_recover_in_final_answer(self):
        self.truncate_research = True
        result = run_research(self.settings, "X5 report", "single", runs_root=self.runs)
        self.assertEqual(result["state"], "completed", result)
        self.assertIn("single", result["truncated_actors"])
        self.assertEqual(result["validation"]["final_finish_reason"], "stop")

    def test_truncated_final_is_partial_and_has_visible_notice(self):
        self.truncate_final = True
        result = run_research(self.settings, "X5 report", "single", runs_root=self.runs)
        self.assertEqual(result["state"], "partial")
        self.assertEqual(result["validation"]["final_finish_reason"], "length")
        self.assertIn("Final answer requires review", (Path(result["path"]) / "article.html").read_text())

    def test_live_cutoff_filters_and_blocks_future_before_network(self):
        tools = self.make_tools(as_of="2025-04-25T23:59:59+03:00")
        found = tools.execute("search", {"query": "X5 report"})
        self.assertEqual(found["results"], [])
        self.assertEqual(found["excluded_after_cutoff"], 1)
        self.assertIn("before:2025-04-26", self.observed[-1][1]["query"])
        before = len(self.observed)
        for name, args in [("cbr_data", {"date": "2025-06-01", "kind": "key_rate"}),
                           ("market_data", {"symbol": "SBER", "start": "2025-04-25", "end": "2025-04-26"}),
                           ("read", {"source": "https://www.cbr.ru/press/pr/?file=06062025_133000Key.htm"})]:
            self.assertIn("after_cutoff", tools.execute(name, args)["message"])
        self.assertEqual(len(self.observed), before)

    def test_reference_pack_x5_retrieval_and_historical_cutoff(self):
        corpus = Path(__file__).resolve().parents[1] / "data/evidence_rf12_v1.json"
        tools = self.make_tools(corpus, "2025-04-25T23:59:59+03:00")
        found = tools.execute("search", {"query": "X5 Банк России ставка 2025"})
        self.assertGreater(found["excluded_after_cutoff"], 0)
        self.assertTrue(found["results"])
        self.assertTrue(all(s["temporal_status"] != "after_cutoff" for s in found["results"]))
        self.assertFalse(any("2026" in s.get("published_at", "") for s in found["results"]))
        tools_now = self.make_tools(corpus, "2026-10-20T23:59:59+03:00")
        x5 = tools_now.execute("search", {"query": "X5"})
        self.assertTrue(any("x5.ru" in s["url"] for s in x5["results"]))
        gaz = tools_now.execute("search", {"query": "Газпром дивиденды"})["results"][0]
        self.assertEqual(gaz["retrieval_level"], "official_search_excerpt")
        self.assertEqual(gaz["direct_access_status"], "timeout")
        self.assertEqual(len(self.observed), 0)

    def test_pdf_no_text_is_an_explicit_read_error(self):
        from pypdf import PdfWriter
        from unittest.mock import patch
        writer, raw = PdfWriter(), io.BytesIO()
        writer.add_blank_page(width=100, height=100)
        writer.write(raw)
        tools = self.make_tools()
        with patch.object(tools.client, "request", return_value=raw.getvalue()):
            result = tools.execute("read", {"source": "https://example.org/scanned.pdf"})
        self.assertIn("pdf_no_extractable_text", result["message"])

    def test_cbr_filename_date_beats_unverified_provider_date(self):
        policy = TimePolicy("2025-04-25T23:59:59+03:00")
        source = {"url": "https://www.cbr.ru/press/pr/?file=06062025_133000key.htm", "date": "2025-04-01"}
        assessment = policy.assess(source)
        self.assertEqual(assessment["temporal_status"], "after_cutoff")
        self.assertEqual(assessment["date_basis"], "cbr_release_filename")
        self.assertEqual(policy.assess({"url": "https://example.org/"})["temporal_status"], "unknown")
        query = policy.query("x" * 110 + " before:2024-12-31")
        self.assertLessEqual(len(query), 128)
        self.assertTrue(query.endswith("before:2024-12-31"))

    def test_fetched_short_page_replaces_long_search_text_without_downgrade(self):
        tools = self.make_tools()
        sid = tools.register("https://example.org/source#1", "Search title", "long snippet " * 80,
                             retrieval_level="search_summary")
        same = tools.register("https://example.org/source", "Fetched title", "Actual short page",
                              retrieval_level="full_page")
        self.assertEqual(sid, same)
        self.assertEqual(tools.sources[sid]["text"], "Actual short page")
        tools.register("https://example.org/source#2", "Another result", "new long snippet " * 100,
                       retrieval_level="search_summary")
        self.assertEqual(tools.sources[sid]["text"], "Actual short page")
        self.assertEqual(tools.sources[sid]["retrieval_level"], "full_page")
        self.assertNotIn("search_summary", tools.evidence()[0])

    def test_cbr_table_window_beyond_cutoff_does_not_use_ancient_index_date(self):
        policy = TimePolicy("2025-04-25T23:59:59+03:00")
        source = {"url": "https://cbr.ru/eng/hd_base/KeyRate/?UniDbQuery.From=01.01.2022&UniDbQuery.To=17.06.2025#1",
                  "date": "2021-12-31T16:00:00Z", "text": "25.04.2024 | 16.00"}
        self.assertEqual(policy.assess(source)["temporal_status"], "after_cutoff")

    def test_visible_publication_overrides_bad_index_date_but_not_forecast(self):
        policy = TimePolicy("2025-04-25T23:59:59+03:00")
        bad = {"url": "https://example.org/2010/432100.html", "date": "2010-09-12",
               "title": "Unrelated old headline - 25 июля 2025, 13:33 • Новости дня", "text": "A later event"}
        self.assertEqual(policy.assess(bad)["temporal_status"], "after_cutoff")
        forecast = {"url": "https://example.org/plan", "date": "2025-04-25",
                    "text": "Следующее заседание запланировано на 6 июня 2025 года."}
        self.assertEqual(policy.assess(forecast)["temporal_status"], "within_cutoff")

    def test_future_cbr_decision_url_overrides_old_provider_date(self):
        policy = TimePolicy("2025-04-25T23:59:59+03:00")
        source = {"url": "https://cbr.ru/rbr/dir_decisions/rsd_2025-06-06_20_01", "date": "2025-04-01"}
        self.assertEqual(policy.assess(source)["temporal_status"], "after_cutoff")
        self.assertEqual(policy.assess(source)["date_basis"], "cbr_decision_url")

    def test_read_quarantines_future_page_discovered_after_search(self):
        from unittest.mock import patch
        tools = self.make_tools(as_of="2025-04-25T23:59:59+03:00")
        sid = tools.register("https://example.org/news", "Search result", "An old search snippet " * 50,
                             date="2025-04-25", retrieval_level="search_summary")
        with patch.object(tools.client, "request", return_value={"title": "Publication", "content": "Опубликовано 26.04.2025, 10:00\nNew facts"}):
            result = tools.execute("read", {"source": sid})
        self.assertIn("after_cutoff", result["message"])
        self.assertEqual(tools.evidence(), [])
        self.assertEqual(tools.evidence(include_excluded=True)[0]["temporal_status"], "after_cutoff")
        self.assertEqual(validate_citations("[" + sid + "]", tools.evidence(True))["future_source_ids"], [sid])

    def test_frozen_fragment_url_can_be_read_by_canonical_source_id(self):
        corpus = self.root / "fragment-corpus.json"
        corpus.write_text(json.dumps({"schema": 1, "documents": [{"url": "https://example.org/x5#1", "title": "X5", "text": "X5 revenue"}]}))
        tools = self.make_tools(corpus)
        result = tools.execute("search", {"query": "X5"})
        sid = result["results"][0]["id"]
        self.assertEqual(tools.execute("read", {"source": sid})["text"], "X5 revenue")

    def test_judge_gets_all_citations_and_force_keeps_grades_and_total_cost(self):
        corpus = self.root / "review-corpus.json"
        corpus.write_text(json.dumps({"schema": 1, "task_ids": ["RF05"], "documents": [
            {"url": "https://example.org/x5", "title": "X5 revenue", "text": "X5 revenue 4642.034"}]}))
        with contextlib.redirect_stdout(io.StringIO()):
            batch = run_benchmark(self.settings, "rf12", ["RF05"], ["workflow"], 1, self.runs, corpus)
        item = json.loads((batch / "batch.json").read_text())["results"][0]
        run_dir = self.runs / item["run_id"]
        sources = [{"id": "S" + str(i), "url": "https://example.org/doc/" + str(i), "title": "Evidence", "text": "X5 evidence " + str(i)} for i in range(1, 21)]
        (run_dir / "sources.json").write_text(json.dumps(sources))
        run = json.loads((run_dir / "run.json").read_text())
        run["validation"]["cited_source_ids"] = [s["id"] for s in sources]
        (run_dir / "run.json").write_text(json.dumps(run))
        (run_dir / "draft.md").write_text("All evidence: " + " ".join("[" + s["id"] + "]" for s in sources))
        with contextlib.redirect_stdout(io.StringIO()):
            evaluate_batch(self.settings, batch, self.runs)
        old = (run_dir / "grade.json").read_bytes()
        grade = json.loads(old)
        self.assertEqual(len(grade["cited_source_ids_supplied"]), 20)
        self.assertEqual(grade["rubric_version"], "whole_answer_v2")
        with contextlib.redirect_stdout(io.StringIO()):
            evaluate_batch(self.settings, batch, self.runs, force=True)
        archived = list((run_dir / "grade_history").glob("*.json"))
        self.assertEqual(len(archived), 1)
        self.assertEqual(archived[0].read_bytes(), old)
        summary = json.loads((batch / "summary.json").read_text())
        self.assertAlmostEqual(summary["rows"][0]["known_total_judge_cost_usd"], 2 * grade["cost_usd"])

    def test_three_architectures_http_tool_roundtrip_redaction(self):
        for mode in ["workflow", "single", "mas"]:
            result = run_research(self.settings, "X5 revenue annual report", mode, runs_root=self.runs)
            self.assertEqual(result["state"], "completed", result)
            self.assertTrue((Path(result["path"]) / "article.html").exists())
            self.assertTrue(result["validation"]["has_citations"])
            self.assertLessEqual(result["metrics"]["budget"]["model_calls"], 6)
            self.assertEqual(result["metrics"]["known_cache_hit_fraction"], 0.8)
            for path in Path(result["path"]).glob("*"):
                text = path.read_text()
                self.assertNotIn("fixture-private-model-key", text)
                self.assertNotIn("fixture-private-web-key", text)
        model_calls = [body for path, body, _ in self.observed if path == "/chat/completions"]
        with_tool_results = [b for b in model_calls if any(m["role"] == "tool" for m in b["messages"])]
        self.assertTrue(with_tool_results)
        for body in with_tool_results:
            call_ids = {c["id"] for m in body["messages"] if m["role"] == "assistant" for c in m.get("tool_calls", [])}
            self.assertTrue(all(m["tool_call_id"] in call_ids for m in body["messages"] if m["role"] == "tool"))

    def test_atomic_budget_keeps_a_final_call_and_output(self):
        budget, results = Budget(Limits(model_calls=3, output_tokens=3000)), []
        def reserve():
            try:
                results.append(budget.reserve_model(900))
            except BudgetExceeded:
                results.append(None)
        threads = [threading.Thread(target=reserve) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(sum(v is not None for v in results), 2)
        self.assertEqual(budget.reserve_model(1500, final=True), 1200)
        with self.assertRaises(BudgetExceeded):
            budget.reserve_model(128, final=True)

    def test_cache_cost_and_unknown_usage(self):
        tools = self.make_tools()
        tools.client.chat([{"role": "system", "content": "Return article"}, {"role": "user", "content": "test"}], final=True)
        metrics = tools.client.metrics()
        self.assertAlmostEqual(metrics["cost_usd"], (80 * .006 + 20 * .3 + 20 * 1.2) / 1e6)
        self.assertAlmostEqual(metrics["known_model_cache_savings_usd"], 80 * (.3 - .006) / 1e6)
        self.assertIsNone(cache_accounting(None)["prompt_tokens"])
        bad = cache_accounting({"prompt_tokens": 100, "prompt_cache_hit_tokens": 80, "prompt_cache_miss_tokens": 50, "completion_tokens": 20})
        self.assertEqual(bad["status"], "inconsistent")
        self.assertIsNone(bad["cache_hit_fraction"])

    def test_failed_model_is_not_replayed_cost_unknown(self):
        self.fail_model = True
        result = run_research(self.settings, "test", "single", runs_root=self.runs)
        self.assertEqual(result["state"], "failed")
        self.assertEqual(result["metrics"]["model_http_attempts"], 1)
        self.assertIsNone(result["metrics"]["cost_usd"])
        self.assertEqual(result["metrics"]["budget"]["output_tokens"], 900)
        self.assertTrue((Path(result["path"]) / "events.jsonl").exists())

    def test_frozen_data_subranges_units_no_live_fallback(self):
        corpus = self.root / "corpus.json"
        corpus.write_text(json.dumps({"schema": 1, "documents": [], "structured_records": seeded_numeric_records()}))
        tools = self.make_tools(corpus)
        stock = tools.execute("market_data", {"symbol": "SBER", "start": "2026-10-20", "end": "2026-10-20"})
        self.assertEqual(stock["rows"][0]["CLOSE"], 293.45)
        self.assertEqual(stock["rows"][0]["TRADINGSESSION"], 3)
        fx = tools.execute("cbr_data", {"date": "2026-10-20", "kind": "fx", "currency": "USD"})
        self.assertEqual(fx["rubles_per_unit"], 82.8504)
        self.assertEqual(fx["nominal"], 1)
        missing = tools.execute("read", {"source": "https://example.org/missing"})
        self.assertIn("snapshot_miss", missing["message"])
        self.assertEqual(len(self.observed), 0)
        self.assertEqual(tools.client.metrics()["cost_usd"], 0)

    def test_corpus_benchmark_and_blind_judge_separation(self):
        corpus = self.root / "pilot.json"
        with contextlib.redirect_stdout(io.StringIO()):
            prepare_corpus(self.settings, "rf12", ["RF05"], corpus, self.runs)
            batch = run_benchmark(self.settings, "rf12", ["RF05"], ["workflow", "single", "mas"], 2, self.runs, corpus)
        manifest = json.loads((batch / "batch.json").read_text())
        self.assertEqual(len(manifest["results"]), 6)
        summary = json.loads((batch / "summary.json").read_text())
        self.assertTrue(all(r["quality_pass_rate"] is None for r in summary["rows"]))
        calls = len([1 for path, _, _ in self.observed if path == "/chat/completions"])
        with contextlib.redirect_stdout(io.StringIO()):
            evaluate_batch(self.settings, batch, self.runs)
        self.assertEqual(len([1 for path, _, _ in self.observed if path == "/chat/completions"]) - calls, 6)
        for path, body, _ in self.observed:
            if path == "/chat/completions" and "blind evaluator" not in body["messages"][0]["content"]:
                self.assertNotIn("numeric_checks", json.dumps(body["messages"]))
                self.assertNotIn("reference_answer", json.dumps(body["messages"]))
        before = len(self.observed)
        with contextlib.redirect_stdout(io.StringIO()):
            evaluate_batch(self.settings, batch, self.runs)
        self.assertEqual(before, len(self.observed))

    def test_web_benchmark_parallelizes_episodes_and_judging(self):
        corpus = self.root / "parallel-corpus.json"
        corpus.write_text(json.dumps({"schema": 1, "task_ids": ["RF05"], "documents": [
            {"url": "https://example.org/x5", "title": "X5 revenue", "text": "X5 revenue 4642.034"}]}))
        catalog = [{"id": "fixture", "path": str(corpus)}]
        barriers = {phase: threading.Barrier(2, timeout=2) for phase in ("solver", "judge")}
        arrivals = dict.fromkeys(barriers, 0)
        overlaps = dict.fromkeys(barriers, 0)
        lock = threading.Lock()
        real_chat = Client.chat

        def chat(client, messages, tools=None, actor="single", *args, **kwargs):
            phase = "judge" if actor == "judge" else "solver"
            with lock:
                arrivals[phase] += 1
                wait_for_peer = arrivals[phase] <= 2
            if wait_for_peer:
                try:
                    barriers[phase].wait()
                except threading.BrokenBarrierError:
                    pass
                else:
                    with lock:
                        overlaps[phase] += 1
            return real_chat(client, messages, tools, actor, *args, **kwargs)

        server = make_server(self.settings, self.runs, 0)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        base = f"http://127.0.0.1:{server.server_port}"

        def submit(payload):
            request = urllib.request.Request(base + "/api/bench", data=json.dumps(payload).encode(),
                                             headers={"Content-Type": "application/json"})
            with opener.open(request, timeout=5) as response:
                self.assertEqual(response.status, 202)
                return json.load(response)["job_id"]

        try:
            with self.assertRaises(urllib.error.HTTPError) as caught:
                submit({"workers": 13})
            self.assertEqual(caught.exception.code, 400)
            caught.exception.close()
            with patch("finmas.webserver.corpus_catalog", return_value=catalog), \
                    patch.object(Client, "chat", chat), contextlib.redirect_stdout(io.StringIO()):
                job_id = submit({"dataset": "rf12", "ids": ["RF05"], "modes": ["workflow"],
                                 "corpus": "fixture", "repeats": 3, "workers": 2, "evaluate": True})
                server.worker.shutdown(wait=True)
        finally:
            server.shutdown()
            server.server_close()
            server.worker.shutdown(wait=True)

        job = json.loads((self.runs / "jobs" / job_id / "run.json").read_bytes())
        self.assertEqual(job["state"], "completed", job.get("error"))
        self.assertEqual(job["parameters"]["workers"], 2)
        self.assertEqual(overlaps, {"solver": 2, "judge": 2})
        self.assertEqual(arrivals["judge"], 3)
        batch = self.runs / "batches" / job["result"]["batch_id"]
        manifest = json.loads((batch / "batch.json").read_bytes())
        self.assertEqual(manifest["workers"], 2)
        self.assertEqual(sorted(item["repeat"] for item in manifest["results"]), [1, 2, 3])
        summary = json.loads((batch / "summary.json").read_bytes())
        row = summary["rows"][0]
        self.assertEqual(row["avg_at_3"], 1)
        runs = [json.loads((self.runs / item["run_id"] / "run.json").read_bytes())
                for item in manifest["results"]]
        self.assertAlmostEqual(row["solver_cost_per_success_usd"],
                               sum(item["metrics"]["cost_usd"] for item in runs) / 3)

    def test_truncated_judge_is_unknown_quality_even_if_json_parses(self):
        corpus = self.root / "judge-corpus.json"
        corpus.write_text(json.dumps({"schema": 1, "task_ids": ["RF05"], "documents": [{"url": "https://example.org/x5", "title": "X5 revenue", "text": "X5 revenue 4642.034"}]}))
        with contextlib.redirect_stdout(io.StringIO()):
            batch = run_benchmark(self.settings, "rf12", ["RF05"], ["workflow"], 1, self.runs, corpus)
            self.truncate_final = True
            evaluate_batch(self.settings, batch, self.runs)
        summary = json.loads((batch / "summary.json").read_text())
        self.assertEqual(summary["rows"][0]["quality_coverage"], 0)
        self.assertIsNone(summary["rows"][0]["quality_pass_rate"])

    def test_ablations_remove_worker_or_memos(self):
        for ablation in ["no-events", "no-messages"]:
            result = run_research(self.settings, "X5 revenue annual report", "mas", runs_root=self.runs, ablation=ablation)
            self.assertEqual(result["state"], "completed")
            memos = json.loads((Path(result["path"]) / "research_memos.json").read_text())
            if ablation == "no-events":
                self.assertEqual(list(memos), ["numbers"])
            else:
                events = [json.loads(l) for l in (Path(result["path"]) / "events.jsonl").read_text().splitlines()]
                analyst = [e for e in events if e["kind"] == "http_started" and e.get("actor") == "analyst"]
                self.assertTrue(analyst)
                self.assertNotIn("researcher_memos", json.dumps(analyst[0]["payload"]))

    def test_research_chat_preserves_thread_context_cutoff_and_sources(self):
        origin = Journal(self.runs, self.settings, {"question": "Original X5 research question", "mode": "coordinated",
                         "as_of": "2026-10-20T23:59:59+03:00", "answer_language": "ru", "retrieval": "frozen",
                         "corpus_sha256": "old-corpus-no-longer-present"})
        origin.write_json("sources.json", [
            {"id": "S1", "url": "https://example.org/unrelated", "title": "Unrelated", "text": "Unrelated"},
            {"id": "S2", "url": "https://example.org/x5", "title": "X5 revenue", "text": "X5 revenue 4642.034",
             "source_date": "2026-03-20", "retrieval_level": "full_page"},
        ])
        origin.path.joinpath("draft.md").write_text("# X5 report\\n\\nOriginal reported revenue. [S2]", encoding="utf-8")
        origin.finish(state="completed", has_article=True, validation={"cited_source_ids": ["S2"]})

        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

        def call(server, path, body=None):
            request = urllib.request.Request(f"http://127.0.0.1:{server.server_port}" + path,
                                             data=json.dumps(body).encode() if body is not None else None,
                                             headers={"Content-Type": "application/json"})
            with opener.open(request, timeout=5) as response:
                return json.load(response)

        def wait_for_reply(server, run_id):
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                thread = call(server, f"/api/runs/{origin.run_id}/chat")
                if not thread["busy"] and thread["turns"][-1]["run_id"] == run_id:
                    self.assertEqual(thread["turns"][-1]["state"], "completed", thread["turns"][-1]["error"])
                    return thread
                time.sleep(.02)
            self.fail("Follow-up did not finish")

        def serve():
            server = make_server(self.settings, self.runs, 0)
            threading.Thread(target=server.serve_forever, daemon=True).start()

            def close():
                server.shutdown()
                server.server_close()
                server.worker.shutdown(wait=True)

            self.addCleanup(close)
            return server

        server = serve()
        route = f"/api/runs/{origin.run_id}/chat"
        self.assertEqual(call(server, route)["turns"], [])
        first_question = "Что подтверждает [S2]?"
        first = call(server, route, {"question": first_question, "after_run_id": origin.run_id})["run_id"]
        first_thread = wait_for_reply(server, first)
        with self.assertRaises(urllib.error.HTTPError) as stale:
            call(server, route, {"question": first_question, "after_run_id": origin.run_id})
        self.assertEqual(stale.exception.code, 409)
        stale.exception.close()
        self.assertEqual(call(server, f"/api/runs/{first}/chat"), first_thread)
        answer = call(server, f"/api/runs/{first}/article?view=chat")
        self.assertIn('data-source="S1"', answer["html"])
        self.assertNotIn("sources", answer)

        second = call(server, f"/api/runs/{first}/chat",
                      {"question": "Уточни свой предыдущий вывод", "after_run_id": first})["run_id"]
        wait_for_reply(server, second)
        reopened = call(serve(), f"/api/runs/{second}/chat")
        self.assertEqual(reopened["root_run_id"], origin.run_id)
        self.assertEqual([turn["run_id"] for turn in reopened["turns"]], [first, second])
        self.assertEqual([run["run_id"] for run in call(server, "/api/runs") if not run.get("is_recorded")],
                         [origin.run_id])
        result = json.loads((self.runs / second / "run.json").read_bytes())
        self.assertEqual(result["parent_run_id"], first)
        self.assertEqual(result["as_of"], origin.meta["as_of"])
        self.assertEqual(result["retrieval"], "frozen")
        self.assertEqual(result["mode"], "single")
        self.assertTrue(result["validation"]["has_citations"])
        payloads = [json.dumps(body, ensure_ascii=False) for path, body, _ in self.observed]
        self.assertTrue(all(path == "/chat/completions" for path, _, _ in self.observed))
        self.assertTrue(any('Original reported revenue. [S1]' in body for body in payloads))
        self.assertTrue(any(first_question in body and "Уточни свой предыдущий вывод" in body
                            and "Fixture research" in body for body in payloads))

    def test_local_status_server_readonly_and_cross_origin(self):
        before = len(self.observed)
        server = make_server(self.settings, self.runs, 0)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            base = f"http://127.0.0.1:{server.server_port}"
            with opener.open(base + "/api/health") as response:
                self.assertEqual(json.load(response)["status"], "ok")
            with opener.open(base + "/") as response:
                self.assertIn("Финансовые исследования".encode(), response.read())
            with self.assertRaises(urllib.error.HTTPError):
                opener.open(base + "/runs/../../.env")
            request = urllib.request.Request(base + "/api/runs", data=b'{"question":"hello"}',
                headers={"Content-Type": "application/json", "Origin": "https://other.example"})
            with self.assertRaises(urllib.error.HTTPError) as caught:
                opener.open(request)
            self.assertEqual(caught.exception.code, 403)
            for request, status in (
                (urllib.request.Request(base + "/api/health", headers={"Host": "other.example"}), 403),
                (urllib.request.Request(base + "/api/runs", data=b'{"question":"hello"}',
                                        headers={"Content-Type": "text/plain"}), 415),
                (urllib.request.Request(base + "/api/runs", data=b'{"question":"hello","as_of":"2024-03-01"}',
                                        headers={"Content-Type": "application/json"}), 400),
            ):
                with self.assertRaises(urllib.error.HTTPError) as denied:
                    opener.open(request)
                self.assertEqual(denied.exception.code, status)
            self.assertEqual(before, len(self.observed))
        finally:
            server.shutdown()
            server.server_close()
            server.worker.shutdown(wait=True)

    def test_arithmetic_citations_html_are_not_execution(self):
        self.assertAlmostEqual(calculate("(293.45/290.7-1)*100")["result"], .94599243206)
        for expression in ["__import__('os').getcwd()", "2**999999999", "True+1", "1/0"]:
            with self.assertRaises((ValueError, ZeroDivisionError)):
                calculate(expression)
        self.assertEqual(validate_citations("[S1] [S9]", [{"id": "S1", "url": "https://example.org"}])["unknown_source_ids"], ["S9"])
        rendered = article_html("<script>alert(1)</script> [click](javascript:alert(1))", [])
        self.assertNotIn("<script>", rendered)
        self.assertNotIn('href="javascript:', rendered)
        with self.assertRaises(ValueError):
            safe_url("http://127.0.0.1/private")

    def test_numeric_grading_units_and_tolerance(self):
        gold = {"numeric_checks": [{"target": "percent", "value": 14, "unit": "percent", "absolute_tolerance": .005}]}
        self.assertTrue(numeric_grade(gold, {"percent": 14.001})[0]["passed"])
        self.assertFalse(numeric_grade(gold, {"percent": .14})[0]["passed"])
        self.assertFalse(numeric_grade(gold, {})[0]["passed"])

    def test_network_error_categories(self):
        for error, expected in [(socket.gaierror(-2, "fixture DNS"), "dns_error"),
                (ssl.SSLCertVerificationError("fixture cert"), "tls_certificate_error"),
                (ConnectionResetError("fixture reset"), "connection_reset"),
                (TimeoutError("fixture timeout"), "timeout")]:
            self.assertEqual(classify_network_error(urllib.error.URLError(error)), expected)
