import gzip
import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

import server
from cloud_collect import bootstrap
from hrd import engine, translate
from hrd.store import Store, now_iso


class ArticleDateTests(unittest.TestCase):
    def prepare(self, date, **extra):
        return engine.JobRunner(None, {'id': 'test'})._prepare(
            {'title': 'Трудовой договор', 'link': 'https://example.org/article', 'date': date, **extra},
            {'name': 'HR', 'type': 'rss'}, datetime(2026, 12, 10, 12, tzinfo=timezone.utc))

    def test_publication_precision_and_missing_dates(self):
        self.assertEqual(self.prepare('2026-12-10T09:30:00+03:00')['published_precision'], 'datetime')
        self.assertEqual(self.prepare('2026-12-10')['published_precision'], 'date')
        for date in (None, 'bad-date', '2027-12-10T09:30:00Z'):
            self.assertEqual(self.prepare(date)['published_precision'], 'unknown')
        self.assertEqual(self.prepare('2026-12-10T09:30:00Z', date_kind='updated')['published_precision'], 'unknown')

    def test_atom_publication_takes_precedence_over_update(self):
        feed = '<feed><entry><title>HR</title><link href="https://example.org/article"/><updated>2026-12-10T10:00:00Z</updated><published>2026-12-09T08:30:00Z</published></entry></feed>'
        item = engine.parse_feed(feed)[0]
        self.assertEqual(item['date'], '2026-12-09T08:30:00Z')
        self.assertEqual(item['date_kind'], 'published')

    def test_snapshot_recovery_preserves_original_added_time(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            store = Store(root / 'db.sqlite3')
            item = {'id': 'a', 'url': 'https://example.org/a', 'title': 'HR', 'published': '2026-12-09T08:30:00Z',
                    'first_seen': '2026-12-10T09:15:00Z', 'published_precision': 'datetime', 'relevance': 30}
            (root / 'feed.json.gz').write_bytes(gzip.compress(json.dumps({'items': [item]}).encode()))
            bootstrap(store, root)
            row = store.one('SELECT * FROM articles')
            self.assertEqual(row['first_seen'], item['first_seen'])
            self.assertEqual(row['published_precision'], 'datetime')
            with patch.object(server, 'STORE', store):
                exported = server.feed_data()['items'][0]
            self.assertEqual(exported['first_seen'], item['first_seen'])
            self.assertEqual(exported['published'], item['published'])

    def test_collection_and_duplicate_keep_added_time_separate(self):
        with tempfile.TemporaryDirectory() as td:
            store = Store(Path(td) / 'db.sqlite3')
            src = store.one("SELECT * FROM sources WHERE type='rss' LIMIT 1")
            profile = store.save_profile({'name': 'Dates', 'type': 'rss', 'source_ids': [src['id']],
                                          'min_relevance': 0, 'max_age_days': 7, 'enrich_limit': 10})
            text = 'Работодатель обязан соблюдать трудовое законодательство и условия трудового договора. ' * 12
            raw = {'link': 'https://example.org/article', 'title': 'Минтруд: трудовой договор и увольнение работников',
                   'description': text, 'date': now_iso()}
            with patch.object(engine, 'fetch_source', return_value=([raw], {'items': 1, 'ms': 1})), \
                 patch.object(translate, 'get_article_text', return_value={'status': 'ok', 'http': 200, 'blocks': [{'type': 'p', 'text': text}]}):
                job = store.create_job('collect', profile, {})
                engine.execute(store, job)
                self.assertEqual(store.get_job(job['id'])['status'], 'completed')
                row = store.one('SELECT * FROM articles')
                self.assertIsNotNone(row)
                self.assertEqual(row['published_precision'], 'datetime')
                store.x('UPDATE articles SET first_seen=?', ('2026-12-01T10:00:00Z',))
                job = store.create_job('collect', profile, {})
                engine.execute(store, job)
                self.assertEqual(store.get_job(job['id'])['status'], 'completed')
                self.assertEqual(store.one('SELECT first_seen FROM articles')['first_seen'], '2026-12-01T10:00:00Z')


if __name__ == '__main__':
    unittest.main()
