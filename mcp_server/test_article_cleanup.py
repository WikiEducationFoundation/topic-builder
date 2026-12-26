"""Offline regression tests: python -m unittest discover -s mcp_server"""

import json
import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch


class ArticleCleanupTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        root = cls.enterClassContext(tempfile.TemporaryDirectory())
        # db initializes its schema and server opens the usage log on import.
        with patch.dict(os.environ, DB_PATH=os.path.join(root, 'test.db'), LOG_DIR=root,
                        AUTH_ENFORCEMENT='none'):
            import db
            import server
        cls.enterClassContext(patch.object(db, 'DB_PATH', os.path.join(root, 'test.db')))
        cls.db = db
        cls.server = server

    def setUp(self):
        self.ctx = SimpleNamespace(session=object())
        self.topic = self._testMethodName
        self.tid, *_ = self.db.create_or_get_topic(self.topic)
        tags, error = self.db.validate_tag_definitions([
            {'name': 'places', 'properties': [
                {'slug': 'country', 'name': 'Country', 'segments': True}]},
            {'name': 'reviewed'},
        ])
        self.assertIsNone(error)
        self.db.replace_topic_tags(self.tid, tags)
        self.db.add_articles(self.tid, [('Alias', 'manual', 4), ('Other', 'list', 1)])
        self.db.set_wikidata_qids(self.tid, {'Alias': 'Q42', 'Other': ''})
        self.db.set_descriptions(self.tid, {'Alias': 'old', 'Other': 'unchanged'})
        self.db.tag_articles_by_titles(self.tid, 'reviewed', ['Alias', 'Other'])
        self.alias = self.db.resolve_titles_to_ids(self.tid, ['Alias'])[0]['Alias']
        self.db.tag_articles_by_titles(self.tid, 'places', ['Alias'])
        self.db.set_tag_property_value(self.tid, 'places', self.alias, 'country', ['Q30', 'Q20'])
        self.api = self.enterContext(patch('wikipedia_api.api_get', return_value={'query': {
            'redirects': [{'from': 'Alias', 'to': 'Target'}],
        }}))

    def snapshot(self):
        articles = self.db.get_all_articles_dict(self.tid)
        ids, _ = self.db.resolve_titles_to_ids(self.tid, list(articles))
        tags = self.db.get_tag_membership_by_title(self.tid)
        return {t: (ids[t], data, dict(tags.get(t, []))) for t, data in articles.items()}

    def test_resolve_redirects(self):
        before = self.snapshot()
        self.server.resolve_redirects(topic=self.topic, ctx=self.ctx, dry_run=True)
        self.assertEqual(self.snapshot(), before)
        self.server.resolve_redirects(topic=self.topic, ctx=self.ctx)
        before['Target'] = before.pop('Alias')
        before['Target'][1]['description'] = None
        self.assertEqual(self.snapshot(), before)

    def test_filter_articles(self):
        before = self.snapshot()
        self.db.add_articles(self.tid, [('List of places', 'manual', None)])
        self.db.tag_articles_by_titles(self.tid, 'reviewed', ['List of places'])
        self.server.filter_articles(topic=self.topic, ctx=self.ctx, remove_disambig=False)
        before['Target'] = before.pop('Alias')
        before['Target'][1]['description'] = None
        self.assertEqual(self.snapshot(), before)
        self.server.filter_articles(topic=self.topic, ctx=self.ctx, resolve_redirects=False,
                                    remove_disambig=False)
        self.assertEqual(self.snapshot(), before)

    def test_merge_into_existing_target(self):
        self.db.add_articles(self.tid, [('Target', 'list', 2)])
        self.db.set_wikidata_qids(self.tid, {'Target': 'Q55'})
        self.db.set_descriptions(self.tid, {'Target': 'current'})
        target = self.db.resolve_titles_to_ids(self.tid, ['Target'])[0]['Target']
        self.db.tag_articles_by_titles(self.tid, 'places', ['Target'])
        self.db.set_tag_property_value(self.tid, 'places', target, 'country', ['Q10', 'Q30'])
        result = json.loads(self.server.resolve_redirects(topic=self.topic, ctx=self.ctx))
        self.assertEqual(result['merged_duplicates'], 1)
        after = self.snapshot()
        self.assertNotIn('Alias', after)
        article_id, data, tags = after['Target']
        self.assertEqual(article_id, target)
        self.assertEqual(data['wikidata_qid'], 'Q55')
        self.assertEqual(data['description'], 'current')
        self.assertEqual(data['score'], 4)
        self.assertCountEqual(data['sources'], ['manual', 'list'])
        self.assertEqual(tags, {'reviewed': [], 'places': [
            {'slug': 'country', 'value_ids': ['Q10', 'Q30', 'Q20']}]})

    def test_aliases_without_existing_target(self):
        self.api.return_value['query']['redirects'].append({'from': 'Other', 'to': 'Target'})
        self.db.set_wikidata_qids(self.tid, {'Alias': None, 'Other': 'Q22'})
        self.server.filter_articles(topic=self.topic, ctx=self.ctx, remove_disambig=False)
        after = self.snapshot()
        self.assertEqual(set(after), {'Target'})
        article_id, data, tags = after['Target']
        self.assertEqual(article_id, self.alias)
        self.assertEqual(data['wikidata_qid'], 'Q22')
        self.assertCountEqual(tags, ['places', 'reviewed'])

    def test_redirect_cycle(self):
        self.api.return_value['query']['redirects'] = [
            {'from': 'Alias', 'to': 'Other'}, {'from': 'Other', 'to': 'Alias'}]
        before = self.snapshot()
        for _, data, _ in before.values():
            data['description'] = None
        self.server.resolve_redirects(topic=self.topic, ctx=self.ctx)
        self.assertEqual(self.snapshot(), {'Alias': before['Other'], 'Other': before['Alias']})

    def test_intentional_clears(self):
        self.server.reset_topic(topic=self.topic, ctx=self.ctx)
        self.assertEqual(self.snapshot(), {})
        self.db.add_articles(self.tid, [('Other', 'manual', 1)])
        self.server.start_topic(self.topic, ctx=self.ctx, fresh=True)
        self.assertEqual(self.snapshot(), {})
