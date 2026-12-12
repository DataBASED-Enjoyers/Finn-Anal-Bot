"""Data correctness, security and real runtime integration of visual reports."""
import copy
import json
from pathlib import Path
import unittest

import test_runtime as fixtures
from finmas.pipeline import article_markdown, run_research, validate_citations
from finmas.rendering import article_fragments, article_html
from finmas.reporting import markdown_with_visuals, validate_block
from finmas.timepolicy import TimePolicy


SOURCES = [{"id": "S1", "title": "Fixture A", "url": "https://example.org/a", "temporal_status": "within_cutoff"},
           {"id": "S2", "title": "Fixture B", "url": "https://example.org/b", "temporal_status": "unknown"}]


def payload():
    return {"version": 1, "hero": "gap", "cards": ["a", "b"], "metrics": [
        {"id": "a", "label": "A", "value": 18.8, "unit": "%", "period": "FY2025", "source_ids": ["S1"]},
        {"id": "b", "label": "B", "value": 15.3, "unit": "%", "period": "FY2025", "source_ids": ["S2"]},
        {"id": "gap", "label": "Разница", "expression": "a-b", "unit": "п.п.", "period": "FY2025"}],
        "charts": [{"type": "bar", "title": "Growth", "metric_ids": ["a", "b"]}]}


def report(data):
    return '# Fixture comparison\n\nA teaching fixture, not a model measurement.\n\n```finmas-report\n' + json.dumps(data,ensure_ascii=False) + '\n```\n\n## Ограничения\n\nПроверка структуры не доказывает достоверность.'


def compared():
    data=payload()
    data['comparisons']=[{'title':'Revenue growth comparison','kind':'growth','subject_id':'a',
        'baseline_id':'b','subject':'X5','baseline':'Магнит','criterion':'higher'}]
    return data


class ReportingTests(unittest.TestCase):
    def test_grouped_citations_resolve_in_validation_html_and_markdown(self):
        report = "# Source comparison\n\nSupported by both disclosures [S1; S2]."
        check = validate_citations(report, SOURCES)
        self.assertEqual(check["cited_source_ids"], ["S1", "S2"])
        self.assertEqual(check["unknown_source_ids"], [])
        preview = article_fragments(report, SOURCES)
        self.assertEqual(preview["linked_source_ids"], ["S1", "S2"])
        self.assertIn('data-source="S1"', preview["html"])
        self.assertIn('data-source="S2"', preview["html"])
        self.assertIn('id="source-S2"', article_html(report, SOURCES))
        markdown = article_markdown(report, SOURCES)
        self.assertIn("[S1](<https://example.org/a>)[S2](<https://example.org/b>)", markdown)
        self.assertEqual(validate_citations("Unsupported ID [S1, S99]", SOURCES)["unknown_source_ids"], ["S99"])

    def test_comparison_distinguishes_points_and_relative_percent_and_is_first(self):
        data=compared();block=validate_block(json.dumps(data),SOURCES)
        self.assertEqual(block['issues'],[])
        c=block['comparisons'][0]
        self.assertAlmostEqual(c['delta'],3.5)
        self.assertAlmostEqual(c['relative'],22.875816993464)
        self.assertEqual(c['delta_unit'],'п.п.')
        rendered=article_fragments(report(data),SOURCES)['html']
        self.assertIn('+22,9%',rendered);self.assertIn('+3,5',rendered)
        self.assertLess(rendered.index('class="ns-comparison'),rendered.index('class="ns-metrics'))
        self.assertIn('Что означает рост',rendered)
        self.assertIn('не определяет соотношение самих выручек',rendered)
        md=markdown_with_visuals(report(data),SOURCES)
        self.assertIn('22,9%',md);self.assertIn('база сравнения — Магнит',md)

    def test_reversing_baseline_changes_percent_and_lower_criterion_changes_color(self):
        data=compared();c=data['comparisons'][0]
        c.update(subject_id='b',baseline_id='a',subject='Магнит',baseline='X5')
        rendered=article_fragments(report(data),SOURCES)['html']
        self.assertIn('−18,6%',rendered)
        self.assertIn('class="ns-comparison ns-unfavorable"',rendered)
        c['criterion']='lower'
        self.assertIn('class="ns-comparison ns-favorable"',article_fragments(report(data),SOURCES)['html'])

    def test_zero_negative_and_sign_changing_bases_do_not_produce_relative_percent(self):
        for a,b in [(10,0),(-10,-20),(-10,10)]:
            with self.subTest(a=a,b=b):
                data=compared();data['metrics'][0]['value']=a;data['metrics'][1]['value']=b
                c=validate_block(json.dumps(data),SOURCES)['comparisons'][0]
                self.assertIsNone(c['relative'])
                text=article_fragments(report(data),SOURCES)['html']
                self.assertIn('Не определено',text);self.assertNotIn('nan',text.lower())

    def test_invalid_comparison_basis_rejected_and_equal_values_stay_neutral(self):
        for key,value in [('unit','USD'),('period','FY2024')]:
            data=compared();data['metrics'][1][key]=value
            block=validate_block(json.dumps(data),SOURCES)
            self.assertEqual(block['comparisons'],[]);self.assertTrue(block['issues'])
        data=compared();data['metrics'][1]['value']=18.8
        rendered=article_fragments(report(data),SOURCES)['html']
        self.assertIn('значения равны',rendered)
        self.assertIn('class="ns-comparison ns-neutral"',rendered)

    def test_comparison_html_is_escaped_and_chart_table_wrapped_once(self):
        data=compared();data['comparisons'][0]['subject']='<script>alert(1)</script>'
        rendered=article_fragments(report(data),SOURCES)['html']
        self.assertNotIn('<script>',rendered)
        self.assertIn('&lt;script&gt;',rendered)
        self.assertEqual(rendered.count('class="report-table"'),1)

    def test_reporting_period_on_mutable_page_does_not_establish_publication(self):
        source={"url":"https://example.org/ir","retrieval_level":"curated_primary_facts",
                "observation_end":"2025-12-31","published_at":None}
        self.assertEqual(TimePolicy('2026-10-20T23:59:59+03:00').assess(source)['temporal_status'],'unknown')
        source.update(retrieval_level='structured_api')
        self.assertEqual(TimePolicy('2026-10-20T23:59:59+03:00').assess(source)['temporal_status'],'within_cutoff')

    def test_values_are_shared_and_calculations_inherit_sources(self):
        block = validate_block(json.dumps(payload()), SOURCES)
        self.assertEqual(block["issues"], [])
        gap = next(m for m in block["metrics"] if m["id"] == "gap")
        self.assertAlmostEqual(gap["value"], 3.5)
        self.assertEqual(gap["source_ids"], ["S1", "S2"])
        fragment = article_fragments(report(payload()), SOURCES)
        self.assertIn('ns-hero',fragment["html"])
        self.assertIn('3,5',fragment["html"])
        self.assertIn('Дата публикации не установлена',fragment["html"])
        self.assertNotIn('language-finmas-report',fragment["html"])
        self.assertEqual(validate_citations(report(payload()), SOURCES)["cited_source_ids"], ["S1", "S2"])

    def test_unknown_future_boolean_and_nonfinite_metrics_are_rejected(self):
        for key,value in [("source_ids",["S999"]),("value",True),("value",float('nan')),("value",float('inf'))]:
            with self.subTest(key=key,value=value):
                data=payload();data["metrics"][0][key]=value
                block=validate_block(json.dumps(data), SOURCES)
                self.assertTrue(block["issues"])
                self.assertNotIn("a",[m["id"] for m in block["metrics"]])
        future=copy.deepcopy(SOURCES);future[0]["temporal_status"]="after_cutoff"
        self.assertTrue(validate_block(json.dumps(payload()),future)["issues"])

    def test_expressions_cannot_execute_and_wrong_results_are_rejected(self):
        for expression in ["__import__('os').system('echo bad')","a.real","a[0]","100/0","missing+a","gap+a"]:
            with self.subTest(expression=expression):
                data=payload();data["metrics"][-1]["expression"]=expression
                self.assertTrue(validate_block(json.dumps(data),SOURCES)["issues"])
        data=payload();data["metrics"][-1]["value"]=5
        self.assertIn('gap: calculation_result_mismatch',validate_block(json.dumps(data),SOURCES)["issues"])

    def test_bar_rejects_mixed_units_and_periods(self):
        for key,value in [("unit","USD"),("period","FY2024")]:
            data=payload();data["metrics"][1][key]=value
            block=validate_block(json.dumps(data),SOURCES)
            self.assertEqual(block["charts"],[])
            self.assertTrue(block["issues"])

    def test_diverging_bars_share_zero_and_zero_values_do_not_create_nan(self):
        data=payload();data["metrics"][0]["value"]=-10;data["metrics"][1]["value"]=30
        fragment=article_fragments(report(data),SOURCES)["html"]
        self.assertEqual(fragment.count('class="ns-zero" style="left:25.00000%"'),2)
        self.assertIn('width:75.00000%',fragment)
        for m in data["metrics"][:2]:m["value"]=0
        fragment=article_fragments(report(data),SOURCES)["html"]
        self.assertNotIn('nan',fragment.lower());self.assertNotIn('inf%',fragment.lower())

    def test_share_is_calculated_and_invalid_part_to_whole_is_rejected(self):
        data=payload();data["charts"]=[{"type":"share","title":"Share","part_id":"b","total_id":"a"}]
        self.assertIn('81,38',article_fragments(report(data),SOURCES)["html"])
        data["charts"][0].update(part_id="a",total_id="b")
        self.assertIn('chart_1: invalid_part_to_whole',validate_block(json.dumps(data),SOURCES)["issues"])

    def test_line_requires_dates_and_spaces_observations_by_time(self):
        data=payload();data["hero"]=None;data["cards"]=[];data["metrics"]=data["metrics"][:2]
        data["metrics"][0]["period"]="2026-10-01";data["metrics"][1]["period"]="2026-10-02"
        third=copy.deepcopy(data["metrics"][1]);third.update(id="c",period="2026-10-11",value=20)
        data["metrics"].append(third);data["charts"]=[{"type":"line","title":"Timeseries","metric_ids":["a","b","c"]}]
        fragment=article_fragments(report(data),SOURCES)["html"]
        self.assertEqual(fragment.count('<circle '),3)
        self.assertIn('cx="120.000"',fragment)
        data["charts"][0]["metric_ids"]=["c","b","a"]
        self.assertTrue(validate_block(json.dumps(data),SOURCES)["issues"])

    def test_invalid_json_is_a_visible_warning_and_labels_are_escaped(self):
        broken='# Title\n\nText\n\n```finmas-report\n{"version":1'
        fragment=article_fragments(broken,SOURCES)["html"]
        self.assertIn('не прошли проверку',fragment);self.assertNotIn('{"version"',fragment)
        data=payload();data["metrics"][0]["label"]='<script>alert(1)</script>'
        exported=article_html(report(data),SOURCES)
        self.assertNotIn('<script>',exported);self.assertIn('&lt;script&gt;',exported)
        self.assertIn('width:100.00000%',exported)

    def test_markdown_and_judge_see_values_and_formulas_instead_of_json(self):
        md=markdown_with_visuals(report(payload()),SOURCES)
        self.assertNotIn('finmas-report',md);self.assertIn('3,5 п.п.',md)
        self.assertIn('18.8 - 15.3',md)
        linked=article_markdown(report(payload()),SOURCES)
        self.assertIn('[S2](<https://example.org/b>)',linked)
        plain=article_fragments(md,SOURCES)["html"]
        self.assertEqual(plain.count('<tbody>'),1);self.assertEqual(plain.count('<tr>'),4)


class ReportingRuntimeTests(unittest.TestCase):
    def setUp(self):
        self.fx=fixtures.RuntimeTests();self.fx.setUp();self.addCleanup(self.fx.doCleanups)

    def run_visual(self,mode,broken=False):
        def script(data):
            if data.get('tools') and not any(m['role']=='tool' for m in data['messages']):
                return {"role":"assistant","content":None,"tool_calls":[{"id":"search","type":"function","function":{"name":"search","arguments":'{"query":"X5 annual revenue"}'}}]}
            if data.get('tools'):return {"role":"assistant","content":"Evidence ready [S1]"}
            block={"version":1,"hero":"revenue","cards":[],"metrics":[{"id":"revenue","label":"Revenue","value":4642.034,"digits":3,"unit":"billion RUB","period":"FY2025","source_ids":["S999" if broken else "S1"]}]}
            return {"role":"assistant","content":report(block)}
        self.fx.model_script=script
        return run_research(self.fx.settings,'X5 revenue',mode,'2026-10-20T23:59:59+03:00',runs_root=self.fx.runs)

    def test_all_architectures_render_same_contract_without_a_formatter_call(self):
        for mode in ['workflow','single','mas','coordinated']:
            with self.subTest(mode=mode):
                self.fx.observed.clear()
                result=self.run_visual(mode)
                self.assertEqual(result['state'],'completed',result)
                self.assertEqual(result['validation']['visuals']['metrics'],1)
                directory=Path(result['path'])
                self.assertIn('ns-hero',(directory/'article.html').read_text())
                self.assertNotIn('finmas-report',(directory/'article.md').read_text())
                tool_free_calls = [d for p, d, _ in self.fx.observed if p == '/chat/completions' and not d.get('tools')]
                final_calls = [d for d in tool_free_calls if any(
                    'Evidence-linked visual report blocks' in (m.get('content') or '') for m in d['messages'])]
                worker_memos = [d for d in tool_free_calls if 'Acquisition is finished' in d['messages'][-1]['content']]
                self.assertEqual(len(final_calls), 1)
                self.assertEqual(len(tool_free_calls), 1 + len(worker_memos))

    def test_rejected_optional_visual_keeps_article_and_diagnostics(self):
        result=self.run_visual('workflow',True)
        self.assertEqual(result['state'],'completed')
        self.assertFalse(result['validation']['visuals']['issues'])
        self.assertTrue(result['validation']['original_visualization_issues'])
        self.assertTrue(result['validation']['optional_visualization_repair'])
        self.assertIn('Вспомогательная визуализация исключена',
            (Path(result['path'])/'article.md').read_text())
