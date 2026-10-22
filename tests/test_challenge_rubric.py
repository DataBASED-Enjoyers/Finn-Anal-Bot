import json
import unittest
from pathlib import Path
from finmas.experiments import load_tasks, score_challenge_rubric
from finmas_config import ROOT


class ChallengeRubricTests(unittest.TestCase):
    def setUp(self):
        self.gold = json.loads((ROOT / 'private/challenge4.gold.jsonl').read_text(encoding='utf-8').splitlines()[0])
        self.grade = dict(task_correct=True, citations_score=4, critical_errors=[], criteria=[
            dict(id=c['id'], score=4, justification='Observed documented calculation', evidence_ids=['S1'])
            for c in self.gold['criteria']])

    def test_tasks_are_separate(self):
        self.assertEqual([t['id'] for t in load_tasks('challenge')], ['C01','C02','C03','C04'])
        self.assertEqual(len(load_tasks('rf12')), 12)
        self.assertEqual(len(load_tasks('fsc12')), 12)

    def test_score_deterministic(self):
        result = score_challenge_rubric(self.gold, self.grade)
        self.assertEqual(result['score_100'], 100)
        self.assertTrue(result['passed'])
        self.grade['criteria'][1]['score'] = 2
        self.assertEqual(score_challenge_rubric(self.gold, self.grade)['score_100'], 87.5)

    def test_critical_error_blocks_pass(self):
        self.grade['critical_errors'] = ['fabricated figure']
        self.assertFalse(score_challenge_rubric(self.gold, self.grade)['passed'])

    def test_missing_duplicate_and_bool_rejected(self):
        self.grade['criteria'][0]['score'] = True
        with self.assertRaises(ValueError): score_challenge_rubric(self.gold, self.grade)
        self.grade['criteria'][0]['score'] = 4
        self.grade['criteria'][0]['id'] = self.grade['criteria'][1]['id']
        with self.assertRaises(ValueError): score_challenge_rubric(self.gold, self.grade)
