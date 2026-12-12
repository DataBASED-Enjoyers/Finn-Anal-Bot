from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import threading
import unittest
from unittest.mock import patch

import test_runtime as fixtures
from finmas.core import Budget, Client, Journal, Limits
from finmas.pipeline import run_research


def call(name, arguments, identifier):
    return {"id": identifier, "type": "function", "function": {
        "name": name, "arguments": json.dumps(arguments)}}


def task(identifier, role, owns, calls=1, **extra):
    return call("delegate_research", {"task_id": identifier, "role": role,
        "goal": identifier + ": assigned evidence for 2026-10-20 only",
        "owns": [owns], "max_calls": calls, "reason": "Independent evidence branch", **extra}, identifier)


class CoordinatorTests(unittest.TestCase):
    def setUp(self):
        self.fx = fixtures.RuntimeTests()
        self.fx.setUp()
        self.addCleanup(self.fx.doCleanups)
        self.corpus = self.fx.root / "evidence.json"
        self.corpus.write_text(json.dumps({"schema": 1, "documents": [{
            "url": "https://example.org/notice", "title": "Company notice", "text": "Company announcement on 20 October 2026.",
            "published_at": "2026-10-20", "retrieval_level": "full_page"}],
            "structured_records": [{"name": "cbr_data", "arguments": {
                "date": "2026-10-20", "kind": "fx", "currency": "USD"},
                "value": {"effective_date": "20.10.2026", "nominal": 1,
                          "currency": "USD", "rubles_per_unit": 82.8504}}]}))

    def run_it(self, script, ablation=None):
        self.fx.model_script = script
        return run_research(self.fx.settings, "Compare an FX number with a dated announcement", "coordinated",
                            "2026-10-20T23:59:59+03:00", runs_root=self.fx.runs,
                            corpus=self.corpus, ablation=ablation)

    @staticmethod
    def assistant(calls=None, content=None):
        return {"role": "assistant", "content": content,
                **({"tool_calls": calls} if calls else {})}

    def script(self, first, verification=False, barrier=None, bad_events=False):
        rounds = 0
        lock = threading.Lock()
        def respond(data):
            nonlocal rounds
            system = data["messages"][0]["content"]
            if "research coordinator and final editor" in system:
                with lock:
                    rounds += 1
                    index = rounds
                if index == 1:
                    return self.assistant(first)
                if index == 2 and verification:
                    return self.assistant([task("check", "verification", "USD.fx.2026-10-20", depends_on=["fx"],
                                                verification_of="fx", reason="Check multiplication and nominal")])
                return self.assistant(content="Evidence collected. Ready.")
            if "Only address your assignment" in system:
                if any(m["role"] == "tool" for m in data["messages"]):
                    return self.assistant(content="Verified assigned evidence [S1].")
                if barrier is not None and "Check the assigned earlier" not in system:
                    barrier.wait(timeout=3)
                if "Obtain official" in system or bad_events and "Find and read dated" in system:
                    return self.assistant([call("cbr_data", {"date": "2026-10-20", "kind": "fx"}, "fx-data")])
                if "Check the assigned earlier" in system:
                    return self.assistant([call("calculate", {"expression": "82.8504*100"}, "verify-calc")])
                return self.assistant([call("read", {"source": "https://example.org/notice"}, "notice-data")])
            return self.assistant(content="# Protocol fixture\n\nAssigned facts and limitations. [S1]")
        return respond

    def test_independent_specialists_really_overlap_and_have_disjoint_tools(self):
        barrier = threading.Barrier(2)
        result = self.run_it(self.script([
            task("fx", "numbers", "USD.fx.2026-10-20"),
            task("notice", "events", "Company.notice.2026-10-20")], barrier=barrier))
        self.assertEqual(result["state"], "completed", result.get("error"))
        board = json.loads((Path(result["path"]) / "coordination.json").read_text())
        self.assertEqual([j["status"] for j in board["tasks"]], ["completed", "completed"])
        self.assertEqual(result["metrics"]["budget"]["model_calls"], 5)
        self.assertTrue(all(j["source_ids"] for j in board["tasks"]))
        requests = [body for path, body, _ in self.fx.observed if path == "/chat/completions"]
        workers = [b for b in requests if "Only address your assignment" in b["messages"][0]["content"]]
        schemas = [{s["function"]["name"] for s in b["tools"]} for b in workers]
        self.assertIn({"market_data", "cbr_data", "search", "read", "calculate", "price_streaks", "holding_period_return"}, schemas)
        self.assertIn({"search", "read"}, schemas)
        for body in requests:
            ids = {c["id"] for m in body["messages"] for c in m.get("tool_calls", [])}
            self.assertTrue(all(m["tool_call_id"] in ids for m in body["messages"] if m["role"] == "tool"))

    def test_same_fact_cannot_be_assigned_to_two_collectors(self):
        result = self.run_it(self.script([
            task("fx", "numbers", "USD.fx.2026-10-20"),
            task("duplicate", "events", "usd.FX.2026-10-20")]))
        board = json.loads((Path(result["path"]) / "coordination.json").read_text())
        self.assertEqual(len(board["tasks"]), 1)
        self.assertEqual(len(board["rejections"]), 1)
        self.assertIn("already has an owner", board["rejections"][0]["message"])

    def test_explicit_verification_waits_for_owner_and_fits_six_calls(self):
        result = self.run_it(self.script([
            task("fx", "numbers", "USD.fx.2026-10-20"),
            task("notice", "events", "Company.notice.2026-10-20")], verification=True))
        self.assertEqual(result["state"], "completed", result.get("error"))
        self.assertEqual(result["metrics"]["budget"]["model_calls"], 6)
        events = [json.loads(s) for s in (Path(result["path"]) / "events.jsonl").read_text().splitlines()]
        owner_done = next(e["seq"] for e in events if e["kind"] == "task_finished" and e["task_id"] == "fx")
        check_started = next(e["seq"] for e in events if e["kind"] == "task_started" and e["task_id"] == "check")
        self.assertGreater(check_started, owner_done)

    def test_simple_direct_route_creates_no_worker(self):
        round_number = 0
        def respond(data):
            nonlocal round_number
            if "research coordinator and final editor" in data["messages"][0]["content"]:
                round_number += 1
                if round_number == 1:
                    return self.assistant([call("cbr_data", {"date": "2026-10-20", "kind": "fx"}, "direct")])
                return self.assistant(content="Ready")
            return self.assistant(content="# FX\n82.8504 [S1]")
        result = self.run_it(respond)
        board = json.loads((Path(result["path"]) / "coordination.json").read_text())
        self.assertEqual(board["route"], "direct")
        self.assertEqual(board["tasks"], [])
        self.assertEqual(result["metrics"]["budget"]["model_calls"], 3)

    def test_workflow_has_official_tools_but_no_iterative_research(self):
        def respond(data):
            if data.get("tools"):
                self.assertIn("single source-selection stage", data["messages"][0]["content"])
                self.assertEqual({s["function"]["name"] for s in data["tools"]},
                                 {"search", "read", "market_data", "cbr_data", "calculate",
                                  "price_streaks", "holding_period_return"})
                return self.assistant([call("cbr_data", {"date": "2026-10-20", "kind": "fx"}, "workflow-fx")])
            return self.assistant(content="# FX\n82.8504 [S1]")
        self.fx.model_script = respond
        result = run_research(self.fx.settings, "Official USD rate", "workflow",
                              "2026-10-20T23:59:59+03:00", runs_root=self.fx.runs, corpus=self.corpus)
        self.assertEqual(result["state"], "completed")
        self.assertEqual(result["metrics"]["budget"]["model_calls"], 2)
        self.assertEqual(result["metrics"]["budget"]["search_calls"], 0)

    def test_hallucinated_out_of_role_tool_is_blocked(self):
        result = self.run_it(self.script([task("notice", "events", "Company.notice")], bad_events=True))
        events = (Path(result["path"]) / "events.jsonl").read_text()
        self.assertIn('"kind": "role_tool_denied"', events)
        self.assertNotIn('"kind": "tool_started", "actor": "events:notice", "tool": "cbr_data"', events)

    def test_cycle_is_explicit_partial_result_instead_of_hanging(self):
        result = self.run_it(self.script([
            task("a", "numbers", "A.close", depends_on=["b"]),
            task("b", "events", "B.notice", depends_on=["a"])]))
        self.assertEqual(result["state"], "partial")
        self.assertEqual(set(result["validation"]["failed_assignments"]), {"a", "b"})

    def test_oversubscribed_workers_cannot_spend_reserved_final_call(self):
        result = self.run_it(self.script([
            task("fx", "numbers", "USD.fx.2026-10-20", calls=2),
            task("notice", "events", "Company.notice", calls=2),
            task("extra", "documents", "Other.revenue", calls=2)]))
        board = json.loads((Path(result["path"]) / "coordination.json").read_text())
        self.assertEqual(len(board["tasks"]), 3)
        self.assertEqual(sum(t["max_calls"] for t in board["tasks"]), 4)
        self.assertEqual(board["rejections"], [])
        self.assertTrue(all(1 <= t["max_calls"] <= 2 for t in board["tasks"]))
        self.assertEqual(result["validation"]["final_finish_reason"], "stop")
        self.assertLessEqual(result["metrics"]["budget"]["model_calls"], 6)

    def test_failed_evidence_is_not_cached_and_model_requests_are_never_reused(self):
        client = Client(self.fx.settings, Budget(Limits()), Journal(self.fx.runs, self.fx.settings, {}))
        with patch.object(client, "_request", side_effect=[RuntimeError("network"), {"ok": True}]) as request:
            with self.assertRaises(RuntimeError):
                client.request("https://example.org/page")
            self.assertEqual(client.request("https://example.org/page"), {"ok": True})
            self.assertEqual(request.call_count, 2)
        with patch.object(client, "_request", return_value={"model": "fixture"}) as request:
            for _ in range(2):
                client.request("https://example.org/chat", {"messages": []}, kind="model")
            self.assertEqual(request.call_count, 2)

    def test_no_messages_removes_worker_memos_from_supervisor_and_writer(self):
        result = self.run_it(self.script([task("fx", "numbers", "USD.fx.2026-10-20")]), "no-messages")
        requests = [body for path, body, _ in self.fx.observed if path == "/chat/completions"]
        tools = [json.loads(m["content"]) for body in requests if "research coordinator and final editor" in body["messages"][0]["content"]
                 for m in body["messages"] if m["role"] == "tool"]
        self.assertTrue(tools)
        self.assertTrue(all("report" not in m for m in tools))
        final = json.loads(requests[-1]["messages"][-1]["content"])
        self.assertTrue(all("report" not in j for j in final["coordination"]["tasks"]))
        self.assertEqual(result["state"], "completed")

    def test_identical_evidence_requests_share_one_inflight_request(self):
        journal = Journal(self.fx.runs, self.fx.settings, {})
        client = Client(self.fx.settings, Budget(Limits()), journal)
        started, release = threading.Event(), threading.Event()
        def real_request(*args):
            started.set()
            self.assertTrue(release.wait(timeout=3))
            return {"content": "same evidence"}
        with patch.object(client, "_request", side_effect=real_request) as request:
            with ThreadPoolExecutor(max_workers=3) as pool:
                first = pool.submit(client.request, "https://example.org/page", kind="fetch")
                self.assertTrue(started.wait(timeout=2))
                second = pool.submit(client.request, "https://example.org/page", kind="fetch")
                release.set()
                self.assertEqual(first.result(), second.result())
            client.request("https://example.org/page", kind="fetch")
            self.assertEqual(request.call_count, 1)
        self.assertEqual(client.metrics()["evidence_http_reuse"]["fetch"], 2)
