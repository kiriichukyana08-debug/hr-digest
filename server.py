#!/usr/bin/env python3
"""
HR-дайджест — локальный сервер.

  python3 server.py            → http://127.0.0.1:8770
  Лента:  /            Сбор (pipeline): /admin

Внутри: HTTP API, один фоновый воркер (выполняет задачи по очереди)
и планировщик (запускает профили по расписанию).
"""

from __future__ import annotations

import csv
import io
import json
import re
import sys
import threading
import time
import webbrowser
from datetime import datetime, timedelta, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from hrd import engine, publish, telegram, translate
from hrd.store import SCHEDULES, Store, now_iso, parse_iso, slugify

ROOT = Path(__file__).resolve().parent
WEB = ROOT / "web"
HOST, PORT = "127.0.0.1", 8770
STORE = Store()
WAKE = threading.Event()

# --------------------------------------------------------------------------
# Воркер и планировщик
# --------------------------------------------------------------------------

def worker_loop() -> None:
    while True:
        job = STORE.one("SELECT * FROM jobs WHERE status='pending' ORDER BY created_at LIMIT 1")
        if not job:
            WAKE.wait(timeout=3)
            WAKE.clear()
            continue
        if job["cancel"]:
            STORE.update_job(job["id"], status="cancelled", finished_at=now_iso())
            continue
        engine.execute(STORE, job)
        PUBLISH["dirty"] = True


# --------------------------------------------------------------------------
# Публикация в интернет (GitHub Pages) — для «живого» файла руководителя
# --------------------------------------------------------------------------

PUBLISH = {"dirty": False, "last_try": 0.0, "lock": threading.Lock()}
PUBLISH_EVERY_S = 300  # не чаще раза в 5 минут
PUBLISH_DAYS = 14  # в интернет выкладываются задачи, логи и журнал решений за столько дней
FILE_DAYS = 7      # столько же — во встроенной копии файла для отправки (она нужна, только если сеть не пускает к свежим данным)


def do_publish() -> dict:
    """Собирает свежую ленту и выкладывает её. Одновременно идёт только одна публикация."""
    if not PUBLISH["lock"].acquire(blocking=False):
        raise publish.PublishError("Публикация уже идёт")
    try:
        PUBLISH["last_try"] = time.time()
        version = now_iso()
        feed, admin = gz_json(feed_data()), gz_json(snapshot_data(PUBLISH_DAYS))
        decisions = gz_json(decisions_data(PUBLISH_DAYS))
        meta = {"version": version, "sizes": {"feed": len(feed), "admin": len(admin), "decisions": len(decisions)}}
        files = {
            "meta.json": json.dumps(meta).encode("utf-8"),
            "feed.json.gz": feed,
            "admin.json.gz": admin,
            "decisions.json.gz": decisions,
            # страница сайта: только шаблоны, данные загружаются с того же сайта
            "index.html": snapshot_shell({"version": None, **view_templates()}, "./").encode("utf-8"),
            "robots.txt": b"User-agent: *\nDisallow: /\n",
            ".nojekyll": b"",
        }
        try:
            status = publish.publish(STORE, files)
        except publish.PublishError as e:
            publish.record_error(STORE, str(e))
            raise
        PUBLISH["dirty"] = False
        return status
    finally:
        PUBLISH["lock"].release()


def maybe_publish() -> None:
    cfg = publish.get_config(STORE)
    if not (cfg.get("enabled") and PUBLISH["dirty"]) or time.time() - PUBLISH["last_try"] < PUBLISH_EVERY_S:
        return
    q = queue()
    if q["pending"] or q["running"]:
        return  # ждём, пока закончатся все задачи, чтобы выложить один раз
    def run():
        try:
            do_publish()
        except Exception as e:  # noqa: BLE001 — ошибка видна во вкладке «Публикация»
            print("Публикация:", e, file=sys.stderr)
    threading.Thread(target=run, daemon=True, name="publish").start()


def maybe_resume_translation() -> None:
    """Если есть зарубежные материалы без перевода — дозапускаем перевод (не чаще раза в 30 минут)."""
    pending = STORE.one("SELECT COUNT(*) AS n FROM articles WHERE lang!='ru' AND hidden=0 "
                        "AND (title_ru IS NULL OR summary_ru IS NULL)")["n"]
    if not pending:
        return
    recent = STORE.one("SELECT id FROM jobs WHERE kind='translate' AND (status IN ('pending','running') "
                       "OR created_at >= ?)", ((datetime.now(timezone.utc) - timedelta(minutes=30)).isoformat(),))
    if not recent:
        STORE.create_job("translate", None, {"title": "Перевод анонсов (дозапуск)"}, trigger="schedule")
        WAKE.set()


FRESH_HOURS = 3  # при включении и пробуждении компьютера обновляем ленту, если последний сбор старше


def refresh_if_stale(reason: str) -> None:
    """Компьютер включился или проснулся: если лента давно не обновлялась — запускаем активные профили сразу."""
    last = parse_iso((STORE.one("SELECT MAX(created_at) AS t FROM jobs WHERE kind='collect'") or {}).get("t"))
    now = datetime.now(timezone.utc)
    if last and now - last < timedelta(hours=FRESH_HOURS):
        return
    ago = f"{(now - last).total_seconds() / 3600:.0f} ч назад" if last else "ещё не было"
    for p in STORE.q("SELECT * FROM profiles WHERE active=1 AND schedule!='manual'"):
        if STORE.one("SELECT 1 AS x FROM jobs WHERE profile_id=? AND status IN ('pending','running')", (p["id"],)):
            continue
        job = STORE.create_job("collect", p, {}, trigger="wake")
        STORE.log(job["id"], "start", f"Автоматический запуск: {reason}, последний сбор {ago}")
        step = SCHEDULES[p["schedule"]]  # следующее плановое обновление — отсчитываем от сейчас
        STORE.x("UPDATE profiles SET next_run_at=? WHERE id=?", ((now + step).replace(microsecond=0).isoformat(), p["id"]))
    WAKE.set()


def scheduler_loop() -> None:
    last_tr = 0.0
    last_tick = time.time()
    try:
        refresh_if_stale("сервер запущен (компьютер включён)")
    except Exception as e:  # noqa: BLE001
        print("Обновление при запуске:", e, file=sys.stderr)
    while True:
        if time.time() - last_tick > 120:  # цикл спит 20 с; большой разрыв — компьютер был в режиме сна
            try:
                refresh_if_stale("компьютер проснулся")
            except Exception as e:  # noqa: BLE001
                print("Обновление после сна:", e, file=sys.stderr)
        last_tick = time.time()
        try:
            maybe_publish()
        except Exception as e:  # noqa: BLE001
            print("Публикация:", e, file=sys.stderr)
        if time.time() - last_tr > 300:
            last_tr = time.time()
            try:
                maybe_resume_translation()
            except Exception as e:  # noqa: BLE001 — планировщик не должен падать
                print("Дозапуск перевода:", e, file=sys.stderr)
        now = datetime.now(timezone.utc)
        for p in STORE.q("SELECT * FROM profiles WHERE active=1 AND schedule!='manual' AND next_run_at IS NOT NULL"):
            due = parse_iso(p["next_run_at"])
            if not due or due > now:
                continue
            busy = STORE.one("SELECT 1 AS x FROM jobs WHERE profile_id=? AND status IN ('pending','running')", (p["id"],))
            if not busy:
                STORE.create_job("collect", p, {}, trigger="schedule")
                WAKE.set()
            step = SCHEDULES[p["schedule"]]
            nxt = due
            while nxt <= now:
                nxt += step
            STORE.x("UPDATE profiles SET next_run_at=? WHERE id=?", (nxt.replace(microsecond=0).isoformat(), p["id"]))
        time.sleep(20)


def recover_interrupted() -> None:
    for j in STORE.q("SELECT id FROM jobs WHERE status='running'"):
        STORE.update_job(j["id"], status="failed", error_message="прервано перезапуском сервера", finished_at=now_iso())
        STORE.log(j["id"], "error", "Задача прервана: сервер был остановлен во время выполнения", "error")


def import_legacy() -> None:
    """Первый запуск: переносим материалы из прежнего data/news.json, чтобы лента не была пустой."""
    legacy = ROOT / "data" / "news.json"
    if not legacy.exists() or STORE.one("SELECT COUNT(*) AS n FROM articles")["n"]:
        return
    data = json.loads(legacy.read_text(encoding="utf-8"))
    ts = now_iso()
    for it in data.get("items", []):
        STORE.x("INSERT OR IGNORE INTO articles(id,canonical,norm_title,url,title,summary,source,domain,lang,region,"
                "category,categories,kind,relevance,published,image,first_seen,last_seen,label_version) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,0)",
                (engine.article_id(it["url"]), engine.canonical_url(it["url"]), engine.norm_title(it["title"])[:90],
                 it["url"], it["title"], it["summary"], it["source"], it.get("domain"), it.get("lang"),
                 it.get("region"), it["category"], json.dumps(it.get("categories") or [it["category"]], ensure_ascii=False),
                 it.get("kind"), 30, it.get("published"), it.get("image") or "", data.get("generated_at", ts), ts))

# --------------------------------------------------------------------------
# Данные для страниц
# --------------------------------------------------------------------------

def feed_payload() -> dict:
    lab = STORE.get_setting("labeling")
    min_rel = int(lab.get("min_relevance_feed", 10))
    rows = STORE.q("SELECT id,url,title,summary,title_ru,summary_ru,source,domain,lang,region,category,categories,kind,"
                   "relevance,published,published_precision,first_seen,image,manual FROM articles WHERE hidden=0 AND (relevance>=? OR manual=1) "
                   "ORDER BY published DESC LIMIT 3000", (min_rel,))
    last = STORE.one("SELECT MAX(finished_at) AS t FROM jobs WHERE status='completed' AND kind='collect'")
    return {
        "generated_at": (last or {}).get("t") or now_iso(),
        "categories": {c["id"]: c["name"] for c in lab["categories"]},
        "category_meta": {c["id"]: {"color": c.get("color"), "icon": c.get("icon")} for c in lab["categories"]},
        "items": rows,
    }


SNAPSHOT_SHELL = """<!doctype html>
<html lang="ru">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>HR-дайджест</title>
<meta name="robots" content="noindex, nofollow">
<style>
  html, body { margin: 0; height: 100%; background: #f8fafc; }
  iframe { position: fixed; inset: 0; width: 100%; height: 100%; border: 0; display: none; }
  iframe.on { display: block; }
  #ld { position: fixed; inset: 0; display: grid; place-items: center; font: 15px system-ui, sans-serif; color: #64748b; text-align: center; padding: 16px; }
  #note { position: fixed; left: 50%; bottom: 18px; transform: translateX(-50%); z-index: 10; display: none; align-items: center; gap: 12px;
          max-width: calc(100vw - 32px); padding: 10px 14px; border-radius: 12px; background: #323E48; color: #fff;
          font: 13px system-ui, sans-serif; box-shadow: 0 10px 24px rgba(0,0,0,.25); }
  #note button { border: 0; border-radius: 8px; padding: 6px 12px; font: 600 13px system-ui, sans-serif; cursor: pointer; background: #45A19F; color: #fff; }
  #note .x { background: transparent; color: #cbd5e1; padding: 6px; }
</style>
</head>
<body>
<div id="ld">Загрузка HR-дайджеста…</div>
<div id="note"></div>
<iframe id="v-feed" title="Лента"></iframe>
<iframe id="v-admin" title="Сбор"></iframe>
<script>
/* HR-дайджест — файл для просмотра: лента и вкладка «Сбор». Сервер не нужен.
   PACK — встроенная копия (сжата). LIVE — адрес, где ваш компьютер публикует свежие данные:
   meta.json (версия), feed.json.gz (лента), admin.json.gz («Сбор»), decisions.json.gz (журнал решений). */
const PACK = "__PACK__";
const LIVE = "__LIVE__";
let LOCAL = null;          // {version, feed_tpl, admin_html, feed?, admin?, decisions?}
let META = null;           // свежая версия в интернете
let CUR = {};              // что сейчас показано: {feed, admin, decisions}
const cache = {};          // загрузки из интернета (промисы)

async function gunzipJson(bytes) {
  const stream = new Blob([bytes]).stream().pipeThrough(new DecompressionStream("gzip"));
  return JSON.parse(await new Response(stream).text());
}

async function fetchBytes(url, timeoutMs, onProgress) {
  const ctl = new AbortController();
  const timer = setTimeout(() => ctl.abort(), timeoutMs);
  try {
    const r = await fetch(url + (url.includes("?") ? "&" : "?") + "t=" + Date.now(), { cache: "no-store", signal: ctl.signal });
    if (!r.ok) return null;
    const total = +r.headers.get("content-length") || 0;
    if (!r.body || !onProgress) return new Uint8Array(await r.arrayBuffer());
    const reader = r.body.getReader(), parts = [];
    let got = 0;
    for (;;) {
      const { done, value } = await reader.read();
      if (done) break;
      parts.push(value); got += value.length;
      if (total) onProgress(Math.min(99, Math.round(100 * got / total)));
    }
    const out = new Uint8Array(got);
    let pos = 0;
    for (const p of parts) { out.set(p, pos); pos += p.length; }
    return out;
  } catch (e) { return null; } finally { clearTimeout(timer); }
}

function live(name, timeoutMs, onProgress) {
  if (!cache[name]) cache[name] = fetchBytes(LIVE + name, timeoutMs, onProgress).then(b => b ? gunzipJson(b) : null).catch(() => null);
  return cache[name];
}

const fmt = (iso) => new Date(iso).toLocaleString("ru-RU", { day: "numeric", month: "long", hour: "2-digit", minute: "2-digit" });
function note(html, ms) {
  const n = document.getElementById("note");
  n.innerHTML = html + ' <button class="x" title="Закрыть">✕</button>';
  n.style.display = "flex";
  n.querySelector(".x").onclick = () => { n.style.display = "none"; };
  if (ms) setTimeout(() => { n.style.display = "none"; }, ms);
}
const hideNote = () => { document.getElementById("note").style.display = "none"; };
const OFFLINE = (v) => "Показана сохранённая версия от " + fmt(v) + ". Свежую загрузить не удалось — нет интернета или сайт обновлений закрыт в вашей сети.";

function feedDoc(data) {
  const js = JSON.stringify(data).replace(/</g, "\\\\u003c");
  return LOCAL.feed_tpl.replace("/*__DATA__*/null", () => js);
}
function currentView() { return location.hash === "#admin" ? "admin" : "feed"; }
function show(view) {
  const f = document.getElementById("v-" + view);
  if (!f.getAttribute("srcdoc")) f.srcdoc = view === "feed" ? feedDoc(CUR.feed) : LOCAL.admin_html;
  document.querySelectorAll("iframe").forEach(x => x.classList.toggle("on", x === f));
  document.getElementById("ld").style.display = "none";
  document.title = view === "admin" ? "HR-дайджест · Сбор" : "HR-дайджест";
  try { history.replaceState(null, "", "#" + view); } catch (e) { /* file:// */ }
}
function reload(view) { const f = document.getElementById("v-" + view); f.removeAttribute("srcdoc"); if (f.classList.contains("on")) show(view); }

const liveNewer = () => !!META && (!LOCAL.version || META.version > LOCAL.version);

// Данные «Сбора» и журнал решений — по запросу страницы «Сбора»
async function adminData() {
  if (CUR.admin) return CUR.admin;
  if (liveNewer()) {
    const a = await live("admin.json.gz", 60000);
    if (a) return (CUR.admin = a);
  }
  if (LOCAL.admin) return (CUR.admin = LOCAL.admin);
  throw new Error("нет данных");
}
async function decisionsData() {
  if (CUR.decisions) return CUR.decisions;
  if (liveNewer()) {
    note("Загружаю журнал решений… 0%");
    const d = await live("decisions.json.gz", 300000, (p) => note("Загружаю журнал решений… " + p + "%"));
    hideNote();
    if (d) return (CUR.decisions = d);
    if (LOCAL.decisions) note(OFFLINE(LOCAL.version), 10000);
  }
  if (LOCAL.decisions) return (CUR.decisions = LOCAL.decisions);
  throw new Error("нет данных");
}

addEventListener("message", async (e) => {
  const own = [...document.querySelectorAll("iframe")].some(f => f.contentWindow === e.source);
  if (!own || !e.data) return;
  if (e.data.hrd === "feed" || e.data.hrd === "admin") show(e.data.hrd);
  try {
    if (e.data.hrd === "need-data") e.source.postMessage({ hrd: "data", snapshot: await adminData() }, "*");
    if (e.data.hrd === "need-decisions") e.source.postMessage({ hrd: "decisions", decisions: await decisionsData() }, "*");
  } catch (err) {
    note("Не удалось загрузить данные: нет связи с сайтом обновлений.");
  }
});

(async () => {
  try {
    LOCAL = await gunzipJson(Uint8Array.from(atob(PACK), c => c.charCodeAt(0)));
    if (LIVE) {
      const m = await fetchBytes(LIVE + "meta.json", 15000);
      try { META = m ? JSON.parse(new TextDecoder().decode(m)) : null; } catch (e) { META = null; }
    }
    if (!liveNewer()) {
      if (!LOCAL.feed) throw new Error("нет данных");
      CUR.feed = LOCAL.feed;
      show(currentView());
      if (LIVE && !META) note(OFFLINE(LOCAL.version), 12000);
      return;
    }
    // В интернете есть версия новее встроенной
    const feedPromise = live("feed.json.gz", 180000, (p) => { if (CUR.feed) note("Загружаю свежую ленту от " + fmt(META.version) + "… " + p + "%"); });
    if (!LOCAL.feed) {  // страница на сайте — встроенных данных нет
      document.getElementById("ld").textContent = "Загружаю ленту…";
      CUR.feed = await feedPromise;
      if (!CUR.feed) throw new Error("нет связи");
      show(currentView());
      return;
    }
    const quick = await Promise.race([feedPromise, new Promise(r => setTimeout(() => r("wait"), 3000))]);
    if (quick && quick !== "wait") {
      CUR.feed = quick; show(currentView());
      note("Лента обновлена: данные от " + fmt(META.version), 5000);
      return;
    }
    CUR.feed = LOCAL.feed; show(currentView());
    if (!quick) { note(OFFLINE(LOCAL.version), 12000); return; }
    note("Загружаю свежую ленту от " + fmt(META.version) + "…");
    const fresh = await feedPromise;
    if (!fresh) { note(OFFLINE(LOCAL.version), 12000); return; }
    note("Свежая лента от " + fmt(META.version) + ' загружена <button id="apply">Показать</button>');
    document.getElementById("apply").onclick = () => {
      CUR.feed = fresh; CUR.admin = null; CUR.decisions = null;
      reload("feed"); reload("admin"); hideNote();
    };
  } catch (err) {
    document.getElementById("ld").innerHTML = "Не удалось открыть HR-дайджест.<br>Откройте файл в Microsoft Edge, Google Chrome или Яндекс Браузере и проверьте подключение к интернету.";
  }
})();
</script>
</body>
</html>
"""


def _since(days: int) -> str:
    return (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()


def snapshot_data(days: int) -> dict:
    """Данные вкладки «Сбор» для просмотра без сервера: задачи и логи за последние days дней
    (журнал решений — отдельно, см. decisions_data)."""
    since = _since(days)
    dash = dashboard()
    dash["active_jobs"] = []
    dash["queue"] = {"workers": 1, "pending": 0, "running": 0}
    logs = STORE.q("SELECT l.*, j.profile_name FROM job_logs l LEFT JOIN jobs j ON j.id=l.job_id "
                   "WHERE l.ts>=? ORDER BY l.id DESC", (since,))
    for l in logs:
        if isinstance(l.get("meta"), dict):
            l["meta"].pop("trace", None)
    return {
        "generated_at": now_iso(),
        "window_days": days,
        "dashboard": dash,
        "profiles": profiles_list(),
        "sources": STORE.q("SELECT * FROM sources ORDER BY type, group_name, name"),
        "labeling": {"settings": STORE.get_setting("labeling"), "stats": labeling_stats()},
        "jobs": STORE.q("SELECT * FROM jobs WHERE created_at>=? ORDER BY created_at DESC", (since,)),
        "logs": logs,
    }


def decisions_data(days: int) -> list[dict]:
    """Журнал решений для просмотра без сервера: решения, принятые или повторившиеся за последние days дней.

    Одна строка — одно решение по материалу; если материал встречается в источниках снова с тем же решением,
    у строки растёт счётчик repeats и обновляется last_seen (см. JobRunner.decision)."""
    rows = STORE.q(
        "SELECT d.id,d.job_id,d.ts,d.source,d.title,d.url,d.published,d.decision,d.reason,d.category,"
        "d.categories,d.kind,d.relevance,d.scores,d.matched,d.summary,d.region,d.lang,d.article_id,d.reviewed,"
        "d.repeats,d.last_seen,a.hidden AS a_hidden, a.manual AS a_manual, a.category AS a_category, a.kind AS a_kind, "
        "a.relevance AS a_relevance FROM decisions d LEFT JOIN articles a ON a.id=d.article_id "
        "WHERE COALESCE(d.last_seen, d.ts)>=? OR d.reviewed IS NOT NULL ORDER BY d.id DESC", (_since(days),))
    for d in rows:
        if isinstance(d.get("scores"), dict):
            d["scores"] = {k: round(v, 1) for k, v in d["scores"].items()}
        if (d.get("repeats") or 1) < 2:
            d["repeats"], d["last_seen"] = None, None
        if d["decision"] == "duplicate":
            d["summary"], d["matched"], d["scores"] = None, None, None
        elif d.get("summary"):
            limit = 160 if d["decision"] == "rejected" else 400  # у отклонённых хватает заголовка и причины
            if len(d["summary"]) > limit:
                d["summary"] = d["summary"][:limit].rsplit(" ", 1)[0] + "…"
        for k in [k for k, v in d.items() if v is None or v == {} or v == []]:
            del d[k]
    return rows


def view_templates() -> dict:
    """Страницы ленты и «Сбора» без данных — данные подставляет оболочка файла."""
    base = '<head>\n<base href="about:srcdoc">'  # чтобы ссылки «#/…» работали внутри встроенных страниц
    feed_tpl = (WEB / "feed.html").read_text(encoding="utf-8").replace(
        "<head>", base + "\n<script>window.HRD_SNAPSHOT_NAV = 1;</script>", 1)
    admin = (WEB / "admin.html").read_text(encoding="utf-8")
    css = (WEB / "admin.css").read_text(encoding="utf-8")
    js = (WEB / "admin.js").read_text(encoding="utf-8").replace("</script", "<\\/script")
    admin = admin.replace('<link rel="stylesheet" href="/admin.css">', "<style>\n" + css + "\n</style>")
    admin = admin.replace('<script src="/admin.js"></script>',
                          "<script>window.HRD_SNAPSHOT_WAIT = 1;</script>\n<script>\n" + js + "\n</script>")
    admin = admin.replace("<head>", base, 1)
    return {"feed_tpl": feed_tpl, "admin_html": admin}


def feed_data() -> dict:
    payload = feed_payload()
    for it in payload["items"]:
        it.pop("manual", None)
    return payload


def gz_json(obj) -> bytes:
    import gzip
    raw = json.dumps(obj, ensure_ascii=False, separators=(",", ":"), default=str).encode("utf-8")
    # mtime=0: одинаковые данные дают одинаковый файл — при публикации он не загружается повторно
    return gzip.compress(raw, compresslevel=9, mtime=0)


def snapshot_shell(pack: dict, live_base: str = "") -> str:
    import base64
    return (SNAPSHOT_SHELL.replace("__PACK__", base64.b64encode(gz_json(pack)).decode("ascii"))
            .replace("__LIVE__", live_base.replace('"', "")))


def export_snapshot() -> str:
    """Один HTML-файл: лента + «Сбор» для просмотра. Открывается двойным кликом на любом компьютере.
    Если настроена публикация, файл при открытии проверяет и подтягивает свежие данные из интернета."""
    pack = {"version": now_iso(), **view_templates(), "feed": feed_data(), "admin": snapshot_data(FILE_DAYS),
            "decisions": decisions_data(FILE_DAYS)}
    return snapshot_shell(pack, publish.live_base(STORE))


def export_html() -> str:
    tpl = (WEB / "feed.html").read_text(encoding="utf-8")
    payload = feed_payload()
    for it in payload["items"]:
        it.pop("manual", None)
    data_js = json.dumps(payload, ensure_ascii=False).replace("</", "<\\/")
    return tpl.replace("/*__DATA__*/null", data_js)


def dashboard() -> dict:
    day_ago = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat()
    jobs24 = STORE.q("SELECT funnel FROM jobs WHERE kind='collect' AND created_at>=?", (day_ago,))
    agg: dict[str, int] = {}
    for j in jobs24:
        for k, v in (j["funnel"] or {}).items():
            agg[k] = agg.get(k, 0) + (v or 0)
    lab = STORE.get_setting("labeling")
    min_rel = int(lab.get("min_relevance_feed", 10))
    a = STORE.one(f"""SELECT COUNT(*) AS total,
        SUM(hidden=0 AND (relevance>=? OR manual=1)) AS in_feed,
        SUM(hidden=1) AS hidden, SUM(manual=1) AS manual,
        SUM(hidden=0 AND relevance<? AND manual=0) AS below,
        SUM(label_version<?) AS outdated,
        SUM(kind='practice') AS practice, SUM(kind='analytics') AS analytics, SUM(kind='news') AS news,
        SUM(region='ru') AS ru, SUM(region='world') AS world,
        SUM(lang!='ru' AND hidden=0 AND (title_ru IS NULL OR summary_ru IS NULL)) AS untranslated FROM articles""",
        (min_rel, min_rel, lab.get("version", 1)))
    by_cat = {r["category"]: r["n"] for r in STORE.q("SELECT category, COUNT(*) AS n FROM articles WHERE hidden=0 GROUP BY category")}
    # Эффективность источников за всё время: сохранено / найдено
    eff: dict[str, dict] = {}
    for j in STORE.q("SELECT by_source FROM jobs WHERE kind='collect' AND status IN ('completed','cancelled','failed')"):
        for name, s in (j["by_source"] or {}).items():
            e = eff.setdefault(name, {"found": 0, "saved": 0, "relevant": 0, "errors": 0})
            e["found"] += s.get("found", 0)
            e["saved"] += s.get("saved", 0)
            e["relevant"] += s.get("relevant", 0)
            e["errors"] += 1 if s.get("error") else 0
    eff_list = sorted(({"name": k, **v} for k, v in eff.items()), key=lambda x: -x["saved"])
    # Пайплайн по дням за месяц
    month_ago = (datetime.now(timezone.utc) - timedelta(days=30)).date().isoformat()
    daily = STORE.q("SELECT substr(created_at,1,10) AS day, funnel FROM jobs WHERE kind='collect' AND created_at>=?", (month_ago,))
    by_day: dict[str, dict] = {}
    for r in daily:
        d = by_day.setdefault(r["day"], {"found": 0, "relevant": 0, "saved": 0})
        for k in d:
            d[k] += (r["funnel"] or {}).get(k, 0)
    return {
        "funnel_24h": agg,
        "jobs_24h": len(jobs24),
        "db": a,
        "by_category": by_cat,
        "sources_efficiency": eff_list[:40],
        "daily": [{"day": k, **v} for k, v in sorted(by_day.items())],
        "active_jobs": STORE.q("SELECT * FROM jobs WHERE status IN ('pending','running') ORDER BY created_at"),
        "recent_jobs": STORE.q("SELECT id,kind,profile_name,trigger,status,stage,funnel,created_at,finished_at "
                               "FROM jobs ORDER BY created_at DESC LIMIT 6"),
        "profiles": profiles_list(),
        "queue": queue(),
        "labeling_version": lab.get("version", 1),
    }


def queue() -> dict:
    r = STORE.one("SELECT SUM(status='pending') AS pending, SUM(status='running') AS running FROM jobs")
    return {"workers": 1, "pending": r["pending"] or 0, "running": r["running"] or 0}


def profiles_list() -> list[dict]:
    src = {s["id"]: s for s in STORE.q("SELECT id,name,type,region,lang,group_name FROM sources")}
    out = []
    for p in STORE.q("SELECT * FROM profiles ORDER BY created_at"):
        p["sources"] = [src[i] for i in p["source_ids"] if i in src]
        last = STORE.one("SELECT id,status,created_at,funnel FROM jobs WHERE profile_id=? ORDER BY created_at DESC LIMIT 1", (p["id"],))
        p["last_job"] = last
        out.append(p)
    return out


def labeling_stats() -> dict:
    lab = STORE.get_setting("labeling")
    r = STORE.one("SELECT COUNT(*) AS total, SUM(label_version=0) AS legacy, SUM(label_version<? AND label_version>0) AS outdated, "
                  "SUM(label_version>=?) AS actual, SUM(manual=1) AS manual FROM articles",
                  (lab.get("version", 1), lab.get("version", 1)))
    return {
        **r,
        "by_source": STORE.q("SELECT source AS name, COUNT(*) AS n FROM articles GROUP BY source ORDER BY n DESC"),
        "by_category": STORE.q("SELECT category AS name, COUNT(*) AS n FROM articles GROUP BY category ORDER BY n DESC"),
    }

# --------------------------------------------------------------------------
# HTTP
# --------------------------------------------------------------------------

class ApiError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


ROUTES: list[tuple[str, re.Pattern, callable]] = []


def route(method: str, pattern: str):
    def deco(fn):
        ROUTES.append((method, re.compile("^" + pattern + "$"), fn))
        return fn
    return deco


def qp(q: dict, key: str, default=None):
    return q.get(key, [default])[0]


@route("GET", "/api/feed")
def _feed(q, body):
    return feed_payload()


@route("GET", "/api/dashboard")
def _dash(q, body):
    return dashboard()


@route("GET", "/api/queue")
def _queue(q, body):
    return queue()

# ---- источники

@route("GET", "/api/sources")
def _sources(q, body):
    return STORE.q("SELECT * FROM sources ORDER BY type, group_name, name")


@route("POST", "/api/sources")
def _source_add(q, body):
    typ = body.get("type", "rss")
    name = (body.get("name") or "").strip()
    if typ == "rss":
        url = (body.get("url") or "").strip()
        if not url.startswith("http"):
            raise ApiError(400, "Укажите адрес RSS-ленты (http…)")
        name = name or engine.domain_of(url)
        region = body.get("region") or "world"
        group = body.get("group_name") or ("Россия · свои источники" if region == "ru" else "Мир · свои источники")
        sid = STORE.x("INSERT INTO sources(slug,name,type,url,topic,region,general,group_name,custom,created_at) "
                      "VALUES(?,?,?,?,?,?,?,?,1,?)",
                      (slugify(name) + "_" + str(int(time.time())), name, "rss", url, body.get("topic") or None,
                       region, int(bool(body.get("general"))), group, now_iso()))
    elif typ == "telegram":
        handle = telegram.handle_from(body.get("handle") or body.get("url") or "")
        if not handle:
            raise ApiError(400, "Укажите канал: @имя или ссылку t.me/имя")
        if STORE.one("SELECT 1 AS x FROM sources WHERE slug=?", ("tg_" + handle.lower(),)):
            raise ApiError(400, f"Канал @{handle} уже есть в каталоге")
        posts, info = telegram.fetch_channel({"url": f"https://t.me/s/{handle}"}, 15, 1)
        if not posts:
            raise ApiError(400, f"Канал @{handle}: {info.get('error', 'нет постов')}")
        name = name or "TG · " + (info.get("channel_title") or handle)
        sid = STORE.x("INSERT INTO sources(slug,name,type,url,topic,region,general,group_name,custom,created_at) "
                      "VALUES(?,?,?,?,?,?,?,?,1,?)",
                      ("tg_" + handle.lower(), name, "telegram", f"https://t.me/s/{handle}", body.get("topic") or None,
                       "ru", 0, "Telegram · свои каналы", now_iso()))
    else:
        query = (body.get("query") or "").strip()
        if not query:
            raise ApiError(400, "Введите поисковый запрос")
        lang = body.get("lang") or "ru"
        sid = STORE.x("INSERT INTO sources(slug,name,type,query,lang,topic,region,general,group_name,custom,created_at) "
                      "VALUES(?,?,?,?,?,?,?,1,?,1,?)",
                      (f"bing_{lang}_{slugify(query)}_{int(time.time())}", query, "search", query, lang,
                       body.get("topic") or None, "ru" if lang == "ru" else "world",
                       f"Поиск Bing · {'русский' if lang == 'ru' else 'английский'}", now_iso()))
    return STORE.one("SELECT * FROM sources WHERE id=?", (sid,))


@route("PUT", r"/api/sources/(\d+)")
def _source_update(q, body, sid):
    allowed = {k: body[k] for k in ("name", "url", "query", "lang", "topic", "region", "general") if k in body}
    if not allowed:
        raise ApiError(400, "Нет полей для изменения")
    STORE.x(f"UPDATE sources SET {', '.join(k + '=?' for k in allowed)} WHERE id=?", (*allowed.values(), int(sid)))
    return STORE.one("SELECT * FROM sources WHERE id=?", (int(sid),))


@route("DELETE", r"/api/sources/(\d+)")
def _source_del(q, body, sid):
    STORE.x("DELETE FROM sources WHERE id=?", (int(sid),))
    for p in STORE.q("SELECT id, source_ids FROM profiles"):
        if int(sid) in p["source_ids"]:
            STORE.x("UPDATE profiles SET source_ids=? WHERE id=?",
                    (json.dumps([i for i in p["source_ids"] if i != int(sid)]), p["id"]))
    return {"ok": True}


@route("POST", "/api/sources/test")
def _source_test(q, body):
    """Проверка источников без сохранения: по id или по адресу/запросу."""
    ids = body.get("ids") or []
    srcs = STORE.q(f"SELECT * FROM sources WHERE id IN ({','.join('?' * len(ids))})", ids) if ids else []
    if body.get("url"):
        srcs.append({"id": None, "name": body.get("name") or body["url"], "type": "rss", "url": body["url"]})
    if body.get("query"):
        srcs.append({"id": None, "name": body["query"], "type": "search", "query": body["query"], "lang": body.get("lang", "ru")})
    if body.get("handle"):
        h = telegram.handle_from(body["handle"])
        srcs.append({"id": None, "name": "@" + h, "type": "telegram", "url": f"https://t.me/s/{h}"})
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=8) as ex:
        res = list(ex.map(lambda s: telegram.fetch_channel(s, 15, 1) if s["type"] == "telegram"
                          else engine.fetch_source(s, timeout=15), srcs))
    out = []
    for s, (raw, info) in zip(srcs, res):
        newest = max((engine.parse_date(r.get("date")) or datetime.min.replace(tzinfo=timezone.utc) for r in raw),
                     default=None)
        out.append({"id": s["id"], "name": s["name"], "ok": bool(raw), "http": info["http"], "ms": info["ms"],
                    "items": len(raw), "error": info.get("error"),
                    "newest": newest.isoformat() if newest and newest.year > 1 else None,
                    "sample": [engine.clean_text(r["title"]) for r in raw[:3]]})
    return out

# ---- профили

@route("GET", "/api/profiles")
def _profiles(q, body):
    return profiles_list()


@route("POST", "/api/profiles")
def _profile_create(q, body):
    if not (body.get("name") or "").strip():
        raise ApiError(400, "Введите название профиля")
    return STORE.save_profile(body)


@route("GET", r"/api/profiles/([\w-]+)")
def _profile_get(q, body, pid):
    p = STORE.get_profile(pid)
    if not p:
        raise ApiError(404, "Профиль не найден")
    p["jobs"] = STORE.q("SELECT id,status,stage,funnel,created_at,finished_at,trigger FROM jobs WHERE profile_id=? "
                        "ORDER BY created_at DESC LIMIT 10", (pid,))
    return p


@route("PUT", r"/api/profiles/([\w-]+)")
def _profile_update(q, body, pid):
    if not STORE.get_profile(pid):
        raise ApiError(404, "Профиль не найден")
    return STORE.save_profile(body, pid)


@route("DELETE", r"/api/profiles/([\w-]+)")
def _profile_delete(q, body, pid):
    STORE.x("DELETE FROM profiles WHERE id=?", (pid,))
    return {"ok": True}


@route("POST", r"/api/profiles/([\w-]+)/run")
def _profile_run(q, body, pid):
    p = STORE.get_profile(pid)
    if not p:
        raise ApiError(404, "Профиль не найден")
    if not p["source_ids"]:
        raise ApiError(400, "В профиле не выбрано ни одного источника")
    job = STORE.create_job("collect", p, body or {}, trigger="manual")
    WAKE.set()
    return job


@route("POST", r"/api/profiles/([\w-]+)/duplicate")
def _profile_dup(q, body, pid):
    p = STORE.get_profile(pid)
    if not p:
        raise ApiError(404, "Профиль не найден")
    return STORE.save_profile({**p, "name": p["name"] + " (копия)", "schedule": "manual"})

# ---- задачи

@route("GET", "/api/jobs")
def _jobs(q, body):
    where, args = [], []
    if qp(q, "status"):
        where.append("status=?"); args.append(qp(q, "status"))
    if qp(q, "profile"):
        where.append("profile_id=?"); args.append(qp(q, "profile"))
    if qp(q, "kind"):
        where.append("kind=?"); args.append(qp(q, "kind"))
    w = ("WHERE " + " AND ".join(where)) if where else ""
    limit, offset = int(qp(q, "limit", 20)), int(qp(q, "offset", 0))
    total = STORE.one(f"SELECT COUNT(*) AS n FROM jobs {w}", args)["n"]
    rows = STORE.q(f"SELECT * FROM jobs {w} ORDER BY created_at DESC LIMIT ? OFFSET ?", (*args, limit, offset))
    return {"total": total, "items": rows}


@route("POST", "/api/jobs")
def _job_create(q, body):
    """Новая задача: по профилю или разовая (свои источники и параметры)."""
    if body.get("profile_id"):
        return _profile_run(q, body.get("params") or {}, body["profile_id"])
    params = body.get("params") or {}
    if not params.get("source_ids"):
        raise ApiError(400, "Выберите хотя бы один источник")
    job = STORE.create_job("collect", None, params, trigger="manual")
    WAKE.set()
    return job


@route("GET", r"/api/jobs/([\w-]+)")
def _job_get(q, body, jid):
    j = STORE.get_job(jid)
    if not j:
        raise ApiError(404, "Задача не найдена")
    j["counts"] = {r["decision"]: r["n"] for r in
                   STORE.q("SELECT decision, COUNT(*) AS n FROM decisions WHERE job_id=? GROUP BY decision", (jid,))}
    j["log_counts"] = {r["level"]: r["n"] for r in
                       STORE.q("SELECT level, COUNT(*) AS n FROM job_logs WHERE job_id=? GROUP BY level", (jid,))}
    return j


@route("POST", r"/api/jobs/([\w-]+)/cancel")
def _job_cancel(q, body, jid):
    j = STORE.get_job(jid)
    if not j:
        raise ApiError(404, "Задача не найдена")
    if j["status"] == "pending":
        STORE.update_job(jid, status="cancelled", cancel=1, finished_at=now_iso())
    elif j["status"] == "running":
        STORE.update_job(jid, cancel=1)
    return STORE.get_job(jid)


@route("POST", r"/api/jobs/([\w-]+)/retry")
def _job_retry(q, body, jid):
    j = STORE.get_job(jid)
    if not j:
        raise ApiError(404, "Задача не найдена")
    p = STORE.get_profile(j["profile_id"]) if j["profile_id"] else None
    job = STORE.create_job(j["kind"], p, j["params"], trigger="manual")
    WAKE.set()
    return job


@route("DELETE", r"/api/jobs/([\w-]+)")
def _job_delete(q, body, jid):
    j = STORE.get_job(jid)
    if j and j["status"] == "running":
        raise ApiError(400, "Сначала отмените выполняющуюся задачу")
    STORE.x("DELETE FROM job_logs WHERE job_id=?", (jid,))
    STORE.x("DELETE FROM decisions WHERE job_id=?", (jid,))
    STORE.x("DELETE FROM jobs WHERE id=?", (jid,))
    return {"ok": True}

# ---- логи

@route("GET", "/api/logs")
def _logs(q, body):
    where, args = [], []
    for key, col in (("job_id", "l.job_id"), ("level", "l.level"), ("stage", "l.stage")):
        if qp(q, key):
            where.append(f"{col}=?"); args.append(qp(q, key))
    if qp(q, "q"):
        where.append("(l.message LIKE ? OR l.source LIKE ?)"); args += [f"%{qp(q, 'q')}%"] * 2
    w = ("WHERE " + " AND ".join(where)) if where else ""
    limit, offset = int(qp(q, "limit", 100)), int(qp(q, "offset", 0))
    total = STORE.one(f"SELECT COUNT(*) AS n FROM job_logs l {w}", args)["n"]
    rows = STORE.q(f"SELECT l.*, j.profile_name FROM job_logs l LEFT JOIN jobs j ON j.id=l.job_id {w} "
                   f"ORDER BY l.id DESC LIMIT ? OFFSET ?", (*args, limit, offset))
    return {"total": total, "items": rows}


def decisions_query(q) -> tuple[str, list]:
    where, args = [], []
    for key, col in (("job_id", "d.job_id"), ("decision", "d.decision"), ("source", "d.source"),
                     ("category", "d.category"), ("kind", "d.kind"), ("reviewed", "d.reviewed")):
        v = qp(q, key)
        if v == "none":
            where.append(f"{col} IS NULL")
        elif v:
            where.append(f"{col}=?"); args.append(v)
    if qp(q, "q"):
        where.append("(d.title LIKE ? OR d.reason LIKE ? OR d.summary LIKE ?)"); args += [f"%{qp(q, 'q')}%"] * 3
    return ("WHERE " + " AND ".join(where)) if where else "", args


@route("GET", "/api/decisions")
def _decisions(q, body):
    w, args = decisions_query(q)
    limit, offset = int(qp(q, "limit", 50)), int(qp(q, "offset", 0))
    total = STORE.one(f"SELECT COUNT(*) AS n FROM decisions d {w}", args)["n"]
    rows = STORE.q(f"SELECT d.*, a.hidden AS a_hidden, a.manual AS a_manual, a.category AS a_category, a.kind AS a_kind, a.relevance AS a_relevance "
                   f"FROM decisions d LEFT JOIN articles a ON a.id=d.article_id {w} "
                   f"ORDER BY d.id DESC LIMIT ? OFFSET ?", (*args, limit, offset))
    facets = {
        "decision": {r["k"]: r["n"] for r in STORE.q(f"SELECT d.decision AS k, COUNT(*) AS n FROM decisions d {w} GROUP BY k", args)},
        "source": STORE.q(f"SELECT d.source AS k, COUNT(*) AS n FROM decisions d {w} GROUP BY k ORDER BY n DESC LIMIT 80", args),
    }
    return {"total": total, "items": rows, "facets": facets}


@route("GET", r"/api/decisions/(\d+)")
def _decision_get(q, body, did):
    d = STORE.one("SELECT d.*, a.hidden AS a_hidden, a.manual AS a_manual, a.category AS a_category, a.kind AS a_kind, a.relevance AS a_relevance "
                  "FROM decisions d LEFT JOIN articles a ON a.id=d.article_id WHERE d.id=?", (int(did),))
    if not d:
        raise ApiError(404, "Запись не найдена")
    return d


@route("POST", r"/api/decisions/(\d+)/review")
def _decision_review(q, body, did):
    v = body.get("reviewed")
    STORE.x("UPDATE decisions SET reviewed=? WHERE id=?", (v if v in ("ok", "wrong") else None, int(did)))
    return {"ok": True}


@route("POST", r"/api/decisions/(\d+)/accept")
def _decision_accept(q, body, did):
    """Ручное решение: отклонённый материал всё-таки берём в ленту."""
    d = STORE.one("SELECT * FROM decisions WHERE id=?", (int(did),))
    if not d:
        raise ApiError(404, "Запись не найдена")
    cat = body.get("category") or d["category"] or "corporate"
    kind = body.get("kind") or d["kind"] or "news"
    aid = engine.article_id(d["url"])
    ts = now_iso()
    exists = STORE.one("SELECT id FROM articles WHERE id=?", (aid,))
    if exists:
        STORE.x("UPDATE articles SET hidden=0, manual=1, category=?, kind=?, categories=? WHERE id=?",
                (cat, kind, json.dumps([cat]), aid))
    else:
        STORE.x("INSERT INTO articles(id,canonical,norm_title,url,title,summary,source,domain,lang,region,category,"
                "categories,kind,relevance,scores,matched,published,image,first_seen,last_seen,job_id,manual,label_version) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,1,0)",
                (aid, engine.canonical_url(d["url"]), engine.norm_title(d["title"])[:90], d["url"], d["title"],
                 d["summary"], d["source"], engine.domain_of(d["url"]), d["lang"], d["region"], cat,
                 json.dumps([cat]), kind, d["relevance"] or 0, json.dumps(d["scores"] or {}, ensure_ascii=False),
                 json.dumps(d["matched"] or {}, ensure_ascii=False), d["published"], d["image"] or "", ts, ts, d["job_id"]))
    STORE.x("UPDATE decisions SET article_id=?, reviewed='wrong' WHERE id=?", (aid, int(did)))
    return {"ok": True, "article_id": aid}


@route("GET", "/api/decisions.csv")
def _decisions_csv(q, body):
    w, args = decisions_query(q)
    rows = STORE.q(f"SELECT d.* FROM decisions d {w} ORDER BY d.id DESC LIMIT 20000", args)
    buf = io.StringIO()
    wr = csv.writer(buf, delimiter=";")
    wr.writerow(["Время", "Задача", "Решение", "Причина", "Источник", "Заголовок", "Ссылка", "Тема", "Тип",
                 "Релевантность", "Сработавшие слова", "Проверка"])
    for r in rows:
        wr.writerow([r["ts"], r["job_id"], r["decision"], r["reason"], r["source"], r["title"], r["url"], r["category"],
                     r["kind"], r["relevance"], json.dumps(r["matched"], ensure_ascii=False), r["reviewed"] or ""])
    return ("text/csv; charset=utf-8", "﻿" + buf.getvalue(), "hr_digest_decisions.csv")

# ---- материалы (ручные правки)

@route("POST", r"/api/articles/([\w-]+)")
def _article_update(q, body, aid):
    a = STORE.one("SELECT * FROM articles WHERE id=?", (aid,))
    if not a:
        raise ApiError(404, "Материал не найден")
    action = body.get("action")
    if action == "hide":
        STORE.x("UPDATE articles SET hidden=1 WHERE id=?", (aid,))
    elif action == "show":
        STORE.x("UPDATE articles SET hidden=0 WHERE id=?", (aid,))
    elif action == "set":
        cat = body.get("category") or a["category"]
        kind = body.get("kind") or a["kind"]
        cats = [cat] + [c for c in (a["categories"] or []) if c != cat][:2]
        STORE.x("UPDATE articles SET category=?, categories=?, kind=?, manual=1 WHERE id=?",
                (cat, json.dumps(cats), kind, aid))
    elif action == "summary":
        text = re.sub(r"\s+", " ", body.get("text") or "").strip()
        if len(text) < 20:
            raise ApiError(400, "Описание слишком короткое")
        if a["lang"] == "ru" or body.get("lang") == "orig":
            STORE.x("UPDATE articles SET summary=?, summary_manual=1 WHERE id=?", (text, aid))
        else:
            STORE.x("UPDATE articles SET summary_ru=?, summary_manual=1 WHERE id=?", (text, aid))
    elif action == "auto":
        STORE.x("UPDATE articles SET manual=0, label_version=0 WHERE id=?", (aid,))
    else:
        raise ApiError(400, "Неизвестное действие")
    return STORE.one("SELECT * FROM articles WHERE id=?", (aid,))

# ---- разметка

@route("GET", "/api/labeling")
def _labeling(q, body):
    return {"settings": STORE.get_setting("labeling"), "stats": labeling_stats()}


@route("PUT", "/api/labeling")
def _labeling_save(q, body):
    cur = STORE.get_setting("labeling")
    new = {**cur, **{k: body[k] for k in ("categories", "anchors", "practice", "analytics", "min_score_hr",
                                          "min_score_general", "min_relevance_feed") if k in body}}
    for c in new["categories"]:
        if not c.get("id"):
            c["id"] = slugify(c.get("name", "")) or f"cat{int(time.time())}"
    rules_changed = any(new.get(k) != cur.get(k) for k in ("categories", "anchors", "practice", "analytics",
                                                           "min_score_hr", "min_score_general"))
    if rules_changed:
        new["version"] = int(cur.get("version", 1)) + 1
    # проверим, что все выражения компилируются
    bad = []
    for c in new["categories"]:
        for p in c.get("strong", []) + c.get("weak", []):
            try:
                re.compile(p)
            except re.error as e:
                bad.append(f"{c['name']}: «{p}» — {e}")
    STORE.set_setting("labeling", new)
    return {"settings": new, "stats": labeling_stats(), "warnings": bad}


@route("POST", "/api/labeling/reset")
def _labeling_reset(q, body):
    cur = STORE.get_setting("labeling")
    lab = json.loads((ROOT / "hrd" / "default_labeling.json").read_text(encoding="utf-8"))
    lab["version"] = int(cur.get("version", 1)) + 1
    STORE.set_setting("labeling", lab)
    return {"settings": lab, "stats": labeling_stats()}


@route("POST", "/api/labeling/test")
def _labeling_test(q, body):
    """Проверка разметки на произвольном тексте — без сохранения."""
    clf = engine.Classifier({**STORE.get_setting("labeling"), **(body.get("settings") or {})})
    src = {"type": "rss", "general": bool(body.get("general"))}
    res = clf.classify(body.get("title", ""), body.get("text", ""), src)
    res["kind"], res["kind_words"] = clf.kind(body.get("title", ""), body.get("text", ""), "")
    return res


@route("POST", "/api/labeling/relabel")
def _relabel(q, body):
    job = STORE.create_job("relabel", None, {**body, "title": "Переразметка"}, trigger="manual")
    WAKE.set()
    return job

# ---- перевод

@route("GET", r"/api/read/([\w-]+)")
def _read(q, body, aid):
    """Полный перевод статьи на русский (первый раз 5–20 секунд, потом из кэша)."""
    try:
        return translate.read_article(STORE, aid, refresh=qp(q, "refresh") == "1")
    except KeyError:
        raise ApiError(404, "Материал не найден")
    except translate.TranslateError as e:
        raise ApiError(502, f"Не удалось перевести: {e}. Попробуйте через минуту.")


@route("POST", "/api/translate/backfill")
def _translate_backfill(q, body):
    busy = STORE.one("SELECT id FROM jobs WHERE kind='translate' AND status IN ('pending','running')")
    if busy:
        return STORE.get_job(busy["id"])
    job = STORE.create_job("translate", None, {"title": "Перевод анонсов", **(body or {})}, trigger="manual")
    WAKE.set()
    return job

@route("POST", "/api/summaries/rebuild")
def _summaries_rebuild(q, body):
    busy = STORE.one("SELECT id FROM jobs WHERE kind='resummarize' AND status IN ('pending','running')")
    if busy:
        return STORE.get_job(busy["id"])
    job = STORE.create_job("resummarize", None, {"title": "Пересборка описаний", **(body or {})}, trigger="manual")
    WAKE.set()
    return job

# ---- публикация

@route("GET", "/api/publish")
def _publish_get(q, body):
    return {**publish.public_config(STORE), "dirty": PUBLISH["dirty"], "busy": PUBLISH["lock"].locked()}


@route("PUT", "/api/publish")
def _publish_save(q, body):
    try:
        publish.save_config(STORE, repo=body.get("repo"), token=body.get("token"), enabled=body.get("enabled"))
    except publish.PublishError as e:
        raise ApiError(400, str(e))
    return publish.public_config(STORE)


@route("POST", "/api/publish/check")
def _publish_check(q, body):
    try:
        return publish.check(STORE)
    except publish.PublishError as e:
        raise ApiError(400, str(e))


@route("POST", "/api/publish/now")
def _publish_now(q, body):
    try:
        do_publish()
    except publish.PublishError as e:
        raise ApiError(400, str(e))
    return publish.public_config(STORE)

# ---- экспорт

@route("GET", "/api/export")
def _export(q, body):
    """Файл для отправки: лента + «Сбор» в режиме просмотра (?inline=1 — открыть в браузере, не скачивая)."""
    html = export_snapshot()
    (ROOT / "index.html").write_text(html, encoding="utf-8")
    name = f"HR-дайджест_{datetime.now().strftime('%Y-%m-%d')}.html"
    return ("text/html; charset=utf-8", html, None if qp(q, "inline") == "1" else name)


class Handler(BaseHTTPRequestHandler):
    server_version = "HRDigest/1.0"

    def log_message(self, fmt, *args):  # тише в консоли: только ошибки
        if args and str(args[1]).startswith(("4", "5")):
            sys.stderr.write("%s - %s\n" % (self.address_string(), fmt % args))

    def _send(self, status: int, payload, ctype="application/json; charset=utf-8", filename: str | None = None):
        data = payload if isinstance(payload, bytes) else (
            payload.encode("utf-8") if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False, default=str).encode("utf-8"))
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        if filename:
            from urllib.parse import quote
            self.send_header("Content-Disposition", f"attachment; filename*=UTF-8''{quote(filename)}")
        self.end_headers()
        self.wfile.write(data)

    def _dispatch(self, method: str):
        u = urlparse(self.path)
        path = u.path
        if not path.startswith("/api/"):
            return self._static(path) if method == "GET" else self._send(405, {"error": "метод не поддерживается"})
        body = {}
        if method in ("POST", "PUT"):
            n = int(self.headers.get("Content-Length") or 0)
            if n:
                try:
                    body = json.loads(self.rfile.read(n).decode("utf-8") or "{}")
                except json.JSONDecodeError:
                    return self._send(400, {"error": "Некорректный JSON"})
        q = parse_qs(u.query)
        for m, rx, fn in ROUTES:
            if m != method:
                continue
            mt = rx.match(path)
            if mt:
                try:
                    res = fn(q, body, *mt.groups())
                except ApiError as e:
                    return self._send(e.status, {"error": str(e)})
                except Exception as e:  # noqa: BLE001
                    import traceback
                    traceback.print_exc()
                    return self._send(500, {"error": f"Внутренняя ошибка: {e}"})
                if isinstance(res, tuple):
                    return self._send(200, res[1], res[0], res[2])
                return self._send(200, res)
        return self._send(404, {"error": "Не найдено"})

    def _static(self, path: str):
        if path in ("/", "/index.html", "/feed"):
            return self._send(200, (WEB / "feed.html").read_bytes(), "text/html; charset=utf-8")
        if path.startswith("/read/"):
            return self._send(200, (WEB / "read.html").read_bytes(), "text/html; charset=utf-8")
        if path == "/admin" or path.startswith("/admin/"):
            return self._send(200, (WEB / "admin.html").read_bytes(), "text/html; charset=utf-8")
        f = (WEB / path.lstrip("/")).resolve()
        if WEB in f.parents and f.is_file():
            ctype = {".js": "application/javascript; charset=utf-8", ".css": "text/css; charset=utf-8",
                     ".svg": "image/svg+xml", ".png": "image/png", ".ico": "image/x-icon"}.get(f.suffix, "application/octet-stream")
            return self._send(200, f.read_bytes(), ctype)
        return self._send(404, "Не найдено", "text/plain; charset=utf-8")

    def do_GET(self):
        self._dispatch("GET")

    def do_POST(self):
        self._dispatch("POST")

    def do_PUT(self):
        self._dispatch("PUT")

    def do_DELETE(self):
        self._dispatch("DELETE")


def main() -> None:
    port = int(sys.argv[sys.argv.index("--port") + 1]) if "--port" in sys.argv else PORT
    url = f"http://{HOST}:{port}/"
    try:
        srv = ThreadingHTTPServer((HOST, port), Handler)
    except OSError:
        # Порт занят: если это уже работающий HR-дайджест — просто открываем его в браузере
        import urllib.request
        try:
            urllib.request.urlopen(url + "api/queue", timeout=3)
            print(f"HR-дайджест уже запущен: {url}")
            if "--open" in sys.argv:
                webbrowser.open(url)
            return
        except OSError:
            sys.exit(f"Порт {port} занят другой программой. Закройте её или запустите: python3 server.py --port 8780")
    recover_interrupted()
    import_legacy()
    threading.Thread(target=worker_loop, daemon=True, name="worker").start()
    threading.Thread(target=scheduler_loop, daemon=True, name="scheduler").start()
    print(f"HR-дайджест запущен: {url}  (Сбор: {url}admin)\nОстановить: Ctrl+C")
    if "--open" in sys.argv:
        webbrowser.open(url)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\nОстановлен.")


if __name__ == "__main__":
    main()
