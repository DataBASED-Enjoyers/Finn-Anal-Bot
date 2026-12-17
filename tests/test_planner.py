import json
import unittest
from pathlib import Path

import test_runtime as fixtures
from test_coordinator import call
from finmas.pipeline import run_research
from finmas.planner import allocate, extended_settings, parse_jobs, PlannedCoordinator, plan_schema
from finmas.coordinator import Coordinator, delegate_schema
from finmas.agents import AgentCatalog


class PlanningTests(unittest.TestCase):
    def setUp(self):
        self.fx = fixtures.RuntimeTests()
        self.fx.setUp()
        self.addCleanup(self.fx.doCleanups)
        self.settings = extended_settings(self.fx.settings)
        self.jobs = [
            dict(task_id="a", role="reports", goal="Get event", owns=["filing"], max_calls=2, depends_on=[]),
            dict(task_id="b", role="quotes", goal="Look up its price", owns=["price"], max_calls=2, depends_on=["a"])]
        self.requests = 0
        self.parents = []
        self.root = self.fx.runs / "batches" / "b"
        self.root.mkdir(exist_ok=True, parents=True)
        self.fx.model_script = self.reply

    def reply(self, data):
        system = data["messages"][0]["content"]
        if "You plan a financial investigation" in system:
            self.requests += 1
            return {"role":"assistant", "content":None,
                    "tool_calls":[call("submit_plan", {"jobs":self.jobs}, "proto")]}
        if "Only address your assignment" in system:
            extra = json.loads(data["messages"][2]["content"])
            if self.jobs[1]["goal"] in data["messages"][1]["content"]:
                self.parents.append([o["task_id"] for o in extra["dependency_results"]])
        return {"role":"assistant", "content":"Ready."}

    def solve(self, cut=False):
        run = run_research(self.settings, "Question", "coordinated", "2026-11-01T00:00:00+00:00",
                           runs_root=self.fx.runs, task_id="sample",
                           ablation="planner-no-dependencies" if cut else "planner",
                           metadata={"batch_id":"b", "repeat":1, "pair_plans":True})
        self.assertEqual(run["state"],"completed",run.get("error"))
        path=Path(run["path"])
        return json.loads((path/"plan.json").read_bytes()),json.loads((path/"coordination.json").read_bytes()),run

    def test_matched_plan_and_edge_removal(self):
        a,board,ra=self.solve()
        b,flat,rb=self.solve(True)
        self.assertEqual(self.requests,1)
        self.assertEqual(a["key"],b["key"])
        self.assertEqual(a["requested"],b["requested"])
        self.assertEqual([t["depends_on"] for t in board["tasks"]],[[],["a"]])
        self.assertEqual([t["depends_on"] for t in flat["tasks"]],[[],[]])
        self.assertEqual([["a"],[]],self.parents)
        self.assertEqual(ra["metrics"]["budget"]["model_calls"],rb["metrics"]["budget"]["model_calls"])
        self.assertFalse(a["replayed"])
        self.assertTrue(b["replayed"])
        self.assertLessEqual(sum(i["max_calls"]for i in b["allocated"]),b["call_capacity"])

    def test_rejects_cycle_before_dispatch(self):
        self.jobs[0]["depends_on"]=["b"]
        p,b,_=self.solve()
        self.assertTrue(p["error"])
        self.assertFalse(b["tasks"])

    def test_no_half_plan_on_duplicate_owner(self):
        self.jobs[1]["owns"]=["filing"]
        p,b,_=self.solve()
        self.assertTrue(p["error"])
        self.assertFalse(b["tasks"])

    def test_fact_limits_match_both_tool_schemas(self):
        def limit(schema):
            return schema["function"]["parameters"]["properties"]
        plan = limit(plan_schema(["reports"], 2))
        self.assertEqual(plan["jobs"]["items"]["properties"]["owns"]["maxItems"],
                         PlannedCoordinator.fact_key_limit)
        self.assertEqual(limit(delegate_schema(AgentCatalog()))["owns"]["maxItems"],
                         Coordinator.fact_key_limit)
        self.assertEqual(Coordinator.fact_key_limit, 6)

    def test_compound_ownership_preserves_all_facts_and_calls(self):
        self.jobs[1]["owns"] = ["series.key." + str(i) for i in range(12)]
        plan, board, _ = self.solve()
        self.assertIsNone(plan["error"])
        self.assertEqual(board["tasks"][1]["owns"], self.jobs[1]["owns"])
        self.assertEqual(board["tasks"][1]["max_calls"], 2)
        self.assertEqual(self.parents, [["a"]])

    def test_oversized_ownership_rejected_before_dispatch(self):
        self.jobs[1]["owns"] = ["key." + str(i) for i in range(13)]
        plan, board, _ = self.solve()
        self.assertTrue(plan["error"])
        self.assertEqual(board["tasks"], [])

    def test_analysis_cannot_take_ownership_from_an_explicit_parent(self):
        self.jobs[1].update(role="calculator", owns=["Filing", "change"])
        p,board,_=self.solve()
        self.assertIsNone(p["error"])
        self.assertEqual(board["fact_owners"], {"filing":"a","change":"b"})
        self.assertEqual(board["tasks"][1]["input_keys"],["filing"])
        self.assertEqual(board["tasks"][1]["owns"],["change"])
        self.assertEqual(self.parents,[["a"]])

    def test_analysis_cannot_claim_unrelated_keys_or_have_no_outputs(self):
        from types import SimpleNamespace
        for deps,keys in [([], ["filing","result"]), (["a"],["filing"])]:
            with self.subTest(deps=deps):
                self.jobs[1].update(role="calculator", owns=keys, depends_on=deps)
                planner=PlannedCoordinator(SimpleNamespace(agent_catalog=AgentCatalog()),None,"",None,"ru")
                with self.assertRaises(ValueError):
                    planner.validate(self.jobs,4,12,28)

    def test_quota(self):
        self.assertEqual(allocate([4,3,3],8),[3,3,2])
        with self.assertRaises(ValueError):
            allocate([4,4,1],2)
        self.assertEqual(parse_jobs({"content":'{"jobs":[]}'}), [])
        with self.assertRaises(ValueError):
            parse_jobs({"content":'{"jobs":1}'})
