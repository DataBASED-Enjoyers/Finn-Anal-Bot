import unittest
from finmas.collection import research_queries, collect_complex_evidence, public_queries, collect_public_evidence


class CollectorTests(unittest.TestCase):
    def test_c01_includes_preceding_base_year(self):
        question = 'Сравни рост выручки X5 и Магнита за 2024 и 2025 годы.'
        queries = research_queries(question)
        self.assertEqual(len(queries), 6)
        for company in ('X5', 'Магнит'):
            for year in ('2023', '2024', '2025'):
                self.assertTrue(any(company in q and year in q for q in queries))

    def test_range_expansion_and_cap(self):
        queries = research_queries('X5 и Магнит за 2023–2025 годы: EBITDA и денежный поток')
        self.assertEqual(len(queries), 6)
        self.assertTrue(any('2023' in q for q in queries))
        self.assertTrue(all(len(q) <= 128 for q in queries))

    def test_no_private_gold_or_unneeded_entities(self):
        queries = research_queries('Сравни X5 и Магнит за 2024 год по выручке')
        self.assertFalse(any('SBER' in q or 'USD' in q for q in queries))

    def test_reads_primary_first_and_respects_cap(self):
        class Budget:
            class Limits:
                read_calls = 2
                tool_calls = 12
            limits = Limits()
            def __init__(self): self.used = 0
            def snapshot(self): return {'read_calls': self.used, 'tool_calls': self.used}
        class Tools:
            def __init__(self): self.budget = Budget(); self.reads=[]
            def execute(self, name, args, actor):
                if name == 'search':
                    return {'results': [
                        {'id': 'S1', 'url': 'https://social.example/comment', 'title': 'Opinion'},
                        {'id': 'S2', 'url': 'https://www.x5.ru/annual2025.pdf', 'title': 'Annual financial report'},
                        {'id': 'S3', 'url': 'https://news.example/story', 'title': 'Analysis'},
                    ]}
                self.budget.used += 1
                self.reads.append(args['source'])
                return {'source_id': args['source']}
        tools = Tools()
        collect_complex_evidence(tools, 'Сравни X5 за 2025 год')
        self.assertEqual(tools.reads, ['S2', 'S1'])
        self.assertEqual(tools.budget.used, 2)

if __name__ == '__main__': unittest.main()

class DocumentFollowingTests(unittest.TestCase):
    def test_only_same_host_official_pdf_links(self):
        from finmas.collection import _official_pdf_links
        source = {"url": "https://www.x5.ru/ru/investors/",
                  "text": 'Download <a href="/reports/annual2025.pdf">Report</a> ' \
                          'https://www.x5.ru/reports/annual2024.pdf ' \
                          'https://evil.example/reports/fake.pdf'}
        self.assertEqual(_official_pdf_links(source), [
            "https://www.x5.ru/reports/annual2024.pdf",
            "https://www.x5.ru/reports/annual2025.pdf"])

    def test_landing_page_followed_before_other_results(self):
        class Budget:
            class Limits:
                read_calls = 2
                tool_calls = 10
            limits = Limits()
            def __init__(self): self.used = 0
            def snapshot(self): return {"read_calls": self.used, "tool_calls": self.used}
        class Tools:
            def __init__(self): self.budget = Budget(); self.reads=[]
            def execute(self, name, args, actor):
                if name == "search":
                    return {"results": [
                        {"id":"S1","url":"https://www.x5.ru/investors/", "title":"Financial results"},
                        {"id":"S2","url":"https://news.example/article", "title":"Article"}]}
                self.budget.used += 1
                self.reads.append(args["source"])
                if args["source"] == "S1":
                    return {"url":"https://www.x5.ru/investors/", "text":'href="/files/report2025.pdf"'}
                return {"url": args["source"], "text": "annual report"}
        tools = Tools()
        plan = collect_complex_evidence(tools, "X5 2025 выручка")
        self.assertEqual(tools.reads, ["S1", "https://www.x5.ru/files/report2025.pdf"])
        self.assertEqual(len(plan["followed_pdf_urls"]), 1)

class ResultsReleasePriorityTests(unittest.TestCase):
    def test_release_queries_maintain_four_company_year_slots(self):
        queries = research_queries('X5 и Магнит за 2024 и 2025 годы: выручка')
        self.assertEqual(len(queries), 4)
        self.assertTrue(all('финансовые результаты' in q for q in queries))
        self.assertTrue(all('4 квартал' in q for q in queries))

    def test_official_compact_financial_results_pdf_first(self):
        from finmas.collection import _priority
        report = {'title': 'Q4 2024 financial results',
                  'url': 'https://www.x5.ru/wp-content/uploads/2025/03/x5_q4_2024_financial_results_rus.pdf'}
        landing = {'title': 'Annual financial reports', 'url': 'https://www.x5.ru/investors/reports'}
        mirror = {'title': 'Q4 2024 financial results', 'url': 'https://example.org/x5_q4_2024_financial_results.pdf'}
        self.assertGreater(_priority(report), _priority(landing))
        self.assertGreater(_priority(landing), _priority(mirror))


class PublicCollectionTests(unittest.TestCase):
    def test_global_query_keeps_comparison_entities_and_year_without_answers(self):
        question = "From May 19th to May 23rd, 2025, what was the closing price (unadjusted) of Tesla in the U.S. stock market that week? How much higher/lower was it than that of Amazon? Keep 2 decimal places."
        queries = public_queries(question)
        self.assertEqual(len(queries), 2)
        self.assertTrue(all(len(q) <= 128 for q in queries))
        self.assertTrue(all(word in queries[1] for word in ("Tesla", "Amazon", "2025")))

    def test_failed_first_read_does_not_stop_alternative_sources(self):
        class Budget:
            class Limits:
                read_calls = 4
                tool_calls = 12
            limits = Limits()
            def __init__(self): self.reads = 0
            def snapshot(self): return {"read_calls": self.reads, "tool_calls": self.reads + 2}
        class Tools:
            def __init__(self): self.budget = Budget()
            def execute(self, name, args, actor):
                if name == "search":
                    return {"results": [{"id": f"S{i}", "url": f"https://example.org/2022-{i}", "title": "2022 annual report"} for i in range(1, 5)]}
                self.budget.reads += 1
                return {"error": "unavailable"} if self.budget.reads == 1 else {"text": "Downloaded teaching page"}
        tools = Tools()
        plan = collect_public_evidence(tools, "GameStop 2022 current assets")
        self.assertEqual(plan["read_attempts"], 4)
        self.assertEqual(len(plan["successful_reads"]), 3)
        self.assertEqual(plan["evidence_status"], "partial")
