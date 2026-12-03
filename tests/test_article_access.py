import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from hrd import engine, translate
from hrd.store import Store, now_iso

class ArticleAccessTests(unittest.TestCase):
    def test_explicit_rbc_paywall_is_not_an_open_article(self):
        page='<script id="__NEXT_DATA__" type="application/json">'+json.dumps({'props':{'pageProps':{'material':{'isPaywall':True}}}})+'</script>'
        page += '<p>' + 'This is only the teaser. '*50 + '</p>'
        self.assertEqual(translate.access_restriction(page),'paywall')
        with tempfile.TemporaryDirectory() as td:
            store=Store(Path(td)/'test.sqlite3')
            with patch.object(translate,'fetch',return_value=(page.encode(),'text/html',200)):
                result=translate.get_article_text(store,'paid','https://rbc.ru/paid','Example')
            self.assertEqual(result['status'],'paywall')
            self.assertEqual(result['blocks'],[])

    def test_subscription_advert_and_other_article_flags_do_not_block_free_article(self):
        page='<nav>Subscribe to our newsletter</nav><script type="application/ld+json">'+json.dumps({'@type':'NewsArticle','isAccessibleForFree':True})+'</script>'
        page += '<script id="__NEXT_DATA__">'+json.dumps({'props':{'pageProps':{'material':{'isPaywall':False},'recommendations':[{'isPaywall':True}]}}})+'</script>'
        self.assertIsNone(translate.access_restriction(page))

    def test_structured_article_paywall_is_respected(self):
        page='<script type="application/ld+json">'+json.dumps({'@graph':[{'@type':'NewsArticle','isAccessibleForFree':False}]})+'</script>'
        self.assertEqual(translate.access_restriction(page),'paywall')

    def test_teaser_does_not_pass_when_full_text_is_unavailable(self):
        for status in ['paywall','short','blocked']:
            with self.subTest(status=status),tempfile.TemporaryDirectory() as td:
                store=Store(Path(td)/'test.sqlite3')
                source=store.one("SELECT * FROM sources WHERE type='rss' LIMIT 1")
                profile=store.save_profile({'name':'Access test','type':'rss','source_ids':[source['id']],
                                            'min_relevance':0,'max_age_days':7,'enrich':False,'enrich_limit':10})
                raw={'link':'https://example.org/article','title':'Минтруд: трудовой договор и увольнение работников',
                     'description':'Работодатели должны соблюдать трудовое законодательство и ТК РФ. '*12,'date':now_iso()}
                job=store.create_job('collect',profile,{})
                with patch.object(engine,'fetch_source',return_value=([raw],{'items':1,'ms':1})), \
                     patch.object(translate,'get_article_text',return_value={'status':status,'http':200,'blocks':[]}):
                    engine.execute(store,job)
                completed=store.get_job(job['id'])
                self.assertEqual(completed['status'],'completed')
                self.assertEqual(completed['funnel']['new'],1)
                self.assertEqual(store.one('SELECT COUNT(*) n FROM articles')['n'],0)
                reasons=store.q("SELECT reason FROM decisions WHERE decision='rejected'")
                self.assertTrue(any('доступ' in r['reason'] or 'текст статьи' in r['reason'] for r in reasons))

if __name__=='__main__':unittest.main()
