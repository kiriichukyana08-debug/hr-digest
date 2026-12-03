"""
Перевод зарубежных материалов на русский.

Почему не ссылка на translate.google.com: прокси Google (*.translate.goog) сам скачивает
страницу, и многие HR-издания его блокируют (403/502) — HRD, HR Dive, HR Grapevine и др.
Поэтому статью скачивает наш сервер, а в переводчик уходит только текст.

  translate_texts([...])   — пакетный перевод списка строк (порядок сохраняется)
  extract_article(html)    — основной текст статьи: заголовки и абзацы
  read_article(store, id)  — полный перевод статьи с кэшем в таблице translations
"""

from __future__ import annotations

import html as htmlmod
import json
import re
import subprocess
import threading
import time

from .engine import clean_text, decode, fetch
from .store import Store, now_iso

GTX = "https://translate.googleapis.com/translate_a/single?client=gtx&sl=auto&tl=ru&dt=t"
CHUNK = 4000          # символов в одном запросе к переводчику
SEP = "\n\n"
_locks: dict[str, threading.Lock] = {}
_locks_guard = threading.Lock()


class TranslateError(Exception):
    pass


class RateLimited(TranslateError):
    """Google временно ограничил запросы с этого адреса (страница «sorry» / HTTP 429)."""


def _gtx(text: str, retries: int = 3) -> str:
    """Один запрос к переводчику. Переводы строк в тексте сохраняются."""
    delay = 1.5
    for attempt in range(retries):
        try:
            r = subprocess.run(["curl", "-s", "-m", "25", "-X", "POST", GTX, "--data-urlencode", "q=" + text,
                                "-w", "\n__HTTP__%{http_code}"], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30)
        except subprocess.TimeoutExpired:
            r = None
        if r and "__HTTP__" in r.stdout:
            body, code = r.stdout.rsplit("\n__HTTP__", 1)
            if code == "200":
                try:
                    data = json.loads(body)
                    return "".join(seg[0] for seg in data[0] if seg and seg[0])
                except (json.JSONDecodeError, IndexError, TypeError):
                    pass
            if code in ("302", "429"):
                raise RateLimited("Google временно ограничил запросы к переводчику с этого компьютера; "
                                  "перевод продолжится автоматически позже")
            if code not in ("500", "502", "503"):
                raise TranslateError(f"переводчик ответил HTTP {code}")
        time.sleep(delay * (attempt + 1))
    raise TranslateError("переводчик не ответил (лимит запросов или нет сети)")


def translate_texts(texts: list[str]) -> list[str]:
    """Переводит список строк пачками; пустые строки остаются пустыми."""
    clean = [re.sub(r"\s*\n+\s*", " ", t or "").strip() for t in texts]
    out = [""] * len(clean)
    batch: list[int] = []
    size = 0

    def flush():
        nonlocal batch, size
        if not batch:
            return
        joined = SEP.join(clean[i] for i in batch)
        parts = [p.strip() for p in _gtx(joined).split(SEP)]
        if len(parts) != len(batch):  # переводчик склеил/разбил абзацы — переводим по одному
            parts = [_gtx(clean[i]).strip() for i in batch]
        for i, p in zip(batch, parts):
            out[i] = p
        batch, size = [], 0

    for i, t in enumerate(clean):
        if not t:
            continue
        if len(t) > CHUNK:  # очень длинный абзац — отдельно, по предложениям
            flush()
            pieces, cur = [], ""
            for s in re.split(r"(?<=[.!?])\s+", t):
                if len(cur) + len(s) > CHUNK and cur:
                    pieces.append(cur); cur = ""
                cur += (" " if cur else "") + s
            if cur:
                pieces.append(cur)
            out[i] = " ".join(_gtx(p).strip() for p in pieces)
            continue
        if size + len(t) + 2 > CHUNK:
            flush()
        batch.append(i)
        size += len(t) + 2
    flush()
    return out

# --------------------------------------------------------------------------
# Извлечение основного текста статьи
# --------------------------------------------------------------------------

_BOILER = re.compile(
    r"cookie|subscribe|newsletter|sign up|sign in|log in|all rights reserved|©|advertis|privacy policy|"
    r"terms of (use|service)|related (articles|content|stories)|read more|share this|follow us|"
    r"click here|javascript|you may also like|recommended for you|this article (was|first)|"
    r"your browser does not support|insights on corporate|enable javascript|"
    r"подпис|реклама|читайте также", re.I)


_NOISE = re.compile(r"(?is)<(script|style|noscript|svg|form|nav|footer|aside|figure|iframe|button|select)\b.*?</\1>")
_BLOCK = re.compile(r"(?is)<(h2|h3|p|li|blockquote)\b[^>]*>(.*?)</\1>")
_BYLINE = re.compile(r"^(by\s|posted\b|published\b|updated\b|written by|author:|\d+\s*min(ute)?s?\s+read|share\b|tags?:)", re.I)
GAP = 1200  # знаков разметки между абзацами, после которых начинается новый блок страницы

def access_restriction(page: str) -> str | None:
    """Read explicit access flags only; never fetch or reconstruct gated text."""
    for m in re.finditer(r'<script\b([^>]*)>([\s\S]*?)</script>', page, re.I):
        attrs, raw = m.groups()
        if '__NEXT_DATA__' not in attrs and 'ld+json' not in attrs.lower():
            continue
        try:
            data = json.loads(raw)
        except (ValueError, TypeError):
            continue
        if '__NEXT_DATA__' in attrs:
            material = (data.get('props', {}).get('pageProps', {}).get('material') or {}) if isinstance(data, dict) else {}
            if isinstance(material, dict) and material.get('isPaywall') in (True, 'true', 'True'):
                return 'paywall'
        else:
            def restricted_article(value):
                if isinstance(value, list):
                    return any(restricted_article(v) for v in value)
                if not isinstance(value, dict):
                    return False
                types = value.get('@type', [])
                types = [types] if isinstance(types, str) else types
                article = any(t in ('Article', 'NewsArticle', 'BlogPosting', 'Report', 'ScholarlyArticle') for t in types)
                if article and value.get('isAccessibleForFree') in (False, 'false', 'False'):
                    return True
                return restricted_article(value.get('@graph', []))
            if restricted_article(data):
                return 'paywall'
    return None


def extract_article(page: str, title: str = "", max_chars: int = 14_000) -> list[dict]:
    """Основной текст статьи: [{type: 'h'|'p', text}].

    Берём все абзацы и подзаголовки, группируем идущие рядом в разметке и выбираем
    группу с наибольшим объёмом текста — так отсекаются «похожие статьи», меню и подвал.
    """
    page = _NOISE.sub(" ", page)
    t_norm = re.sub(r"\W+", " ", title.lower()).strip()
    items = []
    for m in _BLOCK.finditer(page):
        tag, inner = m.group(1).lower(), m.group(2)
        text = re.sub(r"\s+", " ", htmlmod.unescape(clean_text(inner))).strip()
        text = re.sub(r":\.$", ":", text)
        link_text = sum(len(clean_text(x)) for x in re.findall(r"(?is)<a\b[^>]*>(.*?)</a>", inner))
        if text and link_text / len(text) > 0.6:
            continue  # анонсы и списки ссылок, а не текст статьи
        if not text or re.sub(r"\W+", " ", text.lower()).strip() == t_norm:
            continue
        is_head = tag in ("h2", "h3")
        if is_head:
            if not 3 <= len(text) <= 140:
                continue
        elif len(text) < (60 if tag == "li" else 40) or _BOILER.search(text) or _BYLINE.search(text):
            continue
        items.append((m.start(), m.end(), "h" if is_head else "p", text))
    if not items:
        return []
    clusters, cur = [], [items[0]]
    for it in items[1:]:
        if it[0] - cur[-1][1] > GAP:
            clusters.append(cur)
            cur = []
        cur.append(it)
    clusters.append(cur)
    best = max(clusters, key=lambda cl: sum(len(t) for _, _, typ, t in cl if typ == "p"))
    blocks, seen, total = [], set(), 0
    for _, _, typ, text in best:
        if text in seen:
            continue
        seen.add(text)
        blocks.append({"type": typ, "text": text})
        total += len(text)
        if total > max_chars:
            break
    # подзаголовки без текста после них не нужны
    return [b for i, b in enumerate(blocks) if b["type"] == "p" or (i + 1 < len(blocks) and blocks[i + 1]["type"] == "p")]


# --------------------------------------------------------------------------
# Кэш переводов
# --------------------------------------------------------------------------

def get_article_text(store: Store, aid: str, url: str, title: str = "", refresh: bool = False) -> dict:
    """Полный текст статьи из кэша article_texts или со страницы. {status, http, blocks}."""
    if not refresh:
        row = store.one("SELECT * FROM article_texts WHERE article_id=?", (aid,))
        if row:
            row["blocks"] = json.loads(row["blocks"] or "[]")
            return row
    body, ctype, code = fetch(url, timeout=15, max_bytes=4_000_000)
    blocks: list[dict] = []
    meta = {}
    if code == 200 and body:
        page = decode(body, ctype)
        from .engine import _meta  # описание и картинка страницы — для коротких анонсов
        meta = {"description": clean_text(_meta(page, "og:description", "description", "twitter:description")),
                "image": _meta(page, "og:image", "twitter:image")}
        restricted = access_restriction(page)
        blocks = [] if restricted else extract_article(page, title)
        status = restricted or ("ok" if sum(len(b["text"]) for b in blocks) >= 400 else "short")
        if status == "short":
            blocks = []
    else:
        status = "blocked"
    store.x("INSERT OR REPLACE INTO article_texts(article_id,status,http,blocks,fetched_at) VALUES(?,?,?,?,?)",
            (aid, status, code, json.dumps(blocks, ensure_ascii=False), now_iso()))
    return {"article_id": aid, "status": status, "http": code, "blocks": blocks, **meta}


def translate_brief(store: Store, ids: list[str] | None = None, limit: int = 2000,
                    progress=None, cancelled=None) -> dict:
    """Переводит заголовки и анонсы зарубежных материалов, у которых ещё нет перевода."""
    if ids is not None:
        if not ids:
            return {"total": 0, "done": 0, "errors": 0}
        rows = store.q(f"SELECT id,title,summary FROM articles WHERE id IN ({','.join('?' * len(ids))}) "
                       f"AND lang!='ru' AND (title_ru IS NULL OR summary_ru IS NULL)", ids)
    else:
        rows = store.q("SELECT id,title,summary FROM articles WHERE lang!='ru' AND hidden=0 "
                       "AND (title_ru IS NULL OR summary_ru IS NULL) ORDER BY published DESC LIMIT ?", (limit,))
    stat = {"total": len(rows), "done": 0, "errors": 0}
    step = 12  # материалов за один запрос (заголовок + анонс ≈ 300–500 знаков)
    for k in range(0, len(rows), step):
        if cancelled and cancelled():
            break
        part = rows[k: k + step]
        texts = []
        for r in part:
            texts += [r["title"], r["summary"] or ""]
        try:
            ru = translate_texts(texts)
        except RateLimited as e:
            stat["errors"] += len(rows) - k
            stat["last_error"] = str(e)
            stat["rate_limited"] = True
            break  # дальше бессмысленно: ограничение действует на все запросы
        except TranslateError as e:
            stat["errors"] += len(part)
            stat["last_error"] = str(e)
            time.sleep(3)
            continue
        for j, r in enumerate(part):
            store.x("UPDATE articles SET title_ru=?, summary_ru=? WHERE id=?", (ru[2 * j], ru[2 * j + 1], r["id"]))
        stat["done"] += len(part)
        if progress:
            progress(stat)
        time.sleep(1.2)  # бережём лимит бесплатного переводчика
    return stat


def read_article(store: Store, aid: str, refresh: bool = False) -> dict:
    """Полный перевод статьи (кэшируется). Если страницу скачать нельзя — переводится анонс."""
    a = store.one("SELECT * FROM articles WHERE id=?", (aid,))
    if not a:
        raise KeyError(aid)
    with _locks_guard:
        lock = _locks.setdefault(aid, threading.Lock())
    with lock:
        cached = None if refresh else store.one("SELECT * FROM translations WHERE article_id=?", (aid,))
        if not cached:
            t0 = time.time()
            txt = get_article_text(store, aid, a["url"], a["title"], refresh=refresh)
            blocks, note = txt["blocks"], None
            if txt["status"] == "short":
                note = "на странице не нашлось основного текста (возможно, он подгружается скриптом или закрыт подпиской)"
            elif txt["status"] == "blocked":
                note = f"сайт не отдал страницу (HTTP {txt.get('http') or 'нет ответа'}) — показан перевод анонса"
            texts = [a["title"], a["summary"] or ""] + [b["text"] for b in blocks]
            try:
                ru = translate_texts(texts)
            except TranslateError as e:
                a2 = store.one("SELECT id,url,title,title_ru,summary,summary_ru,source,domain,lang,region,category,"
                               "categories,kind,published FROM articles WHERE id=?", (aid,))
                return {"article": a2, "translation": {
                    "article_id": aid, "status": "untranslated", "blocks_en": blocks, "blocks_ru": blocks,
                    "note": f"перевод временно недоступен: {e}. Ниже — оригинал статьи."}}
            store.x("UPDATE articles SET title_ru=?, summary_ru=? WHERE id=?", (ru[0], ru[1], aid))
            blocks_ru = [{"type": b["type"], "text": t} for b, t in zip(blocks, ru[2:])]
            store.x("INSERT OR REPLACE INTO translations(article_id,status,note,blocks_en,blocks_ru,created_at) VALUES(?,?,?,?,?,?)",
                    (aid, "full" if blocks else "summary_only", note, json.dumps(blocks, ensure_ascii=False),
                     json.dumps(blocks_ru, ensure_ascii=False), now_iso()))
            cached = store.one("SELECT * FROM translations WHERE article_id=?", (aid,))
            cached["took_ms"] = int((time.time() - t0) * 1000)
        a = store.one("SELECT id,url,title,title_ru,summary,summary_ru,source,domain,lang,region,category,categories,"
                      "kind,published FROM articles WHERE id=?", (aid,))
        for k in ("blocks_en", "blocks_ru"):
            if isinstance(cached.get(k), str):
                cached[k] = json.loads(cached[k])
        return {"article": a, "translation": cached}
