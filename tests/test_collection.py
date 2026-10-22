import unittest
from finmas.collection import research_queries, collect_complex_evidence


class CollectorTests(unittest.TestCase):
    def test_c01_four_company_year_queries(self):
        question = 'Сравни рост выручки X5 и Магнита за 2024 и 2025 годы.'
        queries = research_queries(question)
        self.assertEqual(len(queries), 4)
        for company in ('X5', 'Магнит'):
            for year in ('2024', '2025'):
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
