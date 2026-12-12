from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock

from finmas.c04_evaluation import C04Decisions, adjudicate, ballot, cited_ids_in_c04, digest, messages_for_c04, resolve_c04
from finmas.experiments import numeric_grade, score_challenge_rubric
from finmas_config import ROOT


class C04EvaluationTests(unittest.TestCase):
    def setUp(self):
        self.spec = json.loads((ROOT / "private/c04_judge.json").read_text(encoding="utf-8"))
        self.gold = next(g for line in (ROOT / "private/challenge4.gold.jsonl").read_text(
            encoding="utf-8").splitlines() if (g := json.loads(line))["id"] == "C04")
        self.answer = ("X5 +18,8%, +7.38%, +30.50%. Магнит 15,3%, −37,72% по цене и с выплатой. "
                       "Приобретение. EBITDA и долг за 2025/2024.")
        self.evidence = [{"id": "S1", "text": "Reported results"}, {"id": "S2", "text": "Dated prices"}]

    def raw_ballot(self, missing=()):
        return {
            "observations": {key: (None if key in missing else ["A1"])
                             for group in self.spec["criteria"].values() for key in group},
            "support": {key: ["S2"] if key == "prices_cited" else ["S1"]
                        for key in self.spec["criteria"]["primary_sources"]},
            "numbers": {row["target"]: {"value": round(row["value"], 2) if index >= 2 else round(row["value"], 1),
                                       "line": "A1"}
                        for index, row in enumerate(self.gold["numeric_checks"])},
            "violations": dict.fromkeys(self.spec["violations"]),
        }

    def verified(self, raw):
        return ballot(raw, self.spec, self.gold, self.answer, {"S1", "S2"}, numeric_grade)

    def test_majority_resolves_each_observation_and_preserves_numeric_gate(self):
        first = self.verified(self.raw_ballot(missing=("ebitda_basis",)))
        raw = self.raw_ballot(missing=("x5_reporting",))
        raw["numbers"]["X5_total_return_Jan09_Dec30_2025"] = None
        second = self.verified(raw)
        self.assertIsNone(resolve_c04(self.spec, self.gold, [first, second], score_challenge_rubric)[0])
        grade, _ = resolve_c04(self.spec, self.gold, [first, second, self.verified(self.raw_ballot())], score_challenge_rubric)
        self.assertEqual(grade["score_100"], 100)
        self.assertTrue(grade["passed"])
        grade, _ = resolve_c04(self.spec, self.gold, [first, second, second], score_challenge_rubric)
        self.assertFalse(grade["passed"])
        self.assertTrue(grade["critical_gate_triggered"])

    def test_invented_citation_and_mismatched_number_abstain(self):
        raw = self.raw_ballot()
        raw["support"]["prices_cited"] = ["S99"]
        raw["numbers"]["Magnit_total_return_Jan09_Dec30_2025"]["value"] = 37.72
        raw["violations"]["false_magnit_payment"] = ["A3"]
        raw["observations"]["cash_flow_basis"] = ["A2"]
        verified = self.verified(raw)
        self.assertFalse(verified["observations"]["prices_cited"])
        self.assertIsNone(verified["observations"]["cash_flow_basis"])
        self.assertIsNone(verified["violations"]["false_magnit_payment"])
        self.assertNotIn("Magnit_total_return_Jan09_Dec30_2025", verified["numeric_checks"])

    def test_provider_can_use_input_name_for_citation_support(self):
        raw = self.raw_ballot()
        raw["source_checks"] = raw.pop("support")
        self.assertTrue(self.verified(raw)["observations"]["x5_reporting"])

    def test_lease_basis_is_not_a_year_comparison(self):
        raw = self.raw_ballot()
        raw["observations"]["ebitda_basis"] = ["A2"]
        raw["observations"]["debt_basis"] = ["A3"]
        answer = self.answer + ("\n| Маржа EBITDA | 9,5% (9,8% скорр.) | 8,7% (4,8% до МСФО 16) |"
                                "\n| Чистый долг / EBITDA | 0,84x до МСФО 16; 2,13x с | 2,9x; 3,6x |")
        verified = ballot(raw, self.spec, self.gold, answer, {"S1", "S2"}, numeric_grade)
        self.assertFalse(verified["observations"]["ebitda_basis"])
        self.assertFalse(verified["observations"]["debt_basis"])

    def test_grouped_references_and_explicit_price_return_equivalence(self):
        self.assertEqual(cited_ids_in_c04("Отчёт [S1, S2] (S4) [S5–S7].", {"S6"}),
                         {"S1", "S2", "S4", "S5", "S6", "S7"})
        raw = self.raw_ballot()
        raw["numbers"]["Magnit_total_return_Jan09_Dec30_2025"]["line"] = "A2"
        answer = self.answer + "\nПолная доходность MGNT = ценовой."
        verified = ballot(raw, self.spec, self.gold, answer, {"S1", "S2"}, numeric_grade)
        self.assertTrue(verified["numeric_checks"]["Magnit_total_return_Jan09_Dec30_2025"]["passed"])

    def test_resolved_request_is_shared_between_threads_and_later_invocations(self):
        with TemporaryDirectory() as directory:
            cache = C04Decisions(directory)
            messages = messages_for_c04(self.spec, self.gold, self.answer, self.evidence, "Compare", "2026-10-20")
            key = digest({"messages": messages, "gold": self.gold})
            client = Mock()
            client.final_finish_reasons = {"judge": "stop"}
            client.chat.return_value = {"content": json.dumps(self.raw_ballot(), ensure_ascii=False)}
            log = Mock()

            def decide():
                return adjudicate(client, log, messages, self.spec, self.gold, self.answer, self.evidence, 4096,
                                  numeric_grade, score_challenge_rubric)

            with ThreadPoolExecutor(max_workers=2) as pool:
                first, final = list(pool.map(lambda _: cache.resolve(key, decide), range(2)))
            later = C04Decisions(Path(directory)).resolve(key, decide)
            self.assertEqual(client.chat.call_count, 2)
            self.assertEqual(first[0], final[0])
            self.assertEqual(later, (first[0], True))
            changed = messages_for_c04(self.spec, self.gold, self.answer, self.evidence[:1], "Compare", "2026-10-20")
            self.assertNotEqual(key, digest({"messages": changed, "gold": self.gold}))
