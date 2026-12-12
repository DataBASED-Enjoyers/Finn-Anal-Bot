import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from finmas.core import Budget, Limits, Journal
from finmas.experiments import load_tasks, numeric_grade
from finmas.forecast import forecast_values
from finmas.hourly import bundled_series, level_contacts
from finmas.pipeline import revise_candidate, run_research
from finmas.stability import stability
from finmas.tools import Tools, benchmark_artifact
from finmas_config import ROOT, load_settings
from scripts.trace_run import inspect


class ProjectBenchmarkTests(unittest.TestCase):
    def settings(self, root):
        return load_settings(ROOT / "config.example.yaml", Path(root)/"fixture.env")

    def test_profile_and_redaction(self):
        with tempfile.TemporaryDirectory() as root:
            settings = self.settings(root)
            self.assertEqual(settings.api_model, "deepseek-v4-flash")
            self.assertEqual(settings.params["thinking"]["type"], "enabled")
            self.assertEqual(settings.model_identity()["documented_version"], "DeepSeek-V4.1-Flash-1017")
            self.assertEqual(settings.sanitize({"Authorization":"sensitive"}), {"Authorization":"[REDACTED]"})
            self.assertNotIn("some-fake-token", settings.redact("Bearer some-fake-token"))

    def test_unmatched_trace_is_detected(self):
        with tempfile.TemporaryDirectory() as root:
            journal = Journal(root, self.settings(root), {})
            journal.event("model_started", model_call_id="fixture")
            journal.finish(state="failed")
            self.assertFalse(inspect(journal.path)["trace_complete"])

    def test_evidence_acquisition_cannot_spend_another_workers_memo_budget(self):
        budget = Budget(Limits(model_calls=6, output_tokens=4500))
        budget.hold_tail(1, 900)
        memo_caps = budget.hold_worker_memos(["reports:one", "reports:two"])
        acquisition = budget.reserve_model(4096)
        self.assertLess(acquisition, memo_caps["reports:one"])
        budget.settle_output(acquisition, acquisition)
        first = budget.reserve_model(4096, memo_actor="reports:one")
        self.assertEqual(first, memo_caps["reports:one"])
        self.assertEqual(budget.snapshot()["held_worker_memo_tokens"], memo_caps["reports:two"])
        second = budget.reserve_model(4096, memo_actor="reports:two")
        self.assertEqual(second, memo_caps["reports:two"])
        budget.settle_output(first, 100)
        budget.settle_output(second, 100)
        budget.hold_worker_memos([])
        self.assertEqual(budget.snapshot()["held_worker_memo_tokens"], 0)

    def test_judge_numeric_record_preserves_matching_units(self):
        gold = {"numeric_checks": [{"target": "return", "value": 30.5, "unit": "percent",
                                    "absolute_tolerance": 0.05}]}
        check = numeric_grade(gold, {"return": {"value": 30.5, "unit": "percent"}})[0]
        self.assertTrue(check["passed"])
        self.assertEqual(check["extracted_value"], 30.5)
        with self.assertRaisesRegex(ValueError, "Invalid numeric extraction"):
            numeric_grade(gold, {"return": {"value": 30.5, "unit": "RUB million"}})

    def test_hourly_fixture_and_prespecified_holdout(self):
        july, august = bundled_series()
        contacts = level_contacts(july["rows"], 2690, 2720, 1)
        self.assertEqual(len(july["rows"]), 590)
        self.assertEqual([(r["contact"][8:10], r["outcome"]) for r in contacts],
                         [("20","break"),("22","break"),("23","unresolved"),("27","bounce"),("31","bounce")])
        self.assertEqual(level_contacts(august["rows"], 2690, 2720, 1), [])
        main = level_contacts(july["rows"], 2690, 2720, 1, session="moex_main")
        self.assertEqual([(r["contact"], r["outcome"], r["decision"]) for r in main],
                         [("2026-07-22T17:00:00+03:00", "unresolved", None)])
        self.assertEqual(level_contacts([
            {"datetime_msk":"2026-07-22T17:00:00+03:00", "session":"REGULAR", "low":2730, "close":2730},
            {"datetime_msk":"2026-07-22T18:00:00+03:00", "session":"REGULAR", "low":2710, "close":2710},
            {"datetime_msk":"2026-07-22T19:00:00+03:00", "session":"REGULAR", "low":2710, "close":2780},
        ], 2690, 2720, 1, session="moex_main")[0]["outcome"], "unresolved")

    def test_frozen_hourly_never_falls_back_to_bundled_series(self):
        with tempfile.TemporaryDirectory() as root:
            from finmas.core import Client
            settings = self.settings(root)
            target = Path(root)/"empty.json"
            target.write_text('{"schema":1,"documents":[]}')
            tools = Tools(Client(settings, Budget(Limits()), Journal(root, settings, {})), target)
            with self.assertRaisesRegex(ValueError, "snapshot_miss"):
                tools.market_data("OZON", "2026-07-20", "2026-07-20", interval="1h")

    def test_lost_revision_keeps_completed_first_answer(self):
        client, tools = Mock(), Mock()
        from threading import RLock
        tools.lock, tools.sources = RLock(), {}
        client.agent_catalog.common, client.agent_catalog.report_instruction = "common", "write"
        client.settings.params, client.final_finish_reasons = {}, {"single":"stop"}
        def truncated(*args, **kwargs):
            client.final_finish_reasons["single"] = "length"
            return {"content":""}
        client.chat.side_effect = truncated
        self.assertEqual(revise_candidate(client, tools, "question", "first complete answer", "single", False),
                         "first complete answer")
        self.assertEqual(client.final_finish_reasons["single"], "stop")

    def test_team_review_only_requests_a_reviewer_after_delegation(self):
        def simulate_route(coordinator):
            coordinator.client.final_finish_reasons["coordinator"] = "stop"
            if use_team:
                coordinator.jobs["filing"] = {"status": "completed"}
            return "# Fixture\n\nA complete candidate."

        with tempfile.TemporaryDirectory() as root:
            for use_team in (False, True):
                with self.subTest(use_team=use_team), patch("finmas.coordinator.Coordinator.run", simulate_route), \
                        patch("finmas.pipeline.revise_candidate", return_value="# Final") as revise:
                    out = run_research(self.settings(root), "Compare an observed market quantity.", "coordinated",
                                       runs_root=root, ablation="team-review")
                    self.assertEqual(out["state"], "completed")
                    self.assertIs(revise.call_args.args[-1], use_team)
                    events = [json.loads(line) for line in (Path(out["path"]) / "events.jsonl").read_text().splitlines()]
                    policy = next(event for event in events if event["kind"] == "candidate_review_policy")
                    self.assertEqual(policy["delegated_jobs"], int(use_team))

    def test_three_fresh_attempts_and_unknown_judge(self):
        tasks = [{"id":x,"difficulty":"G2","cluster":x} for x in ("A","B","C")]
        batch = {"plan":[{"task":t} for t in tasks], "modes":["single","mas"], "seed":23}
        eps = []
        for t in tasks:
            for i in (1,2,3):
                for mode in batch["modes"]:
                    passed = i != 2 if mode == "single" else True
                    eps.append(({"mode":mode,"task_id":t["id"],"repeat":i,"state":"completed"},
                                {"passed":passed, "first_candidate_passed":i == 1}))
        report = stability(batch, eps, draws=30)
        self.assertAlmostEqual(report["modes"]["single"]["avg_at_3"], 2/3)
        self.assertAlmostEqual(report["modes"]["single"]["first_candidate_avg_at_3"], 1/3)
        self.assertAlmostEqual(report["paired_differences"][0]["estimate"], -1/3)
        eps[-1][1]["passed"] = None
        eps[-1][1]["first_candidate_passed"] = None
        report = stability(batch, eps, draws=30)
        self.assertIsNone(report["modes"]["mas"]["avg_at_3"])
        self.assertIsNone(report["modes"]["mas"]["first_candidate_avg_at_3"])
        self.assertEqual(report["paired_differences"][0]["tasks"], 2)

    def test_global_sample_and_solver_separation(self):
        tasks = load_tasks("global50")
        seen = {t["source_id"] for t in load_tasks("fsc12")+load_tasks("dev")}
        self.assertFalse({t["source_id"] for t in tasks} & seen)
        self.assertEqual([sum(t["difficulty"] == "G"+str(i) for t in tasks) for i in range(1,6)], [10]*5)
        self.assertTrue(all("reference_answer" not in t and "numeric_checks" not in t for t in tasks))

    def test_scope_rejects_dataset_copies_and_other_tasks_documents(self):
        from finmas.core import Client
        with tempfile.TemporaryDirectory() as root:
            settings = self.settings(root)
            target = Path(root) / "corpus.json"
            allowed = {"url": "https://example.org/case-a", "title": "Public filing", "text": "historical account"}
            distractor = {"url": "https://example.org/case-b", "title": "Unrelated", "text": "historical account"}
            target.write_text(json.dumps({"schema":1, "documents":[allowed, distractor],
                                          "task_index":{"A":{"document_indices":[0]}}}))
            log = Journal(root, settings, {"task_id":"A"})
            tools = Tools(Client(settings, Budget(Limits()), log), target)
            self.assertEqual(len(tools.search("historical account")["results"]), 1)
            with self.assertRaisesRegex(ValueError, "benchmark_artifact"):
                tools.read("https://huggingface.co/datasets/example/FinSearchComp")
            self.assertTrue(benchmark_artifact("https://unmarked.example.org/data",
                                               text='{"prompt_id":"a","response_reference":"b"}'))
            with self.assertRaisesRegex(ValueError, "snapshot_miss"):
                tools.read(distractor["url"])

    def test_forecast_contract_and_future_outcomes(self):
        case = json.loads((ROOT/"data/retail_forecast.json").read_text())
        first, second = ([s for s in case["public_inputs"] if s["published_at"] <= cutoff] for cutoff in case["cutoffs"])
        self.assertLess(len(first), len(second))
        self.assertFalse(any("fy2025_mln" in s for s in case["public_inputs"]))
        with self.assertRaises(ValueError):
            forecast_values('PROJECTION {"point_pct":20,"low_pct":10,"high_pct":15,"p_above_18":0.7}')

    def test_optional_metric_uses_matching_definition(self):
        spec = {"numeric_checks":[{"target":"pre_lease","value":10,"absolute_tolerance":.01,"optional":True}]}
        self.assertTrue(numeric_grade(spec,{})[0]["passed"])
        self.assertFalse(numeric_grade(spec,{"pre_lease":14})[0]["passed"])
