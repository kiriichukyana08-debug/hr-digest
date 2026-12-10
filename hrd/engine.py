"""
Движок сбора HR-дайджеста.

Этапы задачи сбора (как в pipeline образца):
  fetch     — загрузка источников (RSS / Bing News)
  filter    — фильтрация и разметка: HR-признаки, темы, тип материала, релевантность
  dedupe    — дедупликация внутри задачи и с базой
  enrich    — догрузка описаний со страниц статей (2–3 предложения)
  save      — сохранение в базу

По каждому найденному материалу пишется решение (таблица decisions):
сохранён / дубликат / отклонён — с причиной и сработавшими словами.
"""

from __future__ import annotations

import hashlib
import html
import json
import re
import subprocess
import time
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from urllib.parse import parse_qs, quote_plus, urlencode, urlparse, urlunparse

from .store import Store, now_iso
from .relevance_guard import off_topic_reason, labor_law_evidence, business_layoff

UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")

STAGES = [
    ("fetch", "Загрузка"),
    ("filter", "Фильтрация и разметка"),
    ("dedupe", "Дедупликация"),
    ("enrich", "Текст статей"),
    ("save", "Сохранение"),
    ("translate", "Перевод анонсов"),
]
STAGE_WEIGHT = {"fetch": (0, 35), "filter": (35, 45), "dedupe": (45, 50), "enrich": (50, 85), "save": (85, 90),
                "translate": (90, 100)}


class Cancelled(Exception):
    pass

# --------------------------------------------------------------------------
# Сеть
# --------------------------------------------------------------------------

def fetch(url: str, timeout: int = 15, max_bytes: int = 3_000_000) -> tuple[bytes, str, int]:
    """Загружает URL через curl (стабильно работает с сертификатами macOS/Windows)."""
    marker = b"\n__HRD__"
    cmd = ["curl", "-s", "-L", "--compressed", "-m", str(timeout), "-A", UA,
           "-H", "Accept-Language: ru,en;q=0.8", "--max-filesize", str(max_bytes),
           "-w", "\n__HRD__%{content_type}__HRD__%{http_code}", url]
    try:
        out = subprocess.run(cmd, capture_output=True, timeout=timeout + 5).stdout
    except (subprocess.TimeoutExpired, FileNotFoundError):
        return b"", "", 0
    idx = out.rfind(marker)
    if idx < 0:
        return out, "", 0
    body, tail = out[:idx], out[idx + len(marker):].decode("latin-1")
    parts = tail.split("__HRD__")
    ctype = parts[0] if parts else ""
    code = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else 0
    return body, ctype, code


def decode(body: bytes, ctype: str = "") -> str:
    m = re.search(r"charset=([\w-]+)", ctype or "", re.I)
    enc = m.group(1) if m else None
    if not enc:
        head = body[:3000].decode("ascii", "ignore")
        m = re.search(r'(?:encoding|charset)=["\']?([\w-]+)', head, re.I)
        enc = m.group(1) if m else "utf-8"
    try:
        return body.decode(enc, "replace")
    except LookupError:
        return body.decode("utf-8", "replace")

# --------------------------------------------------------------------------
# Текст
# --------------------------------------------------------------------------

_TAG = re.compile(r"<[^>]+>")
_WS = re.compile(r"\s+")
_JUNK = [re.compile(p, re.I) for p in [
    r"the post .*? appeared first on .*?\.?$", r"\bread more\b.*$", r"\bcontinue reading\b.*$",
    r"читать далее.*$", r"читать полностью.*$", r"подробнее\s*$", r"\[…\]|\[\.\.\.\]",
    r"this article was originally published.*$", r"\(adsbygoogle.*$",
    r"this post was originally published on this site\.?", r"read complete article.*$", r"\bsee also\b.*$",
]]
_SENT = re.compile(r"(?<=[.!?…])\s+(?=[«\"“A-ZА-ЯЁ0-9])")


def clean_text(raw: str | None) -> str:
    if not raw:
        return ""
    s = html.unescape(raw)
    s = re.sub(r"(?is)<(script|style|figure|figcaption)[^>]*>.*?</\1>", " ", s)
    s = re.sub(r"(?i)<br\s*/?>|</p>|</li>|</h\d>", ". ", s)
    s = _TAG.sub(" ", s)
    s = html.unescape(s)
    s = re.sub(r"https?://\S+\.(?:png|jpe?g|gif|webp|svg)\S*", " ", s, flags=re.I)
    s = re.sub(r"^\s*https?://\S+\s*", " ", s)
    s = _WS.sub(" ", s).strip()
    for j in _JUNK:
        s = j.sub("", s).strip()
    s = re.sub(r"\.{3,}", "…", s)
    s = re.sub(r"\s+…", "…", s)
    s = re.sub(r"(\.\s*){2,}", ". ", s)
    s = re.sub(r"\s+([.,!?;:])", r"\1", s)
    s = s.strip(" ") if s.endswith("…") else s.strip(" .")
    return s + ("." if s and s[-1:] not in ".!?…”\"»)'" else "")


def norm_title(s: str) -> str:
    return re.sub(r"[^\w]+", " ", (s or "").lower()).strip()


def summarize(text: str, title: str = "", max_chars: int = 460) -> str:
    """2–3 предложения, не длиннее max_chars, без повторения заголовка."""
    if not text:
        return ""
    t_norm = norm_title(title)
    out: list[str] = []
    total = 0
    for s in (x.strip() for x in _SENT.split(text)):
        if len(s) <= 2:
            continue
        ns = norm_title(s)
        if ns == t_norm or (t_norm and ns.startswith(t_norm[:60]) and len(s) < len(title) + 15):
            continue
        if len(s) < 25 and not out:
            continue
        if total + len(s) > max_chars and len(out) >= 2:
            break
        if total + len(s) > max_chars:
            out.append(s[: max_chars - total].rsplit(" ", 1)[0].rstrip(",;:—- ") + "…")
            break
        out.append(s)
        total += len(s) + 1
        if len(out) >= 3:
            break
    if len(out) >= 3 and out[-1].endswith(("…", "...")):
        out.pop()
    return " ".join(out)


def parse_date(s: str | None) -> datetime | None:
    if not s:
        return None
    s = s.strip()
    try:
        d = parsedate_to_datetime(s)
    except (TypeError, ValueError, IndexError):
        d = None
    if d is None:
        try:
            d = datetime.fromisoformat(s.replace("Z", "+00:00"))
        except ValueError:
            m = re.match(r"(\d{4}-\d{2}-\d{2})", s)
            if not m:
                return None
            d = datetime.fromisoformat(m.group(1))
    if d.tzinfo is None:
        d = d.replace(tzinfo=timezone.utc)
    return d.astimezone(timezone.utc)


def canonical_url(url: str) -> str:
    p = urlparse(url.strip())
    q = {k: v for k, v in parse_qs(p.query).items()
         if not k.lower().startswith(("utm_", "fbclid", "gclid", "ref", "rss", "mc_"))}
    return urlunparse((p.scheme or "https", p.netloc.lower().removeprefix("www."),
                       p.path.rstrip("/"), "", urlencode(q, doseq=True), ""))


def article_id(url: str) -> str:
    return hashlib.md5(canonical_url(url).encode()).hexdigest()[:12]


def domain_of(url: str) -> str:
    return urlparse(url).netloc.lower().removeprefix("www.")


def is_cyrillic(s: str) -> bool:
    low = s.lower()
    return len(re.findall(r"[а-яё]", low)) > len(re.findall(r"[a-z]", low))

# --------------------------------------------------------------------------
# RSS / Atom
# --------------------------------------------------------------------------

def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1].lower() if "}" in tag else tag.lower().split(":")[-1]


def parse_feed(xml_text: str) -> list[dict]:
    xml_text = re.sub(r"^[^<]+", "", xml_text.strip())
    xml_text = re.sub(r"&(?!(#\d+|#x[0-9a-fA-F]+|[a-zA-Z]+);)", "&amp;", xml_text)
    try:
        root = ET.fromstring(xml_text.encode("utf-8"))
    except ET.ParseError:
        return parse_feed_regex(xml_text)
    items = []
    for el in root.iter():
        if _local(el.tag) not in ("item", "entry"):
            continue
        d: dict = {"categories": []}
        for ch in el:
            name = _local(ch.tag)
            text = (ch.text or "").strip()
            if name == "title":
                d["title"] = text
            elif name == "link":
                href = ch.get("href")
                if href and ch.get("rel", "alternate") == "alternate":
                    d.setdefault("link", href)
                elif text:
                    d.setdefault("link", text)
            elif name in ("description", "summary") and text:
                d.setdefault("description", text)
            elif name in ("encoded", "content") and text:
                d["content"] = text
            elif name in ("pubdate", "published", "date"):
                if not d.get("date") or d.get("date_kind") == "updated":
                    d["date"], d["date_kind"] = text, "published"
            elif name == "updated":
                if not d.get("date"):
                    d["date"], d["date_kind"] = text, "updated"
            elif name == "category":
                d["categories"].append(text or ch.get("term", ""))
            elif name in ("thumbnail", "image") and (ch.get("url") or text):
                d.setdefault("image", ch.get("url") or text)
            elif name in ("content", "enclosure") and ch.get("url") and "image" in (ch.get("type") or ch.get("medium") or "image"):
                d.setdefault("image", ch.get("url"))
        if d.get("title") and d.get("link"):
            items.append(d)
    return items


def parse_feed_regex(xml_text: str) -> list[dict]:
    items = []
    for block in re.findall(r"(?is)<(?:item|entry)\b.*?</(?:item|entry)>", xml_text):
        def grab(tag):
            m = re.search(rf"(?is)<{tag}\b[^>]*>(.*?)</{tag}>", block)
            if not m:
                return ""
            return re.sub(r"(?s)^<!\[CDATA\[(.*)\]\]>$", r"\1", m.group(1).strip()).strip()
        link = grab("link") or (re.search(r'<link[^>]+href="([^"]+)"', block) or [None, ""])[1]
        published = grab("pubDate") or grab("published") or grab("dc:date")
        items.append({"title": html.unescape(grab("title")), "link": html.unescape(link),
                      "description": grab("description") or grab("summary"),
                      "content": grab("content:encoded"),
                      "date": published or grab("updated"),
                      "date_kind": "published" if published else "updated",
                      "categories": []})
    return [i for i in items if i["title"] and i["link"]]


def bing_url(q: str, lang: str) -> str:
    params = {"q": q, "format": "rss", "qft": 'sortbydate="1"', "count": "50"}
    params.update({"setlang": "ru", "cc": "RU", "mkt": "ru-RU"} if lang == "ru"
                  else {"setlang": "en", "cc": "US", "mkt": "en-US"})
    return "https://www.bing.com/news/search?" + urlencode(params, quote_via=quote_plus)


def parse_bing(text: str) -> list[dict]:
    out = []
    for block in re.findall(r"(?is)<item>.*?</item>", text):
        def g(tag):
            m = re.search(rf"(?is)<{tag}>(.*?)</{tag}>", block)
            return html.unescape(m.group(1).strip()) if m else ""
        link = g("link")
        real = parse_qs(urlparse(link).query).get("url", [link])[0]
        out.append({"title": g("title"), "link": real, "description": g("description"),
                    "date": g("pubDate"), "categories": [], "source_name": g("News:Source")})
    return out


def fetch_source(src: dict, timeout: int | None = None) -> tuple[list[dict], dict]:
    """Загружает один источник. Возвращает (сырые элементы, сведения о загрузке)."""
    if src["type"] == "telegram":
        from .telegram import fetch_channel  # здесь, чтобы не было циклического импорта
        return fetch_channel(src, timeout=timeout or 20)
    t0 = time.time()
    url = src["url"] if src["type"] == "rss" else bing_url(src["query"], src.get("lang") or "ru")
    if src["type"] == "search":
        time.sleep(0.3)
    body, ctype, code = fetch(url, timeout=timeout or (30 if src["type"] == "rss" else 15))
    info = {"http": code, "ms": int((time.time() - t0) * 1000), "bytes": len(body), "url": url}
    if code != 200 or not body:
        info["error"] = f"HTTP {code or 'нет ответа'}"
        return [], info
    text = decode(body, ctype)
    raw = parse_feed(text) if src["type"] == "rss" else parse_bing(text)
    info["items"] = len(raw)
    if not raw:
        info["error"] = "лента пустая или не распознана"
    return raw, info

# --------------------------------------------------------------------------
# Классификатор (настраивается во вкладке «Настройка разметки»)
# --------------------------------------------------------------------------

def _compile(patterns: list[str]) -> list[re.Pattern]:
    out = []
    for p in patterns:
        p = (p or "").strip()
        if not p:
            continue
        try:
            out.append(re.compile(p))
        except re.error:
            out.append(re.compile(re.escape(p.lower())))
    return out


class Classifier:
    def __init__(self, cfg: dict):
        self.cfg = cfg
        self.version = cfg.get("version", 1)
        self.cats = [(c["id"], [(p, False) for p in _compile(c.get("strong", []))] +
                      [(p, True) for p in _compile(c.get("weak", []))]) for c in cfg["categories"]]
        self.anchors = _compile(cfg.get("anchors", []))
        self.practice = _compile(cfg.get("practice", []))
        self.analytics = _compile(cfg.get("analytics", []))
        self.min_hr = float(cfg.get("min_score_hr", 1))
        self.min_general = float(cfg.get("min_score_general", 3))

    def score(self, title: str, body: str) -> tuple[dict, dict, dict]:
        """(общий балл, балл по сильным признакам, сработавшие слова) по темам."""
        t, b = title.lower(), body.lower()
        scores, strong, matched = {}, {}, {}
        for cat, pats in self.cats:
            total = st = 0.0
            words = []
            for p, weak in pats:
                m = p.search(t)
                hit = 3 if m else 0
                if not m:
                    m = p.search(b)
                    hit = 1 if m else 0
                if not hit:
                    continue
                words.append(m.group(0).strip() + (" (заг.)" if hit == 3 else "") + (" ~" if weak else ""))
                if weak:
                    total += hit / 2
                else:
                    total += hit
                    st += hit
            if total:
                scores[cat], strong[cat], matched[cat] = total, st, words[:12]
        return scores, strong, matched

    def anchor(self, text: str) -> str | None:
        low = text.lower()
        for p in self.anchors:
            m = p.search(low)
            if m:
                return m.group(0)
        return None

    def kind(self, title: str, body: str, source_name: str) -> tuple[str, list[str]]:
        t, b = title.lower(), body.lower()
        pr = an = 0
        words = []
        for p in self.practice:
            m = p.search(t)
            if m:
                pr += 3; words.append("практика: " + m.group(0))
            elif p.search(b):
                pr += 1
        for p in self.analytics:
            m = p.search(t)
            if m:
                an += 3; words.append("аналитика: " + m.group(0))
            elif p.search(b):
                an += 1
        if source_name == "AIHR" or source_name.startswith("Хабр"):
            pr += 2
        if pr >= 3 and pr >= an:
            return "practice", words
        if an >= 3:
            return "analytics", words
        if pr >= 2:
            return "practice", words
        return "news", words

    def classify(self, title: str, body: str, source: dict, extra_terms: str = "",
                 query_topic: str | None = None) -> dict:
        """Полное решение по материалу: принят ли, тема, релевантность, причина и сработавшие слова."""
        general = bool(source.get("general"))
        hint = source.get("topic") if source.get("type") in ("rss", "telegram") else None
        res: dict = {"accepted": False, "reason": "", "matched": {}}
        context = title + '. ' + body
        off_topic = off_topic_reason(title, body)
        if off_topic:
            res['reason'] = off_topic
            return res
        legal_context = labor_law_evidence(context)
        anchor = None
        if general or query_topic:
            anchor = self.anchor(f"{title}. {body} {extra_terms}")
            if not anchor:
                res["reason"] = "нет HR-признака (работник, работодатель, найм…)"
                return res
        scores, strong, matched = self.score(title, body + " " + extra_terms)
        if not legal_context:
            for mapping in (scores, strong, matched):
                mapping.pop('labor_law', None)
            if query_topic == 'labor_law':
                query_topic = None
            if hint == 'labor_law':
                hint = None
        if business_layoff(context) and not legal_context:
            scores['corporate'] = max(3, scores.get('corporate', 0))
            strong['corporate'] = max(3, strong.get('corporate', 0))
            matched.setdefault('corporate', []).append('сокращение персонала в компании')
        res["matched"] = {"темы": matched}
        if anchor:
            res["matched"]["hr_признак"] = anchor
        if (general or query_topic) and not any(strong.values()):
            res["scores"] = scores
            res["reason"] = "только слабые признаки (суд, закон, офис…) без HR-специфики"
            return res
        if query_topic:
            scores[query_topic] = scores.get(query_topic, 0) + 2
        if hint:
            scores[hint] = scores.get(hint, 0) + 1.5
        res["scores"] = scores
        if not scores:
            res["reason"] = "не подошла ни одна тема"
            return res
        best = max(scores.values())
        need = self.min_general if (general or query_topic) else self.min_hr
        if best < need:
            res["reason"] = f"балл {best:g} ниже порога {need:g}"
            return res
        ordered = sorted(scores.items(), key=lambda kv: -kv[1])
        res.update({
            "accepted": True,
            "category": ordered[0][0],
            "categories": [ordered[0][0]] + [c for c, s in ordered[1:] if s >= max(3, best * 0.6)][:2],
            "best": best,
            "relevance": min(100, int(round(best * 10))),
        })
        return res

# --------------------------------------------------------------------------
# Догрузка описаний
# --------------------------------------------------------------------------

def _meta(page: str, *names: str) -> str:
    for n in names:
        for pat in (rf'<meta[^>]+(?:name|property)=["\']{re.escape(n)}["\'][^>]*content=["\']([^"\']+)',
                    rf'<meta[^>]+content=["\']([^"\']+)["\'][^>]*(?:name|property)=["\']{re.escape(n)}["\']'):
            m = re.search(pat, page, re.I)
            if m:
                return html.unescape(m.group(1)).strip()
    return ""


def needs_enrich(body: str, title: str) -> bool:
    s = summarize(body, title)
    return len(s) < 170 or s.endswith(("...", "…")) or len(_SENT.split(s)) < 2


def enrich(item: dict) -> tuple[bool, str]:
    """Пробует взять описание со страницы. Возвращает (улучшено, комментарий)."""
    body, ctype, code = fetch(item["url"], timeout=10, max_bytes=2_500_000)
    if code != 200 or not body:
        return False, f"страница не открылась (HTTP {code or 'нет ответа'})"
    if "html" not in (ctype or "html"):
        return False, f"не HTML ({ctype})"
    page = decode(body, ctype)
    desc = _meta(page, "og:description", "description", "twitter:description")
    if not item.get("image"):
        img = _meta(page, "og:image", "twitter:image")
        if img.startswith("http"):
            item["image"] = img
    article = re.search(r"(?is)<article\b.*?</article>", page)
    scope = article.group(0) if article else page
    paras = []
    for p in re.findall(r"(?is)<p\b[^>]*>(.*?)</p>", scope):
        t = clean_text(p)
        if len(t) >= 80 and not re.search(r"cookie|подпис|subscribe|©|javascript|newsletter", t, re.I):
            paras.append(t)
        if sum(len(x) for x in paras) > 900:
            break
    current = summarize(item.get("_body", ""), item["title"])
    for cand in ([clean_text(desc)] if desc else []) + [" ".join(paras)]:
        s = summarize(cand, item["title"])
        if len(s) > len(current) and len(s) >= 120:
            item["_body"] = cand
            return True, "описание взято со страницы"
    return False, "на странице нет более полного описания"

# --------------------------------------------------------------------------
# Задача сбора
# --------------------------------------------------------------------------

class JobRunner:
    def __init__(self, store: Store, job: dict):
        self.store = store
        self.job = job
        self.jid = job["id"]
        self.funnel = {"sources": 0, "sources_failed": 0, "found": 0, "too_old": 0, "rejected": 0,
                       "relevant": 0, "duplicates": 0, "new": 0, "enriched": 0, "no_summary": 0,
                       "saved": 0, "translated": 0, "errors": 0, "repeats": 0}
        self.by_source: dict[str, dict] = {}
        self._last_push = 0.0

    # --- служебное
    def check_cancel(self) -> None:
        j = self.store.get_job(self.jid)
        if j and j["cancel"]:
            raise Cancelled()

    def progress(self, stage: str, frac: float, force: bool = False) -> None:
        lo, hi = STAGE_WEIGHT[stage]
        now = time.time()
        if force or now - self._last_push > 0.7:
            self._last_push = now
            self.store.update_job(self.jid, stage=stage, progress=round(lo + (hi - lo) * min(1, frac), 1),
                                  funnel=self.funnel, by_source=self.by_source)

    def src_stat(self, name: str) -> dict:
        return self.by_source.setdefault(name, {"found": 0, "relevant": 0, "saved": 0, "duplicates": 0,
                                                "rejected": 0, "too_old": 0, "error": None})

    def decision(self, it: dict, decision: str, reason: str = "", article: str | None = None) -> None:
        url = it.get("url")
        if decision in ("rejected", "duplicate") and url:
            # Источники отдают одни и те же материалы при каждом сборе. Если по материалу уже есть такое же решение
            # с той же причиной, новую строку не пишем — только отмечаем повтор (иначе журнал растёт на тысячи строк в день).
            ex = self.store.one("SELECT id FROM decisions WHERE url=? AND decision=? AND reason=? ORDER BY id DESC LIMIT 1",
                                (url, decision, reason))
            if ex:
                self.store.x("UPDATE decisions SET repeats=repeats+1, last_seen=? WHERE id=?", (now_iso(), ex["id"]))
                self.funnel["repeats"] += 1
                return
        self.store.x(
            "INSERT INTO decisions(job_id,ts,source,title,url,published,decision,reason,category,categories,kind,"
            "relevance,scores,matched,summary,region,lang,image,article_id) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (self.jid, now_iso(), it.get("source"), it.get("title"), url, it.get("published"), decision,
             reason, it.get("category"), json.dumps(it.get("categories") or [], ensure_ascii=False), it.get("kind"),
             it.get("relevance"), json.dumps(it.get("scores") or {}, ensure_ascii=False),
             json.dumps(it.get("matched") or {}, ensure_ascii=False),
             it.get("summary") or summarize(it.get("_body", ""), it.get("title", ""))[:600],
             it.get("region"), it.get("lang"), it.get("image"), article))

    # --- основной сценарий
    def run(self) -> None:
        st = self.store
        params = self.job.get("params") or {}
        profile = st.get_profile(self.job.get("profile_id")) or {}
        opts = {
            "min_relevance": int(params.get("min_relevance", profile.get("min_relevance", 10))),
            "max_age_days": int(params.get("max_age_days", profile.get("max_age_days", 180))),
            "max_per_source": int(params.get("max_per_source", profile.get("max_per_source", 100))),
            "enrich": bool(params.get("enrich", profile.get("enrich", 1))),
            "enrich_limit": int(params.get("enrich_limit", profile.get("enrich_limit", 400))),
            "exclude_words": [w.strip().lower() for w in params.get("exclude_words", profile.get("exclude_words") or []) if w.strip()],
        }
        source_ids = params.get("source_ids") or profile.get("source_ids") or []
        sources = st.q(f"SELECT * FROM sources WHERE id IN ({','.join('?' * len(source_ids))})", source_ids) if source_ids else []
        if not sources:
            raise RuntimeError("в задаче нет источников")
        clf = Classifier(st.get_setting("labeling"))
        self.funnel["sources"] = len(sources)
        st.log(self.jid, "start", f"Старт: {len(sources)} источников, глубина {opts['max_age_days']} дн., "
                                  f"мин. релевантность {opts['min_relevance']}%, догрузка описаний: "
                                  f"{'да' if opts['enrich'] else 'нет'}", meta=opts)

        # 1. Загрузка
        self.progress("fetch", 0, force=True)
        fetched: list[tuple[dict, list[dict]]] = []
        done = 0
        rss = [s for s in sources if s["type"] == "rss"]
        search = [s for s in sources if s["type"] == "search"]
        telegram = [s for s in sources if s["type"] == "telegram"]
        for group, workers in ((rss, 10), (search, 4), (telegram, 4)):
            if not group:
                continue
            with ThreadPoolExecutor(max_workers=workers) as ex:
                for src, (raw, info) in zip(group, ex.map(fetch_source, group)):
                    done += 1
                    stat = self.src_stat(src["name"])
                    if info.get("error"):
                        stat["error"] = info["error"]
                        if not raw:
                            self.funnel["sources_failed"] += 1
                        st.log(self.jid, "fetch", f"{src['name']}: {info['error']}", "warn" if raw else "error",
                               src["name"], info["ms"], info)
                    else:
                        st.log(self.jid, "fetch", f"{src['name']}: получено {info['items']} элементов",
                               "info", src["name"], info["ms"], info)
                    fetched.append((src, raw[: opts["max_per_source"]]))
                    self.progress("fetch", done / len(sources))
            self.check_cancel()

        # 2. Фильтрация и разметка
        t0 = time.time()
        now = datetime.now(timezone.utc)
        cutoff = now - timedelta(days=opts["max_age_days"])
        candidates: list[dict] = []
        total_raw = sum(len(r) for _, r in fetched) or 1
        seen = 0
        for src, raw_items in fetched:
            stat = self.src_stat(src["name"])
            for raw in raw_items:
                seen += 1
                self.funnel["found"] += 1
                stat["found"] += 1
                it = self._prepare(raw, src, now)
                if it is None:
                    continue
                if it["_published_dt"] < cutoff:
                    self.funnel["too_old"] += 1
                    stat["too_old"] += 1
                    self.decision(it, "rejected", f"старше {opts['max_age_days']} дн.")
                    continue
                low = (it["title"] + " " + it["_body"]).lower()
                bad = next((w for w in opts["exclude_words"] if w in low), None)
                if bad:
                    self.funnel["rejected"] += 1
                    stat["rejected"] += 1
                    self.decision(it, "rejected", f"стоп-слово профиля: «{bad}»")
                    continue
                res = clf.classify(it["title"], it["_body"], src, " ".join(raw.get("categories") or []),
                                   query_topic=src.get("topic") if src["type"] == "search" else None)
                it["scores"], it["matched"] = res.get("scores"), res.get("matched")
                if not res["accepted"]:
                    self.funnel["rejected"] += 1
                    stat["rejected"] += 1
                    self.decision(it, "rejected", res["reason"])
                    continue
                it.update(category=res["category"], categories=res["categories"], relevance=res["relevance"])
                kind, kwords = clf.kind(it["title"], it["_body"], it["source"])
                it["kind"] = kind
                if kwords:
                    it["matched"]["тип"] = kwords
                if it["relevance"] < opts["min_relevance"]:
                    self.funnel["rejected"] += 1
                    stat["rejected"] += 1
                    self.decision(it, "rejected", f"релевантность {it['relevance']}% ниже порога профиля {opts['min_relevance']}%")
                    continue
                self.funnel["relevant"] += 1
                stat["relevant"] += 1
                candidates.append(it)
                if seen % 25 == 0:
                    self.progress("filter", seen / total_raw)
        st.log(self.jid, "filter", f"Найдено {self.funnel['found']}: по темам {self.funnel['relevant']}, "
                                   f"отклонено {self.funnel['rejected']}, старше глубины {self.funnel['too_old']}",
               duration_ms=int((time.time() - t0) * 1000))
        self.progress("filter", 1, force=True)
        self.check_cancel()

        # 3. Дедупликация
        t0 = time.time()
        fresh: list[dict] = []
        seen_c, seen_t = set(), set()
        for it in sorted(candidates, key=lambda x: -x["relevance"]):
            c, t = it["_canonical"], norm_title(it["title"])[:90]
            dup_reason = None
            if c in seen_c or t in seen_t:
                dup_reason = "повтор внутри задачи"
            else:
                ex = st.one("SELECT id FROM articles WHERE canonical=? OR norm_title=?", (c, t))
                if ex:
                    dup_reason = "уже есть в базе"
                    st.x("UPDATE articles SET last_seen=? WHERE id=?", (now_iso(), ex["id"]))
                    if it.get("published_precision") in ("date", "datetime"):
                        st.x("UPDATE articles SET published=?,published_precision=? WHERE id=?",
                             (it["published"], it["published_precision"], ex["id"]))
            seen_c.add(c)
            seen_t.add(t)
            if dup_reason:
                self.funnel["duplicates"] += 1
                self.src_stat(it["source_key"])["duplicates"] += 1
                self.decision(it, "duplicate", dup_reason, ex["id"] if dup_reason == "уже есть в базе" else None)
                continue
            fresh.append(it)
        self.funnel["new"] = len(fresh)
        st.log(self.jid, "dedupe", f"Новых {len(fresh)}, дубликатов {self.funnel['duplicates']}",
               duration_ms=int((time.time() - t0) * 1000))
        self.progress("dedupe", 1, force=True)
        self.check_cancel()

        # 4. Полный текст статей — по нему строится краткое описание «о чём статья»
        if fresh:
            from .translate import get_article_text  # здесь, чтобы не было циклического импорта
            t0 = time.time()
            todo = fresh[: opts["enrich_limit"]]
            st.log(self.jid, "enrich", f"Загружаю полный текст статей: {len(todo)}")

            def load(it):
                if it.get("_blocks_preset"):
                    it["_blocks"] = it["_blocks_preset"]
                    it["_access_status"] = "ok"
                    st.x("INSERT OR REPLACE INTO article_texts(article_id,status,http,blocks,fetched_at) VALUES(?,?,?,?,?)",
                         (article_id(it["url"]), "ok", 200, json.dumps(it["_blocks"], ensure_ascii=False), now_iso()))
                    return "ok", 200
                txt = get_article_text(st, article_id(it["url"]), it["url"], it["title"])
                it["_blocks"] = txt["blocks"]
                it["_access_status"] = txt["status"]
                desc = txt.get("description") or ""
                if not txt["blocks"] and len(desc) > len(it["_body"]):
                    it["_body"] = desc
                if not it.get("image") and (txt.get("image") or "").startswith("http"):
                    it["image"] = txt["image"]
                return txt["status"], txt.get("http")

            done = 0
            with ThreadPoolExecutor(max_workers=16) as ex:
                for it, (status, http) in zip(todo, ex.map(load, todo)):
                    done += 1
                    if status == "ok":
                        self.funnel["enriched"] += 1
                    else:
                        why = "платный доступ" if status == "paywall" else "сайт не отдал страницу" if status == "blocked" else "на странице мало текста"
                        st.log(self.jid, "enrich", f"{it['title'][:90]} — {why} (HTTP {http}); материал не пройдёт проверку доступности",
                               "warn", it["source"], meta={"url": it["url"]})
                    self.progress("enrich", done / max(1, len(todo)))
                    if done % 20 == 0:
                        self.check_cancel()
            st.log(self.jid, "enrich", f"Полный текст получен у {self.funnel['enriched']} из {len(todo)}",
                   duration_ms=int((time.time() - t0) * 1000))
        self.progress("enrich", 1, force=True)

        # 5. Сохранение
        t0 = time.time()
        ts = now_iso()
        from .summarize import summarize as describe
        for it in fresh:
            if it.get("_access_status") != "ok":
                reason = "платный доступ: полный текст закрыт подпиской" if it.get("_access_status") == "paywall" else "не подтверждён доступный текст статьи"
                self.funnel["rejected"] += 1
                self.src_stat(it["source_key"])["rejected"] += 1
                self.decision(it, "rejected", reason)
                continue
            lead = summarize(it["_body"], it["title"])
            it["summary"] = describe(it["title"], it.get("_blocks"), text=it["_body"], lang=it["lang"],
                                     kind=it.get("kind", "news"), lead=lead) or lead
            if len(it["summary"]) < 60:
                self.funnel["no_summary"] += 1
                self.decision(it, "rejected", "нет внятного описания (меньше 60 знаков)")
                continue
            kind, kwords = clf.kind(it["title"], it["summary"], it["source"])
            it["kind"] = kind
            aid = article_id(it["url"])
            st.x("INSERT OR IGNORE INTO articles(id,canonical,norm_title,url,title,summary,lead,source,domain,lang,region,"
                 "category,categories,kind,relevance,scores,matched,published,image,first_seen,last_seen,job_id,label_version,published_precision) "
                 "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                 (aid, it["_canonical"], norm_title(it["title"])[:90], it["url"], it["title"], it["summary"], lead,
                  it["source"], it["domain"], it["lang"], it["region"], it["category"],
                  json.dumps(it["categories"], ensure_ascii=False), kind, it["relevance"],
                  json.dumps(it["scores"], ensure_ascii=False), json.dumps(it["matched"], ensure_ascii=False),
                  it["published"], it.get("image") or "", ts, ts, self.jid, clf.version, it["published_precision"]))
            self.funnel["saved"] += 1
            self.src_stat(it["source_key"])["saved"] += 1
            self.decision(it, "saved", "", aid)
        st.log(self.jid, "save", f"Сохранено новых материалов: {self.funnel['saved']}",
               duration_ms=int((time.time() - t0) * 1000))
        if self.funnel["repeats"]:
            st.log(self.jid, "save", f"Уже были в журнале с тем же решением: {self.funnel['repeats']} — "
                                     "отмечены как повтор, новые строки не добавлены")
        self.progress("save", 1, force=True)

        # 6. Перевод заголовков и анонсов зарубежных материалов
        foreign = [article_id(it["url"]) for it in fresh if it["lang"] != "ru" and it.get("summary")]
        if foreign and opts.get("translate", True):
            from .translate import translate_brief  # здесь, чтобы не было циклического импорта
            t0 = time.time()
            res = translate_brief(st, ids=foreign, progress=lambda s: self.progress("translate", s["done"] / max(1, s["total"])))
            self.funnel["translated"] = res["done"]
            st.log(self.jid, "translate", f"Переведено анонсов: {res['done']} из {res['total']}"
                   + (f"; ошибка: {res['last_error']}" if res.get("last_error") else ""),
                   "warn" if res["errors"] else "info", duration_ms=int((time.time() - t0) * 1000))
        self.progress("translate", 1, force=True)

    def _prepare(self, raw: dict, src: dict, now: datetime) -> dict | None:
        title = clean_text(raw.get("title")).rstrip(".")
        url = (raw.get("link") or "").strip()
        if not title or not url.startswith("http"):
            return None
        desc = clean_text(raw.get("description"))
        content = clean_text(raw.get("content"))
        body = content if content and len(desc) < 120 else (desc or content)
        source_date = parse_date(raw.get("date"))
        published = source_date or now
        precision = ("datetime" if re.search(r"\d{1,2}:\d{2}", raw.get("date") or "") else "date") if source_date else "unknown"
        if raw.get("date_kind") == "updated":
            precision = "unknown"
        if published > now + timedelta(days=2):
            published = now
            precision = "unknown"
        lang = "ru" if is_cyrillic(title) else "en"
        name = raw.get("source_name") or src["name"] if src["type"] == "search" else src["name"]
        return {
            "title": title, "url": url, "_canonical": canonical_url(url), "_body": body,
            "source": name, "source_key": src["name"], "domain": domain_of(url),
            "lang": lang, "region": "ru" if lang == "ru" else "world",
            "published": published.isoformat(), "published_precision": precision, "_published_dt": published,
            "image": raw.get("image") or "",
            "_blocks_preset": raw.get("blocks"),  # Telegram: текст поста уже есть, страницу качать не нужно
        }

# --------------------------------------------------------------------------
# Переразметка сохранённых материалов
# --------------------------------------------------------------------------

def run_relabel(store: Store, job: dict) -> None:
    params = job.get("params") or {}
    clf = Classifier(store.get_setting("labeling"))
    where, args = ["manual=0"], []
    if params.get("from"):
        where.append("first_seen >= ?"); args.append(params["from"])
    if params.get("to"):
        where.append("first_seen <= ?"); args.append(params["to"] + "T23:59:59")
    if params.get("source"):
        where.append("source = ?"); args.append(params["source"])
    if params.get("category"):
        where.append("category = ?"); args.append(params["category"])
    if params.get("scope", "outdated") == "outdated":
        where.append("label_version < ?"); args.append(clf.version)
    limit = int(params.get("limit", 500))
    rows = store.q(f"SELECT * FROM articles WHERE {' AND '.join(where)} ORDER BY first_seen DESC LIMIT ?", (*args, limit))
    srcs = {s["name"]: s for s in store.q("SELECT * FROM sources")}
    funnel = {"total": len(rows), "changed": 0, "unchanged": 0, "below": 0}
    store.log(job["id"], "relabel", f"Переразметка: {len(rows)} материалов, версия правил {clf.version}")
    for i, a in enumerate(rows, 1):
        src = srcs.get(a["source"]) or {"type": "rss", "general": 0}
        res = clf.classify(a["title"], a["summary"] or "", src)
        kind, kwords = clf.kind(a["title"], a["summary"] or "", a["source"] or "")
        it = {**a, "kind": kind, "scores": res.get("scores"), "matched": res.get("matched")}
        if res["accepted"]:
            it.update(category=res["category"], categories=res["categories"], relevance=res["relevance"])
        else:
            it.update(relevance=0)
            funnel["below"] += 1
        min_feed = int(clf.cfg.get("min_relevance_feed", 10))
        was_visible = (a.get("relevance") or 0) >= min_feed
        now_visible = (it.get("relevance") or 0) >= min_feed
        # Изменением считаем смену темы, типа или видимости в ленте; уточнение процента — нет
        changed = it["category"] != a["category"] or it["kind"] != a["kind"] or was_visible != now_visible
        store.x("UPDATE articles SET category=?, categories=?, kind=?, relevance=?, scores=?, matched=?, label_version=? WHERE id=?",
                (it["category"], json.dumps(it["categories"], ensure_ascii=False), kind, it["relevance"],
                 json.dumps(it["scores"] or {}, ensure_ascii=False), json.dumps(it["matched"] or {}, ensure_ascii=False),
                 clf.version, a["id"]))
        if changed:
            funnel["changed"] += 1
            reason = []
            if it["category"] != a["category"]:
                reason.append(f"тема: {a['category']} → {it['category']}")
            if it["kind"] != a["kind"]:
                reason.append(f"тип: {a['kind']} → {it['kind']}")
            if was_visible != now_visible:
                reason.append(("убран из ленты: " if was_visible else "возвращён в ленту: ")
                              + f"релевантность {a.get('relevance')} → {it.get('relevance')}%"
                              + ("" if res["accepted"] else f" ({res['reason']})"))
            store.x("INSERT INTO decisions(job_id,ts,source,title,url,published,decision,reason,category,categories,kind,"
                    "relevance,scores,matched,summary,region,lang,image,article_id) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (job["id"], now_iso(), a["source"], a["title"], a["url"], a["published"], "relabeled", "; ".join(reason),
                     it["category"], json.dumps(it["categories"], ensure_ascii=False), kind, it["relevance"],
                     json.dumps(it["scores"] or {}, ensure_ascii=False), json.dumps(it["matched"] or {}, ensure_ascii=False),
                     a["summary"], a["region"], a["lang"], a["image"], a["id"]))
        else:
            funnel["unchanged"] += 1
        if i % 20 == 0 or i == len(rows):
            store.update_job(job["id"], stage="relabel", progress=round(100 * i / max(1, len(rows)), 1), funnel=funnel)
            j = store.get_job(job["id"])
            if j and j["cancel"]:
                raise Cancelled()
    store.update_job(job["id"], stage="relabel", progress=100, funnel=funnel)
    store.log(job["id"], "relabel", f"Изменено {funnel['changed']}, без изменений {funnel['unchanged']}, "
                                    f"ниже порога {funnel['below']}")


def run_translate(store: Store, job: dict) -> None:
    """Перевод заголовков и анонсов у уже собранных зарубежных материалов."""
    from .translate import translate_brief
    jid = job["id"]
    store.log(jid, "translate", "Перевожу заголовки и анонсы зарубежных материалов без перевода")

    def prog(stat):
        store.update_job(jid, progress=round(100 * stat["done"] / max(1, stat["total"]), 1),
                         funnel={"total": stat["total"], "translated": stat["done"], "errors": stat["errors"]})

    def cancelled():
        j = store.get_job(jid)
        return bool(j and j["cancel"])

    res = translate_brief(store, limit=int((job.get("params") or {}).get("limit", 3000)), progress=prog, cancelled=cancelled)
    store.update_job(jid, progress=100, funnel={"total": res["total"], "translated": res["done"], "errors": res["errors"]})
    store.log(jid, "translate", f"Переведено {res['done']} из {res['total']}"
              + (f"; не переведено: {res['errors']} — {res.get('last_error')}" if res["errors"] else ""),
              "warn" if res["errors"] else "info")
    if cancelled():
        raise Cancelled()


def run_resummarize(store: Store, job: dict) -> None:
    """Пересобирает краткие описания по полному тексту статей (ручные описания не трогает)."""
    from .summarize import summarize as describe
    from .translate import get_article_text, translate_brief
    jid = job["id"]
    params = job.get("params") or {}
    limit = int(params.get("limit", 5000))
    rows = store.q("SELECT id,url,title,summary,lead,lang,kind,source,region,published,category,categories,relevance,image "
                   "FROM articles WHERE summary_manual=0 ORDER BY published DESC LIMIT ?", (limit,))
    f = {"total": len(rows), "full_text": 0, "blocked": 0, "short": 0, "changed": 0, "translated": 0}
    store.log(jid, "enrich", f"Пересборка описаний: {len(rows)} материалов, загружаю полный текст")

    def load(a):
        return a, get_article_text(store, a["id"], a["url"], a["title"], refresh=bool(params.get("refetch")))

    changed_en: list[str] = []
    done = 0
    with ThreadPoolExecutor(max_workers=16) as ex:
        for a, txt in ex.map(load, rows):
            done += 1
            f["full_text" if txt["status"] == "ok" else txt["status"]] += 1
            lead = a["lead"] or a["summary"] or ""
            body = lead if txt["blocks"] or len(lead) >= len(txt.get("description") or "") else txt["description"]
            new = describe(a["title"], txt["blocks"], text=body, lang=a["lang"], kind=a["kind"], lead=lead)
            if new and len(new) >= 60 and new != a["summary"]:
                f["changed"] += 1
                store.x("UPDATE articles SET summary=?, lead=COALESCE(lead, ?) WHERE id=?", (new, a["summary"], a["id"]))
                if a["lang"] != "ru":
                    store.x("UPDATE articles SET summary_ru=NULL WHERE id=?", (a["id"],))
                    changed_en.append(a["id"])
                store.x("INSERT INTO decisions(job_id,ts,source,title,url,published,decision,reason,category,categories,kind,"
                        "relevance,summary,region,lang,image,article_id) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        (jid, now_iso(), a["source"], a["title"], a["url"], a["published"], "summarized",
                         ("по полному тексту" if txt["blocks"] else "по анонсу (полный текст недоступен)")
                         + " · было: " + (a["summary"] or "")[:300],
                         a["category"], json.dumps(a["categories"] or [], ensure_ascii=False), a["kind"], a["relevance"],
                         new, a["region"], a["lang"], a["image"], a["id"]))
            if done % 20 == 0 or done == len(rows):
                store.update_job(jid, stage="enrich", progress=round(80 * done / max(1, len(rows)), 1), funnel=f)
                j = store.get_job(jid)
                if j and j["cancel"]:
                    raise Cancelled()
    store.log(jid, "enrich", f"Полный текст: {f['full_text']}, сайт не отдал: {f['blocked']}, мало текста: {f['short']}; "
                             f"описание изменено у {f['changed']}")
    if changed_en:
        store.update_job(jid, stage="translate")
        res = translate_brief(store, ids=changed_en, progress=lambda st: store.update_job(
            jid, progress=round(80 + 20 * st["done"] / max(1, st["total"]), 1), funnel={**f, "translated": st["done"]}))
        f["translated"] = res["done"]
        store.log(jid, "translate", f"Переведено новых описаний: {res['done']} из {res['total']}"
                  + (f" — {res.get('last_error')}" if res["errors"] else ""), "warn" if res["errors"] else "info")
    store.update_job(jid, progress=100, funnel=f)


def execute(store: Store, job: dict) -> None:
    """Выполняет задачу и проставляет итоговый статус."""
    jid = job["id"]
    store.update_job(jid, status="running", started_at=now_iso(),
                     stage={"collect": "fetch", "relabel": "relabel", "translate": "translate", "resummarize": "enrich"}[job["kind"]])
    runner = None
    try:
        if job["kind"] == "relabel":
            run_relabel(store, job)
        elif job["kind"] == "translate":
            run_translate(store, job)
        elif job["kind"] == "resummarize":
            run_resummarize(store, job)
        else:
            runner = JobRunner(store, job)
            runner.run()
        store.update_job(jid, status="completed", stage="done", progress=100, finished_at=now_iso())
        store.log(jid, "done", "Задача завершена")
    except Cancelled:
        store.update_job(jid, status="cancelled", finished_at=now_iso())
        store.log(jid, "done", "Задача отменена пользователем", "warn")
    except Exception as e:  # noqa: BLE001 — любая ошибка задачи должна попасть в логи
        import traceback
        store.update_job(jid, status="failed", error_message=str(e), finished_at=now_iso())
        store.log(jid, "error", f"Ошибка: {e}", "error", meta={"trace": traceback.format_exc()[-3000:]})
    finally:
        if runner:
            store.update_job(jid, funnel=runner.funnel, by_source=runner.by_source)
