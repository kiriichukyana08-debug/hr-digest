"""
Публичные Telegram-каналы как источник.

Читается веб-версия канала https://t.me/s/<канал> — она открыта без входа в Telegram
и без ключей API (так же собирает Telegram образец APP_NPF). Более старые посты
подгружаются страницами: ?before=<номер поста>.

У поста нет заголовка, поэтому заголовком становится его первая строка,
а сам текст поста — это и есть «полный текст» для описания.
"""

from __future__ import annotations

import html as htmlmod
import re
import time
from datetime import datetime, timezone

from .engine import clean_text, decode, fetch

PAGE = "https://t.me/s/{handle}"
MIN_TEXT = 120          # короче — обычно анонс эфира, мем или реклама
MAX_PAGES = 5           # ≈ 100 последних постов на канал за один запуск

_WRAP = re.compile(r'<div class="tgme_widget_message_wrap')
_TEXT = re.compile(r'<div class="tgme_widget_message_text[^"]*"[^>]*>(.*?)</div>', re.S)
_PHOTO = re.compile(r"tgme_widget_message_photo_wrap[^>]*background-image:url\('([^']+)'\)")
_LEAD_JUNK = re.compile(r"^[^\wА-Яа-яЁё«\"(]+")
_HASHTAGS = re.compile(r"(?:^|\s)#[\wА-Яа-яЁё_]+")
_EMOJI = re.compile("[\U0001F000-\U0001FAFF\U00002600-\U000027BF\U00002B00-\U00002BFF\U0000FE00-\U0000FE0F"
                    "\U0000200D\U000020E3\U00002190-\U000021FF\U00002300-\U000023FF\U000025A0-\U000025FF]+")
_SERVICE_TITLE = re.compile(r"^(важн\w*( новост\w*)?|внимание|срочно|новост\w* (дня|недели)|анонс|напоминаем|"
                            r"друзья|коллеги|доброе утро|всем привет)[!.:\s]*$", re.I)


def _plain(fragment: str) -> str:
    t = htmlmod.unescape(re.sub(r"<[^>]+>", " ", fragment))
    t = _EMOJI.sub(" ", t)
    t = re.sub(r"\(\s*\)", " ", t)
    return re.sub(r"\s+", " ", t).strip()


def handle_from(text: str) -> str:
    """«@hrtech», «https://t.me/hrtech», «t.me/s/hrtech» → «hrtech»."""
    t = (text or "").strip()
    m = re.search(r"(?:t\.me/(?:s/)?|@)?([A-Za-z][A-Za-z0-9_]{3,31})/?$", t)
    return m.group(1) if m else ""


def _lines(inner_html: str) -> list[str]:
    out = []
    for p in re.split(r"(?i)<br\s*/?>", inner_html):
        t = _HASHTAGS.sub(" ", _plain(p)).strip()
        if t:
            out.append(_LEAD_JUNK.sub("", t).strip() or t)
    return out


def _cap(t: str) -> str:
    """«ВАЖНАЯ НОВОСТЬ О ПОСОБИЯХ» → «Важная новость о пособиях» (аббревиатуры в нормальном тексте не трогаем)."""
    letters = [c for c in t if c.isalpha()]
    if letters and sum(c.isupper() for c in letters) / len(letters) > 0.8 and len(letters) > 12:
        return t[:1].upper() + t[1:].lower()
    return t


def _title(inner_html: str, lines: list[str]) -> str:
    """Заголовок поста: выделенная жирным первая фраза, иначе первая строка или первое предложение."""
    m = re.match(r"\s*(?:<[^>]+>\s*)*?<(b|strong)>(.*?)</\1>", inner_html, re.S)
    bold = _LEAD_JUNK.sub("", _plain(m.group(2))).strip() if m else ""
    if 20 <= len(bold) <= 160 and not _SERVICE_TITLE.match(bold):
        return _cap(bold).rstrip(" :—-.")
    cand = [ln for ln in lines if not _SERVICE_TITLE.match(ln) and len(ln) >= 3]
    first = cand[0] if cand else (lines[0] if lines else "")
    if len(first) < 25 and len(cand) > 1:              # «Новости недели:» + следующая строка
        first = (first.rstrip(":") + ": " + cand[1]).strip()
    if len(first) > 120:                               # длинный абзац — первое предложение или начало фразы
        m = re.match(r"(.{30,120}?[.!?…])(\s|$)", first)
        first = m.group(1) if m else first[:110].rsplit(" ", 1)[0] + "…"
    return _cap(first).rstrip(" :—-.")


def parse_page(page: str, handle: str) -> tuple[list[dict], int | None, dict]:
    """Посты одной страницы, номер самого старого поста и сведения о канале."""
    info = {
        "title": htmlmod.unescape((re.search(r'<meta property="og:title" content="([^"]*)"', page) or [None, ""])[1]),
    }
    posts, oldest = [], None
    for chunk in _WRAP.split(page)[1:]:
        m = re.search(r'data-post="([^"/]+)/(\d+)"', chunk)
        t = re.search(r'<time datetime="([^"]+)"', chunk)
        if not m or not t:
            continue
        mid = int(m.group(2))
        oldest = mid if oldest is None else min(oldest, mid)
        tm = _TEXT.search(chunk)
        if not tm:
            continue
        lines = _lines(tm.group(1))
        text = clean_text(" ".join(lines))
        if len(text) < MIN_TEXT:
            continue
        img = _PHOTO.search(chunk)
        title = _title(tm.group(1), lines)
        # текст поста без заголовка, чтобы описание не повторяло его
        body_lines = []
        key = re.sub(r"\W+", " ", title.lower().rstrip("…")).strip()
        for ln in lines:
            nl = re.sub(r"\W+", " ", ln.lower()).strip()
            if key and nl.startswith(key[:60]):
                rest = ln[len(title.rstrip("…")):].lstrip(" .:!?—-") if len(ln) > len(title) + 20 else ""
                if rest:
                    body_lines.append(rest[:1].upper() + rest[1:])
                continue
            if _SERVICE_TITLE.match(ln):
                continue
            body_lines.append(ln)
        posts.append({
            "title": title,
            "link": f"https://t.me/{m.group(1)}/{mid}",
            "description": text,
            "date": t.group(1),
            "image": img.group(1) if img else "",
            "categories": [],
            "blocks": [{"type": "p", "text": clean_text(x)} for x in body_lines if len(x) >= 20],
            "description": clean_text(" ".join(body_lines)) or text,
            "channel": m.group(1),
        })
    return posts, oldest, info


def fetch_channel(src: dict, timeout: int = 20, max_pages: int = MAX_PAGES) -> tuple[list[dict], dict]:
    """Загружает последние посты канала. Возвращает (посты, сведения о загрузке)."""
    t0 = time.time()
    handle = handle_from(src.get("url") or src.get("query") or src.get("slug", ""))
    url = PAGE.format(handle=handle)
    info: dict = {"http": 0, "url": url, "pages": 0}
    posts: list[dict] = []
    before = None
    for _ in range(max_pages):
        body, ctype, code = fetch(url + (f"?before={before}" if before else ""), timeout=timeout)
        info["http"] = code
        if code != 200 or not body:
            if not posts:
                info["error"] = f"HTTP {code or 'нет ответа'}"
            break
        page = decode(body, ctype)
        if "tgme_widget_message_wrap" not in page:
            if not posts:
                info["error"] = "у канала нет публичной ленты (закрыт или не существует)"
            break
        found, oldest, meta = parse_page(page, handle)
        info["pages"] += 1
        info.setdefault("channel_title", meta["title"])
        posts.extend(found)
        if not oldest or oldest == before or oldest <= 1:
            break
        before = oldest
        time.sleep(0.6)  # бережно к t.me
    info["ms"] = int((time.time() - t0) * 1000)
    info["items"] = len(posts)
    if not posts and "error" not in info:
        info["error"] = "в канале нет постов с текстом"
    newest = max((p["date"] for p in posts), default=None)
    if newest:
        info["newest"] = datetime.fromisoformat(newest).astimezone(timezone.utc).isoformat()
    return posts, info
