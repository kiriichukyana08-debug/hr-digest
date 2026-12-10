"""
Хранилище HR-дайджеста: SQLite (файл data/hrd.sqlite3).

Таблицы:
  sources    — каталог источников (RSS-ленты и поисковые запросы Bing News)
  profiles   — профили сбора: какие источники, фильтры, расписание
  jobs       — задачи сбора и переразметки, их воронка и прогресс
  job_logs   — журнал этапов задачи (загрузка, фильтрация, сохранение…)
  decisions  — решение по каждому найденному материалу: принят / отклонён и почему
  articles   — материалы ленты (с ручными правками)
  settings   — настройки разметки (категории, ключевые слова, пороги)
"""

from __future__ import annotations

import json
import sqlite3
import threading
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DB_PATH = ROOT / "data" / "hrd.sqlite3"
HERE = Path(__file__).resolve().parent

SCHEDULES = {
    "manual": None,
    "1h": timedelta(hours=1),
    "6h": timedelta(hours=6),
    "12h": timedelta(hours=12),
    "24h": timedelta(days=1),
    "48h": timedelta(days=2),
    "168h": timedelta(days=7),
}

PROFILE_DEFAULTS = {
    "name": "Новый профиль",
    "description": "",
    "type": "rss",
    "source_ids": [],
    "exclude_words": [],
    "min_relevance": 10,
    "max_age_days": 180,
    "max_per_source": 100,
    "enrich": True,
    "enrich_limit": 400,
    "schedule": "manual",
    "first_run_at": None,
    "active": True,
}

SCHEMA = """
CREATE TABLE IF NOT EXISTS sources (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    slug        TEXT UNIQUE NOT NULL,
    name        TEXT NOT NULL,
    type        TEXT NOT NULL,              -- rss | search
    url         TEXT,                       -- для rss
    query       TEXT,                       -- для search
    lang        TEXT,                       -- ru | en (для search)
    topic       TEXT,                       -- тема, под которую написан запрос / подсказка для rss
    region      TEXT NOT NULL DEFAULT 'world',
    general     INTEGER NOT NULL DEFAULT 0, -- общий профиль: нужен HR-якорь
    group_name  TEXT,                       -- группа в каталоге
    custom      INTEGER NOT NULL DEFAULT 0,
    created_at  TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS profiles (
    id             TEXT PRIMARY KEY,
    name           TEXT NOT NULL,
    description    TEXT,
    type           TEXT NOT NULL,            -- rss | search
    source_ids     TEXT NOT NULL DEFAULT '[]',
    exclude_words  TEXT NOT NULL DEFAULT '[]',
    min_relevance  INTEGER NOT NULL DEFAULT 10,
    max_age_days   INTEGER NOT NULL DEFAULT 180,
    max_per_source INTEGER NOT NULL DEFAULT 100,
    enrich         INTEGER NOT NULL DEFAULT 1,
    enrich_limit   INTEGER NOT NULL DEFAULT 400,
    schedule       TEXT NOT NULL DEFAULT 'manual',
    first_run_at   TEXT,
    next_run_at    TEXT,
    active         INTEGER NOT NULL DEFAULT 1,
    created_at     TEXT NOT NULL,
    updated_at     TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS jobs (
    id            TEXT PRIMARY KEY,
    kind          TEXT NOT NULL DEFAULT 'collect',  -- collect | relabel
    profile_id    TEXT,
    profile_name  TEXT,
    trigger       TEXT NOT NULL DEFAULT 'manual',   -- manual | schedule | cli
    status        TEXT NOT NULL DEFAULT 'pending',  -- pending | running | completed | failed | cancelled
    stage         TEXT,
    progress      REAL NOT NULL DEFAULT 0,
    params        TEXT NOT NULL DEFAULT '{}',
    funnel        TEXT NOT NULL DEFAULT '{}',
    by_source     TEXT NOT NULL DEFAULT '{}',
    error_message TEXT,
    cancel        INTEGER NOT NULL DEFAULT 0,
    created_at    TEXT NOT NULL,
    started_at    TEXT,
    finished_at   TEXT
);
CREATE TABLE IF NOT EXISTS job_logs (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id      TEXT NOT NULL,
    ts          TEXT NOT NULL,
    level       TEXT NOT NULL,     -- info | warn | error
    stage       TEXT NOT NULL,
    source      TEXT,
    message     TEXT NOT NULL,
    duration_ms INTEGER,
    meta        TEXT
);
CREATE INDEX IF NOT EXISTS ix_job_logs_job ON job_logs(job_id);
CREATE TABLE IF NOT EXISTS decisions (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id      TEXT NOT NULL,
    ts          TEXT NOT NULL,
    source      TEXT,
    title       TEXT,
    url         TEXT,
    published   TEXT,
    decision    TEXT NOT NULL,     -- saved | duplicate | rejected | relabeled | unchanged
    reason      TEXT,
    category    TEXT,
    categories  TEXT,
    kind        TEXT,
    relevance   INTEGER,
    scores      TEXT,
    matched     TEXT,
    summary     TEXT,
    region      TEXT,
    lang        TEXT,
    image       TEXT,
    article_id  TEXT,
    reviewed    TEXT,             -- ручная отметка проверяющего: ok | wrong | NULL
    repeats     INTEGER NOT NULL DEFAULT 1,  -- в скольких сборах материал встретился с этим же решением
    last_seen   TEXT              -- когда встретился в последний раз (ts — когда решение принято впервые)
);
CREATE INDEX IF NOT EXISTS ix_decisions_job ON decisions(job_id);
CREATE INDEX IF NOT EXISTS ix_decisions_decision ON decisions(decision);
CREATE INDEX IF NOT EXISTS ix_decisions_url ON decisions(url, decision);
CREATE TABLE IF NOT EXISTS articles (
    id            TEXT PRIMARY KEY,
    canonical     TEXT UNIQUE NOT NULL,
    norm_title    TEXT,
    url           TEXT NOT NULL,
    title         TEXT NOT NULL,
    summary       TEXT,
    source        TEXT,
    domain        TEXT,
    lang          TEXT,
    region        TEXT,
    category      TEXT,
    categories    TEXT,
    kind          TEXT,
    relevance     INTEGER,
    scores        TEXT,
    matched       TEXT,
    published     TEXT,
    image         TEXT,
    first_seen    TEXT NOT NULL,
    last_seen     TEXT NOT NULL,
    job_id        TEXT,
    hidden        INTEGER NOT NULL DEFAULT 0,
    manual        INTEGER NOT NULL DEFAULT 0,   -- тема/тип поправлены вручную — переразметка не трогает
    label_version INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS ix_articles_title ON articles(norm_title);
CREATE TABLE IF NOT EXISTS settings (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""


def now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def parse_iso(s: str | None) -> datetime | None:
    if not s:
        return None
    try:
        d = datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


JSON_FIELDS = {"source_ids", "exclude_words", "params", "funnel", "by_source", "meta",
               "categories", "scores", "matched"}


def row_to_dict(row: sqlite3.Row | None) -> dict | None:
    if row is None:
        return None
    d = dict(row)
    for k in JSON_FIELDS & d.keys():
        if isinstance(d[k], str):
            try:
                d[k] = json.loads(d[k])
            except json.JSONDecodeError:
                pass
    return d


class Store:
    _lock = threading.Lock()

    def __init__(self, path: Path = DB_PATH):
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        with self.conn() as c:
            c.executescript(SCHEMA)
            self._migrate(c)
        self._seed()

    @staticmethod
    def _migrate(c: sqlite3.Connection) -> None:
        """Изменения схемы после первой версии."""
        cols = {r[1] for r in c.execute("PRAGMA table_info(articles)")}
        for col, typ in (("title_ru", "TEXT"), ("summary_ru", "TEXT"), ("lead", "TEXT"),
                         ("summary_manual", "INTEGER NOT NULL DEFAULT 0"), ("published_precision", "TEXT")):
            if col not in cols:
                c.execute(f"ALTER TABLE articles ADD COLUMN {col} {typ}")
        c.execute("UPDATE articles SET lead=summary WHERE lead IS NULL")
        cols = {r[1] for r in c.execute("PRAGMA table_info(decisions)")}
        for col, typ in (("repeats", "INTEGER NOT NULL DEFAULT 1"), ("last_seen", "TEXT")):
            if col not in cols:
                c.execute(f"ALTER TABLE decisions ADD COLUMN {col} {typ}")
        c.execute("""CREATE TABLE IF NOT EXISTS article_texts (
            article_id TEXT PRIMARY KEY,
            status     TEXT NOT NULL,      -- ok | short | blocked
            http       INTEGER,
            blocks     TEXT,               -- [{type: h|p, text}]
            fetched_at TEXT NOT NULL)""")
        c.execute("""CREATE TABLE IF NOT EXISTS translations (
            article_id TEXT PRIMARY KEY,
            status     TEXT NOT NULL,      -- full | summary_only
            note       TEXT,
            blocks_en  TEXT,
            blocks_ru  TEXT,
            created_at TEXT NOT NULL)""")

    @contextmanager
    def conn(self):
        c = sqlite3.connect(self.path, timeout=30)
        c.row_factory = sqlite3.Row
        c.execute("PRAGMA journal_mode=WAL")
        c.execute("PRAGMA foreign_keys=ON")
        try:
            yield c
            c.commit()
        finally:
            c.close()

    def q(self, sql: str, args: tuple | list = ()) -> list[dict]:
        with self.conn() as c:
            return [row_to_dict(r) for r in c.execute(sql, args).fetchall()]

    def one(self, sql: str, args: tuple | list = ()) -> dict | None:
        with self.conn() as c:
            return row_to_dict(c.execute(sql, args).fetchone())

    def x(self, sql: str, args: tuple | list = ()) -> int:
        with self.conn() as c:
            cur = c.execute(sql, args)
            return cur.lastrowid or cur.rowcount

    # ------------------------------------------------------------------ seed

    def _seed(self) -> None:
        if not self.one("SELECT 1 AS x FROM settings WHERE key='labeling'"):
            lab = json.loads((HERE / "default_labeling.json").read_text(encoding="utf-8"))
            lab["version"] = 1
            self.set_setting("labeling", lab)
        if self.one("SELECT COUNT(*) AS n FROM sources")["n"] == 0:
            self._seed_sources()
        if self.one("SELECT COUNT(*) AS n FROM profiles")["n"] == 0:
            self._seed_profiles()
        if not self.get_setting("telegram_seeded"):
            self._seed_telegram()

    def _seed_telegram(self) -> None:
        """Telegram-каналы и отдельный профиль для них (один раз; удалённое пользователем не возвращается)."""
        d = json.loads((HERE / "default_sources.json").read_text(encoding="utf-8"))
        ts = now_iso()
        ids = []
        with self.conn() as c:
            for ch in d.get("telegram", []):
                name = ch["name"]
                if name[5:].isupper():  # «TG · СКОРАЯ КАДРОВАЯ ПОМОЩЬ» → «TG · Скорая кадровая помощь»
                    name = name[:5] + name[5:].capitalize()
                c.execute("INSERT OR IGNORE INTO sources(slug,name,type,url,topic,region,general,group_name,created_at) "
                          "VALUES(?,?,?,?,?,?,?,?,?)",
                          ("tg_" + ch["handle"].lower(), name, "telegram", f"https://t.me/s/{ch['handle']}",
                           ch.get("topic"), "ru", 0, ch["group"], ts))
                ids.append(c.execute("SELECT id FROM sources WHERE slug=?", ("tg_" + ch["handle"].lower(),)).fetchone()[0])
        prof = d.get("telegram_profile")
        if prof and ids and not self.one("SELECT 1 AS x FROM profiles WHERE type='telegram'"):
            self.save_profile({**prof, "type": "telegram", "source_ids": ids, "active": True})
        self.set_setting("telegram_seeded", True)

    def _seed_sources(self) -> None:
        d = json.loads((HERE / "default_sources.json").read_text(encoding="utf-8"))
        ts = now_iso()
        with self.conn() as c:
            for f in d["feeds"]:
                group = ("Россия · общие ленты" if f.get("general") else "Россия · HR") if f["region"] == "ru" \
                    else ("Мир · общие ленты" if f.get("general") else "Мир · HR-издания")
                c.execute(
                    "INSERT INTO sources(slug,name,type,url,topic,region,general,group_name,created_at) "
                    "VALUES(?,?,?,?,?,?,?,?,?)",
                    (slugify(f["name"]), f["name"], "rss", f["url"], f.get("hint"), f["region"],
                     int(bool(f.get("general"))), group, ts))
            for topic, by_lang in d["bing"].items():
                for lang, queries in by_lang.items():
                    for q in queries:
                        c.execute(
                            "INSERT INTO sources(slug,name,type,query,lang,topic,region,general,group_name,created_at) "
                            "VALUES(?,?,?,?,?,?,?,?,?,?)",
                            (f"bing_{lang}_{slugify(q)}", q, "search", q, lang, topic,
                             "ru" if lang == "ru" else "world", 1,
                             f"Поиск Bing · {'русский' if lang == 'ru' else 'английский'}", ts))

    def _seed_profiles(self) -> None:
        src = self.q("SELECT id, type, region, lang FROM sources")
        ids = lambda pred: [s["id"] for s in src if pred(s)]
        presets = [
            ("HR — российские RSS", "Хабр, деловые и бухгалтерские ленты: только материалы с HR-признаками.",
             "rss", ids(lambda s: s["type"] == "rss" and s["region"] == "ru")),
            ("HR — зарубежные издания", "HR Dive, Personnel Today, ERE, AIHR, Josh Bersin, HR Grapevine и др.",
             "rss", ids(lambda s: s["type"] == "rss" and s["region"] == "world")),
            ("Поиск Bing — русский", "Тематические запросы по 7 темам, включая кейсы и опыт компаний.",
             "search", ids(lambda s: s["type"] == "search" and s["lang"] == "ru")),
            ("Поиск Bing — английский", "Тематические запросы на английском: employment law, total rewards, TA и т.д.",
             "search", ids(lambda s: s["type"] == "search" and s["lang"] == "en")),
        ]
        for name, desc, typ, sids in presets:
            self.save_profile({"name": name, "description": desc, "type": typ, "source_ids": sids,
                               "schedule": "manual", "active": True})

    # -------------------------------------------------------------- settings

    def get_setting(self, key: str, default=None):
        r = self.one("SELECT value FROM settings WHERE key=?", (key,))
        return json.loads(r["value"]) if r else default

    def set_setting(self, key: str, value) -> None:
        self.x("INSERT INTO settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
               (key, json.dumps(value, ensure_ascii=False)))

    # -------------------------------------------------------------- profiles

    def save_profile(self, data: dict, pid: str | None = None) -> dict:
        ts = now_iso()
        cur = self.get_profile(pid) if pid else None
        p = {**PROFILE_DEFAULTS, **(cur or {}), **{k: v for k, v in data.items() if k in PROFILE_DEFAULTS}}
        if not p.get("first_run_at"):
            p["first_run_at"] = None
        schedule_changed = not cur or cur["schedule"] != p["schedule"] or cur["first_run_at"] != p["first_run_at"]
        p["next_run_at"] = compute_next_run(p["schedule"], p["first_run_at"],
                                            None if schedule_changed else cur.get("next_run_at"))
        fields = list(PROFILE_DEFAULTS) + ["next_run_at"]
        vals = []
        for f in fields:
            v = p.get(f)
            if f in ("source_ids", "exclude_words"):
                v = json.dumps(v or [], ensure_ascii=False)
            elif f in ("enrich", "active"):
                v = int(bool(v))
            elif f in ("min_relevance", "max_age_days", "max_per_source", "enrich_limit"):
                v = int(v)
            vals.append(v)
        if cur:
            self.x(f"UPDATE profiles SET {', '.join(f + '=?' for f in fields)}, updated_at=? WHERE id=?",
                   (*vals, ts, pid))
        else:
            pid = uuid.uuid4().hex[:12]
            self.x(f"INSERT INTO profiles(id, {', '.join(fields)}, created_at, updated_at) "
                   f"VALUES(?, {', '.join('?' * len(fields))}, ?, ?)", (pid, *vals, ts, ts))
        return self.get_profile(pid)

    def get_profile(self, pid: str | None) -> dict | None:
        return self.one("SELECT * FROM profiles WHERE id=?", (pid,)) if pid else None

    # ------------------------------------------------------------------ jobs

    def create_job(self, kind: str, profile: dict | None, params: dict, trigger: str = "manual") -> dict:
        jid = uuid.uuid4().hex[:12]
        self.x("INSERT INTO jobs(id,kind,profile_id,profile_name,trigger,status,stage,params,created_at) "
               "VALUES(?,?,?,?,?,?,?,?,?)",
               (jid, kind, profile["id"] if profile else None,
                profile["name"] if profile else params.get("title") or
                {"relabel": "Переразметка", "translate": "Перевод анонсов", "resummarize": "Пересборка описаний"}.get(kind, "Разовый запуск"),
                trigger, "pending", "queued", json.dumps(params, ensure_ascii=False), now_iso()))
        return self.get_job(jid)

    def get_job(self, jid: str) -> dict | None:
        return self.one("SELECT * FROM jobs WHERE id=?", (jid,))

    def update_job(self, jid: str, **fields) -> None:
        if not fields:
            return
        sets, vals = [], []
        for k, v in fields.items():
            sets.append(f"{k}=?")
            vals.append(json.dumps(v, ensure_ascii=False) if isinstance(v, (dict, list)) else v)
        self.x(f"UPDATE jobs SET {', '.join(sets)} WHERE id=?", (*vals, jid))

    def log(self, jid: str, stage: str, message: str, level: str = "info", source: str | None = None,
            duration_ms: int | None = None, meta: dict | None = None) -> None:
        self.x("INSERT INTO job_logs(job_id,ts,level,stage,source,message,duration_ms,meta) VALUES(?,?,?,?,?,?,?,?)",
               (jid, now_iso(), level, stage, source, message, duration_ms,
                json.dumps(meta, ensure_ascii=False) if meta else None))


def compute_next_run(schedule: str, first_run_at: str | None, current: str | None) -> str | None:
    step = SCHEDULES.get(schedule or "manual")
    if not step:
        return None
    if current:
        return current
    first = parse_iso(first_run_at)
    now = datetime.now(timezone.utc)
    if first and first > now:
        return first.replace(microsecond=0).isoformat()
    return (now + timedelta(seconds=5)).replace(microsecond=0).isoformat()


_TRANSLIT = str.maketrans({
    "а": "a", "б": "b", "в": "v", "г": "g", "д": "d", "е": "e", "ё": "e", "ж": "zh", "з": "z", "и": "i",
    "й": "y", "к": "k", "л": "l", "м": "m", "н": "n", "о": "o", "п": "p", "р": "r", "с": "s", "т": "t",
    "у": "u", "ф": "f", "х": "h", "ц": "c", "ч": "ch", "ш": "sh", "щ": "sch", "ъ": "", "ы": "y", "ь": "",
    "э": "e", "ю": "yu", "я": "ya",
})


def slugify(s: str) -> str:
    import re
    s = s.lower().translate(_TRANSLIT)
    return re.sub(r"[^a-z0-9]+", "_", s).strip("_")[:60] or uuid.uuid4().hex[:8]
