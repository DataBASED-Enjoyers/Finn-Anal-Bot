"""Regression: a short relevant source must beat an unrelated long page."""
import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from finmas.tools import Tools


class RetrievalV2Tests(unittest.TestCase):
    def test_title_and_rare_entity_beat_very_long_generic_article(self):
        class Budget:
            class Limits:
                tool_text_chars = 6000
            limits = Limits()
        class Journal:
            def write_json(self, *_): pass
        class Client:
            budget = Budget()
            journal = Journal()
        with TemporaryDirectory() as directory:
            path = Path(directory) / 'corpus.json'
            path.write_text(json.dumps({'schema': 1, 'documents': [
                {'url': 'https://example.org/generic', 'title': 'Finance stock history',
                 'text': ('stock history price market ' * 1000)},
                {'url': 'https://example.org/apple-2021', 'title': 'Apple 2021 operating cash flow',
                 'text': 'For FY2021 operating cash flow was 104038 million dollars.'}
            ]}), encoding='utf-8')
            tools = Tools(Client(), corpus=path)
            response = tools.search('Apple 2021 operating cash flow')
            self.assertEqual(response['results'][0]['url'], 'https://example.org/apple-2021')

if __name__ == '__main__':
    unittest.main()
