"""Regression tests for actual v2 failure patterns."""
import json
import unittest
from finmas.reporting import make_optional_visuals_safe, visual_validation
from finmas.tools import Tools
from test_reporting import SOURCES, payload, report
from test_runtime import RuntimeTests


class OptionalVisualTests(unittest.TestCase):
    def test_bad_period_chart_dropped_but_sourced_metrics_survive(self):
        data = payload()
        data['metrics'][1]['period'] = 'FY2024'
        raw = report(data) + '\nReasoned conclusion [S1].'
        self.assertTrue(visual_validation(raw, SOURCES)['issues'])
        repaired, repair_log = make_optional_visuals_safe(raw, SOURCES)
        self.assertEqual(visual_validation(repaired, SOURCES)['issues'], [])
        self.assertIn('Reasoned conclusion [S1]', repaired)
        self.assertIn('"charts": []', repaired)
        self.assertEqual(repair_log[0]['action'], 'removed_invalid_optional_visual_elements')

    def test_valid_chart_kept_byte_for_byte(self):
        raw = report(payload())
        self.assertEqual(make_optional_visuals_safe(raw, SOURCES), (raw, []))

    def test_unparseable_block_dropped_with_disclosure(self):
        raw = 'Research [S1]\n\n```finmas-report\nnot json\n```'
        repaired, issues = make_optional_visuals_safe(raw, SOURCES)
        self.assertIn('Research [S1]', repaired)
        self.assertIn('визуализация исключена', repaired)
        self.assertNotIn('not json', repaired)
        self.assertTrue(issues)


class MarketRoutingTests(unittest.TestCase):
    def setUp(self):
        self.fixture = RuntimeTests('test_early_readiness_still_gets_a_separate_full_final_call')
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)

    def make_tools(self):
        return self.fixture.make_tools()
    def test_us_stock_rejected_before_provider_request(self):
        tools = self.make_tools()
        with self.assertRaisesRegex(ValueError, 'wrong_exchange'):
            tools.market_data('TSLA', '2025-04-01', '2025-04-30')
        self.assertEqual(tools.records, [])

    def test_oversized_window_diagnostic(self):
        tools = self.make_tools()
        with self.assertRaisesRegex(ValueError, 'split'):
            tools.market_data('SBER', '2025-01-01', '2025-04-01')
