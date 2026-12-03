import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from hrd.engine import Classifier
from hrd.store import Store, now_iso
from cloud_collect import audit_existing_hr_context, import_rows

TITLE='Президент Индонезии допустил увольнения в полиции из-за скандала с прослушкой'
BODY='Прабово Субианто не исключил, что за отставкой руководителя своей администрации и экс-главы национальной полиции Листио Сигита Прабово могут последовать еще несколько человек.'

class ContextTests(unittest.TestCase):
    def setUp(self):
        cfg=json.loads((Path(__file__).parents[1]/'config/collection.json').read_text())
        self.clf=Classifier(cfg['labeling'])
        self.source={'name':'ТАСС','general':1,'type':'rss'}

    def test_political_dismissal_is_rejected_even_with_labor_search_hint(self):
        result=self.clf.classify(TITLE,BODY,self.source,query_topic='labor_law')
        self.assertFalse(result['accepted'])
        self.assertIn('политическая',result['reason'])

    def test_business_layoffs_remain_hr_but_are_not_automatically_labor_law(self):
        result=self.clf.classify('Компания сократит 500 сотрудников','Массовое сокращение штата компании',self.source,query_topic='labor_law')
        self.assertTrue(result['accepted'])
        self.assertNotIn('labor_law',result['categories'])

    def test_real_dismissal_law_and_presidential_labor_law_are_kept(self):
        examples=[('Суд признал увольнение работника незаконным','Работодатель нарушил трудовой договор и ТК РФ'),
                  ('Президент подписал изменения в трудовой кодекс о гарантиях работников','Трудовой кодекс РФ защищает трудовые права работников.'),
                  ('Суд признал увольнение сотрудника полиции незаконным','Работодатель должен восстановить сотрудника на работе по трудовому договору.')]
        for title,body in examples:
            with self.subTest(title=title):
                result=self.clf.classify(title,body,self.source)
                self.assertTrue(result['accepted'])
                self.assertIn('labor_law',result['categories'])

    def test_existing_bad_card_is_hidden_without_removing_legitimate_article(self):
        with tempfile.TemporaryDirectory() as td:
            store=Store(Path(td)/'test.sqlite3')
            common={'source':'ТАСС','lang':'ru','region':'ru','category':'labor_law','categories':['labor_law'],
                    'kind':'news','relevance':30,'published':now_iso(),'first_seen':now_iso(),'last_seen':now_iso()}
            import_rows(store,'articles',[{**common,'id':'politics','canonical':'https://tass.ru/28379617','url':'https://tass.ru/28379617','title':TITLE,'summary':BODY},
                                        {**common,'id':'law','canonical':'https://tass.ru/labor','url':'https://tass.ru/labor','title':'Трудовой кодекс и права работников','summary':'Работодатели должны соблюдать трудовое законодательство'}])
            audit_existing_hr_context(store)
            self.assertEqual(store.one("SELECT hidden FROM articles WHERE id='politics'")['hidden'],1)
            self.assertEqual(store.one("SELECT hidden FROM articles WHERE id='law'")['hidden'],0)
            self.assertEqual(store.one('SELECT COUNT(*) n FROM articles')['n'],2)

    def test_refined_audit_restores_good_cards_from_the_first_pass_but_not_paywalls(self):
        with tempfile.TemporaryDirectory() as td:
            root=Path(td);store=Store(root/'test.sqlite3')
            common={'source':'HR','lang':'ru','region':'ru','category':'labor_law','categories':['labor_law'],
                    'kind':'news','relevance':30,'published':now_iso(),'first_seen':now_iso(),'last_seen':now_iso(),'hidden':1}
            import_rows(store,'articles',[{**common,'id':'good','canonical':'https://example.org/good','url':'https://example.org/good','title':'Как оформить отсутствие совместителя в командировке','summary':'Роструд разъяснил кадровый вопрос.'},
                                        {**common,'id':'paid','canonical':'https://example.org/paid','url':'https://example.org/paid','title':'Трудовой кодекс','summary':'Только анонс'}])
            store.x('INSERT INTO article_texts(article_id,status,http,blocks,fetched_at) VALUES(?,?,?,?,?)',('paid','paywall',200,'[]',now_iso()))
            store.set_setting('hr_context_review_v1',{'excluded':2})
            (root/'config').mkdir()
            (root/'config/context-review-baseline.json').write_text(json.dumps([{'id':i,'category':'labor_law','categories':['labor_law']} for i in ['good','paid']]))
            with patch('cloud_collect.ROOT',root):audit_existing_hr_context(store)
            self.assertEqual(store.one("SELECT hidden FROM articles WHERE id='good'")['hidden'],0)
            self.assertEqual(store.one("SELECT hidden FROM articles WHERE id='paid'")['hidden'],1)

if __name__=='__main__':unittest.main()
