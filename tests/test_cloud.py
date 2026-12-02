import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from hrd import publish
from hrd.geography import source_region
from hrd.store import Store
from cloud_collect import bootstrap, configure, import_rows

class GeographyTests(unittest.TestCase):
    def test_language_does_not_define_country(self):
        for url in ['https://belta.by/article','https://www.sb.by/article','https://sud.ua/article','https://forbes.kz/article']:
            self.assertEqual(source_region(url),'world')
        self.assertEqual(source_region('https://www.rbc.ru/article'),'ru')
        self.assertEqual(source_region('https://rbc.ru.evil.org/article'),'unknown')
        self.assertEqual(source_region('https://t.me/unknown/10'),'unknown')
        self.assertEqual(source_region('https://t.me/mintrudrf/10'),'ru')

class PublisherTests(unittest.TestCase):
    def run_publisher(self, conflict=False, cloud=False):
        calls=[]
        def api(token,method,path,body=None,**kwargs):
            calls.append((method,path,body))
            if '/contents/.hr-cloud.json' in path:return (200 if cloud else 404),{}
            if path.endswith('/git/ref/heads/main'):return 200,{'object':{'sha':'parent'}}
            if path.endswith('/git/commits/parent'):return 200,{'tree':{'sha':'existing-tree'}}
            if path.endswith('/git/trees/existing-tree'):return 200,{'tree':[]}
            if path.endswith('/git/blobs'):return 201,{'sha':'blob'}
            if path.endswith('/git/trees'):return 201,{'sha':'new-tree'}
            if path.endswith('/git/commits'):return 201,{'sha':'new-commit'}
            if method=='PATCH':return (422 if conflict else 200),{}
            raise AssertionError((method,path))
        class Config:
            def set_setting(self,*args):pass
        with patch.object(publish,'_gh',side_effect=api), \
             patch.object(publish,'get_config',return_value={'repo':'test/repo','token':'test'}), \
             patch.object(publish,'check',return_value={'default_branch':'main','empty':False}), \
             patch.object(publish,'_ensure_pages',return_value='https://example.org/'):
            if conflict or cloud:
                with self.assertRaises(publish.PublishError):publish.publish(Config(),{'feed.json.gz':b'new'})
            else:publish.publish(Config(),{'feed.json.gz':b'new'})
        return calls

    def test_preserve_code_workflows_and_history(self):
        calls=self.run_publisher()
        tree=next(body for method,path,body in calls if method=='POST' and path.endswith('/git/trees'))
        self.assertEqual(tree['base_tree'],'existing-tree')
        self.assertEqual([f['path'] for f in tree['tree']],['feed.json.gz'])
        commit=next(body for method,path,body in calls if method=='POST' and path.endswith('/git/commits'))
        self.assertEqual(commit['parents'],['parent'])
        self.assertFalse(next(body for method,path,body in calls if method=='PATCH')['force'])

    def test_conflict_never_forces_or_recreates_branch(self):
        calls=self.run_publisher(conflict=True)
        self.assertFalse(any(method=='POST' and path.endswith('/git/refs') for method,path,_ in calls))

    def test_cloud_owner_blocks_local_publication(self):
        calls=self.run_publisher(cloud=True)
        self.assertTrue(all(method=='GET' for method,_,_ in calls))

class ConfigurationTests(unittest.TestCase):
    def test_configuration_excludes_credentials_and_preserves_profiles(self):
        with tempfile.TemporaryDirectory() as directory:
            store=Store(Path(directory)/'hrd.sqlite3')
            store.set_setting('publish',{'token':'must-not-survive'})
            configure(store)
            self.assertIsNone(store.get_setting('publish'))
            cfg=json.loads((Path(__file__).parents[1]/'config/collection.json').read_text())
            self.assertEqual(len(store.q('SELECT * FROM profiles')),len(cfg['profiles']))
            self.assertEqual(len(store.q('SELECT * FROM sources')),len(cfg['sources']))
            for p in store.q('SELECT * FROM profiles'):
                self.assertIsInstance(p['source_ids'],list)

if __name__=='__main__':unittest.main()
