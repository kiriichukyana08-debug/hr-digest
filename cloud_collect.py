#!/usr/bin/env python3
"""Hourly collector using the existing engine and public configuration only."""
import argparse
import gzip
import json
import os
import sqlite3
import sys
from pathlib import Path
from datetime import datetime, timedelta, timezone
from hrd import engine
from hrd.geography import source_region
from hrd.store import Store, now_iso

ROOT = Path(__file__).resolve().parent
PUBLIC_FILES = ['meta.json', 'feed.json.gz', 'admin.json.gz', 'decisions.json.gz', 'index.html', 'robots.txt', '.nojekyll']

def import_rows(store, table, rows):
    # Table names are fixed by this program, never taken from imported content.
    with store.conn() as conn:
        columns = {r[1] for r in conn.execute(f'PRAGMA table_info({table})')}
        for row in rows:
            values = {k: json.dumps(v, ensure_ascii=False) if isinstance(v, (dict, list)) else v
                      for k, v in row.items() if k in columns}
            keys = list(values)
            conn.execute(f'INSERT OR REPLACE INTO {table} ({",".join(keys)}) VALUES ({",".join("?" for _ in keys)})', list(values.values()))

def configure(store):
    cfg = json.loads((ROOT / 'config/collection.json').read_text())
    store.x('DELETE FROM sources')
    store.x('DELETE FROM profiles')
    import_rows(store, 'sources', cfg['sources'])
    import_rows(store, 'profiles', cfg['profiles'])
    store.set_setting('labeling', cfg['labeling'])
    # A cached DB is never allowed to retain credentials or publishing settings.
    store.x("DELETE FROM settings WHERE key NOT IN ('labeling','telegram_seeded','article_access_review_v1','hr_context_review_v1','hr_context_review_v2')")
    store.set_setting('telegram_seeded', True)

def bootstrap(store, public_dir):
    if store.one('SELECT COUNT(*) n FROM articles')['n']:
        return
    path = public_dir / 'feed.json.gz'
    if not path.exists():
        raise RuntimeError('Missing public feed for safe bootstrap')
    feed = json.loads(gzip.decompress(path.read_bytes()))
    if not feed.get('items'):
        raise RuntimeError('Empty bootstrap feed')
    ts = now_iso()
    rows = []
    for it in feed['items']:
        rows.append({**it, 'canonical':engine.canonical_url(it['url']),
                     'norm_title':engine.norm_title(it['title']), 'first_seen':it.get('first_seen') or ts,
                     'last_seen':ts, 'label_version':store.get_setting('labeling').get('version',1),
                     'scores':{}, 'matched':{}})
    import_rows(store, 'articles', rows)

def normalize(store):
    with store.conn() as conn:
        for row in conn.execute('SELECT id,url FROM articles').fetchall():
            conn.execute('UPDATE articles SET region=? WHERE id=?', (source_region(row['url']),row['id']))

def audit_existing_rbc(store):
    """Recheck existing RBC cards once, including descriptions cached before the fix."""
    if store.get_setting('article_access_review_v1'):
        return
    from concurrent.futures import ThreadPoolExecutor
    from urllib.parse import urlsplit
    from hrd.translate import get_article_text
    rows = [r for r in store.q('SELECT id,url,title FROM articles WHERE hidden=0')
            if (urlsplit(r['url']).hostname or '').lower().removeprefix('www.') in ('rbc.ru','pro.rbc.ru')]
    known = 'https://www.rbc.ru/business/03/12/2026/6b0ea2489100213a9c31eb1c'
    def check(row):
        result = get_article_text(store,row['id'],row['url'],row['title'],refresh=True)
        return row,result['status']
    blocked = []
    with ThreadPoolExecutor(max_workers=6) as pool:
        for row,status in pool.map(check,rows):
            if status == 'paywall' or row['url'] == known:
                store.x('UPDATE articles SET hidden=1 WHERE id=?',(row['id'],))
                blocked.append({'id':row['id'],'url':row['url'],'reason':'paywall'})
    store.set_setting('article_access_review_v1',{'checked_at':now_iso(),'reviewed':len(rows),'excluded':blocked})
    print(json.dumps({'access_review':'RBC','reviewed':len(rows),'paywall_excluded':len(blocked)},ensure_ascii=False),flush=True)

def audit_existing_hr_context(store):
    if store.get_setting('hr_context_review_v2'):
        return
    from hrd.relevance_guard import off_topic_reason, labor_law_evidence, business_layoff
    # Undo the overly broad first pass, using only cards visible in the verified
    # pre-review public feed. Never unhide a confirmed paywall or political card.
    restored = 0
    if store.get_setting('hr_context_review_v1'):
        baseline=json.loads((ROOT/'config/context-review-baseline.json').read_text())
        for before in baseline:
            row=store.one('SELECT a.id,a.title,a.summary,a.hidden,a.manual,t.status FROM articles a LEFT JOIN article_texts t ON t.article_id=a.id WHERE a.id=?',(before['id'],))
            if not row or row.get('manual') or row.get('status')=='paywall' or off_topic_reason(row['title'],row.get('summary') or ''):
                continue
            store.x('UPDATE articles SET hidden=0,category=?,categories=? WHERE id=?',(before['category'],json.dumps(before['categories']),before['id']))
            restored += int(bool(row['hidden']))
    excluded = reassigned = 0
    for row in store.q('SELECT id,title,summary,categories,category FROM articles WHERE hidden=0 AND manual=0'):
        text = row['title'] + '. ' + (row['summary'] or '')
        if off_topic_reason(row['title'],row['summary'] or ''):
            store.x('UPDATE articles SET hidden=1 WHERE id=?',(row['id'],));excluded += 1
            continue
        cats = row['categories'] or [row['category']]
        if 'labor_law' in cats and not labor_law_evidence(text) and business_layoff(text):
            cats = [c for c in cats if c != 'labor_law']
            if not cats:cats = ['corporate']
            if cats:
                store.x('UPDATE articles SET category=?,categories=? WHERE id=?',(cats[0],json.dumps(cats),row['id']));reassigned += 1
    store.set_setting('hr_context_review_v2',{'checked_at':now_iso(),'excluded':excluded,'reassigned':reassigned,'restored':restored})
    print(json.dumps({'hr_context_review':True,'excluded':excluded,'reassigned':reassigned,'restored':restored}),flush=True)

def export_public(store, output, check_time):
    import server
    server.STORE = store
    feed = server.feed_data()
    if not feed.get('items'):
        raise RuntimeError('Refusing to publish an empty feed')
    admin = server.snapshot_data(server.PUBLISH_DAYS)
    admin['dashboard']['cloud_collection'] = {'checked_at':check_time,'scheduler':'GitHub Actions','interval_minutes':60}
    decisions = server.decisions_data(server.PUBLISH_DAYS)
    files = {'feed.json.gz':server.gz_json(feed), 'admin.json.gz':server.gz_json(admin),
             'decisions.json.gz':server.gz_json(decisions)}
    meta = {'version':check_time,'sizes':{k.removesuffix('.json.gz'):len(v) for k,v in files.items()},
            'collector':'github-actions','last_successful_collection':check_time}
    files['meta.json'] = json.dumps(meta).encode()
    files['index.html'] = server.snapshot_shell({'version':None,**server.view_templates()}, './').encode()
    files['robots.txt'] = b'User-agent: *\nDisallow: /\n'
    files['.nojekyll'] = b''
    output.mkdir(parents=True,exist_ok=True)
    for name,data in files.items():
        (output/name).write_bytes(data)
    return len(feed['items'])

def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--export-only',action='store_true')
    parser.add_argument('--bootstrap-dir',type=Path,default=ROOT)
    parser.add_argument('--output',type=Path,default=ROOT/'public')
    args = parser.parse_args()
    store = Store()
    configure(store)
    bootstrap(store,args.bootstrap_dir)
    store.x("UPDATE jobs SET status='failed',finished_at=?,error_message='Previous runner interrupted' WHERE status IN ('pending','running')",(now_iso(),))
    total_sources = failed_sources = found = failed_jobs = 0
    if not args.export_only:
        profiles = store.q('SELECT * FROM profiles WHERE active=1 ORDER BY created_at')
        if not profiles:
            raise RuntimeError('No active profiles')
        for profile in profiles:
            print('Collecting:',profile['name'],flush=True)
            job = store.create_job('collect',profile,{},trigger='schedule')
            engine.execute(store,job)
            done = store.get_job(job['id']); funnel = done.get('funnel') or {}
            total_sources += funnel.get('sources',0); failed_sources += funnel.get('sources_failed',0)
            found += funnel.get('found',0); failed_jobs += done['status'] != 'completed'
            print(json.dumps({'profile':profile['name'],'status':done['status'],'funnel':funnel},ensure_ascii=False),flush=True)
        if failed_jobs or not total_sources or failed_sources > total_sources / 2 or not found:
            raise RuntimeError('Collection health check failed; keeping the last published feed')
    normalize(store)
    audit_existing_rbc(store)
    audit_existing_hr_context(store)
    cutoff=(datetime.now(timezone.utc)-timedelta(days=30)).isoformat()
    store.x('DELETE FROM job_logs WHERE ts<?',(cutoff,))
    store.x('DELETE FROM decisions WHERE ts<?',(cutoff,))
    store.x('DELETE FROM jobs WHERE created_at<?',(cutoff,))
    stamp=now_iso()
    count=export_public(store,args.output,stamp)
    with store.conn() as c:
        c.execute('PRAGMA wal_checkpoint(TRUNCATE)')
    print(json.dumps({'articles':count,'checked_at':stamp,'sources':total_sources,'sources_failed':failed_sources}))

if __name__=='__main__':
    main()
