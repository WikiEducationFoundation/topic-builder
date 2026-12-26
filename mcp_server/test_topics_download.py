"""Offline regression tests: python -m unittest discover -s mcp_server"""

import asyncio
import csv
import os
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

from starlette.requests import Request


class TopicsDownloadTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        root = self.enterContext(tempfile.TemporaryDirectory())
        path = os.path.join(root, 'topics.db')
        self.enterContext(patch.dict(os.environ, DB_PATH=path, EXPORT_DIR=root))
        import db
        import topics_ui
        self.enterContext(patch.object(db, 'DB_PATH', path))
        db.init_db()
        self.db = db
        self.ui = topics_ui
        topic, *_ = db.create_or_get_topic('Planets')
        assert topic is not None
        self.topic = topic
        db.set_topic_owner(self.topic, 'Observer')
        db.add_articles(self.topic, [('Earth', 'manual', 5), ('Mars', 'manual', None)])
        self.token, _ = db.create_auth_token('Observer')
        self.simple = Path(root, 'topic-articles-planets.csv')
        self.enriched = Path(root, 'topic-articles-planets-enriched.csv')

    def request(self, token, query=b''):
        cookie = f'{self.ui.SESSION_COOKIE}={token}'.encode()
        return Request({'type': 'http', 'headers': [(b'cookie', cookie)],
                        'path_params': {'slug': 'planets'}, 'query_string': query})

    async def test_other_requests_can_run_during_enrichment(self):
        loop = asyncio.get_running_loop()
        started = asyncio.Event()
        release = threading.Event()

        def pageprops(_url, params):
            loop.call_soon_threadsafe(started.set)
            if not release.wait(timeout=2):
                raise TimeoutError('The topics index could not run during the download')
            return {'query': {'pages': [
                {'title': title, 'pageprops': {'wikibase-shortdesc': 'planet'}}
                for title in params['titles'].split('|')]}}

        with patch('wikipedia_api.api_get', pageprops):
            download = asyncio.create_task(self.ui.topics_download(
                self.request(self.token, b'enriched=yes')))
            try:
                await asyncio.wait_for(started.wait(), timeout=3)
                index = await self.ui.topics_index(self.request(self.token))
                self.assertEqual(index.status_code, 200)
                self.assertFalse(download.done())
            finally:
                release.set()
                response = await download

        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.headers['location'], '/exports/' + self.enriched.name)
        with self.enriched.open(encoding='utf-8-sig', newline='') as f:
            self.assertEqual([(r['title'], r['description']) for r in csv.DictReader(f)],
                             [('Earth', 'planet'), ('Mars', 'planet')])
        self.assertEqual(self.db.get_undescribed_titles(self.topic), [])

    async def test_deadline_preserves_last_export_and_retries_pending_titles(self):
        self.enriched.write_bytes(b'previous export')
        with patch.object(self.ui, 'DOWNLOAD_BUDGET_S', 0), \
                patch('wikipedia_api.api_get', side_effect=AssertionError('expired budget')):
            response = await self.ui.topics_download(self.request(self.token, b'enriched=1'))
        self.assertEqual(response.status_code, 503)
        self.assertEqual(self.enriched.read_bytes(), b'previous export')
        self.assertEqual(self.db.get_undescribed_titles(self.topic), ['Earth', 'Mars'])

        self.db.set_descriptions(self.topic, {'Earth': 'planet', 'Mars': ''})
        response = await self.ui.topics_download(self.request(self.token, b'enriched=1'))
        self.assertEqual(response.status_code, 302)
        self.assertIn(b'Earth,,planet', self.enriched.read_bytes())

    async def test_download_does_not_reuse_a_filtered_mcp_export(self):
        self.ui.csv_export.write_topic_csv(self.topic, 'Planets', 'en', scored_only=True)
        self.assertEqual(self.simple.read_bytes(), b'Earth\r\n')
        response = await self.ui.topics_download(self.request(self.token))
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.headers['location'], '/exports/' + self.simple.name)
        self.assertEqual(self.simple.read_bytes(), b'Earth\r\nMars\r\n')

    async def test_non_owner_cannot_regenerate_export(self):
        other, _ = self.db.create_auth_token('Visitor')
        response = await self.ui.topics_download(self.request(other))
        self.assertEqual(response.status_code, 403)
        self.assertFalse(self.simple.exists())
