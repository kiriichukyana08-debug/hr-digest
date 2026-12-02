"""
Краткое описание статьи («о чём она») без языковой модели.

Из полного текста выбираются 1–2 предложения, которые лучше всего передают суть:
  + общие слова с заголовком и ключевые слова самого текста;
  + «смысловые» обороты: «в статье разбираем», «исследование показало», «this article explores»…
  − вступления от первого лица, вопросы, цитаты, ссылки на предыдущее («Это…», «However…»),
    слишком короткие и слишком длинные предложения.
Похожие предложения не берутся дважды. Если у статьи есть подзаголовки, добавляется
фраза «В статье разобраны: …» — она лучше всего показывает структуру материала.
"""

from __future__ import annotations

import math
import re

MAX_CHARS = 420

_STOP = set("""
и в во не что он на я с со как а то все она так его но да ты к у же вы за бы по только ее мне было вот от меня еще нет о
из ему теперь когда даже ну вдруг ли если уже или ни быть был него до вас нибудь опять уж вам ведь там потом себя ничего
ей может они тут где есть надо ней для мы тебя их чем была сам чтоб без будто чего раз тоже себе под будет ж тогда кто
этот того потому этого какой совсем ним здесь этом один почти мой тем чтобы нее сейчас были куда зачем всех никогда можно
при наконец два об другой хоть после над больше тот через эти нас про всего них какая много разве три эту моя впрочем
хорошо свою этой перед иногда лучше чуть том нельзя такой им более всегда конечно всю между это также которые который
которая которых которого которой очень год года году лет свой своих своей своё свои своим например именно поэтому однако
the a an and or but if then of to in on for with at by from as is are was were be been being this that these those it its
their there they them we our you your he she his her i my me not no can will would should could may might must do does
did have has had also more most other such than into about over after before between through during new said says
""".split())

_Q = r"(о |об |про |как |что |почему |зачем |какие |какой |каким |где |когда |сколько |чем |на примере|основн|главн|ключев|типов)"
_ABOUT = [re.compile(p, re.I) for p in [
    r"в (этой |данной |новой )?(статье|материале|тексте|обзоре|колонке|части|заметке|подборке)",
    r"\b(расскаж|разбер|разбира|покаж|объясн|рассмотр|рассказыва|обсуди|сравни)\w*,?\s+" + _Q,
    r"\bпоговорим\b", r"речь (пойд|ид)", r"\bпосвящ", r"исследовани\w* (показал|выявил)", r"\bопрос\w* (показал|выявил)",
    r"по данным", r"\bвыяснил", r"\bвступ\w* в силу", r"\bзакон\w* (вводит|устанавлива|обязыва)",
    r"\bразъясн(ил|ило|или|ение)\b", r"\bпредлага\w* (ввести|изменить|разрешить|обязать)",
    r"\bthis (article|piece|post|guide|report|study)", r"\bin this (article|piece|post|guide)",
    r"\bwe (explore|examine|look at|outline|share|break down)", r"\b(explains|explores|examines|outlines) (how|why|what)",
    r"\baccording to", r"\b(survey|study|report|research|poll|analysis) (found|shows|showed|reveals|revealed|finds)",
    r"\bfound that", r"\b(launched|introduced|announced|unveiled)\b", r"\b(will|must) now\b",
]]
_FIRST_PERSON = re.compile(r"\b(я|мне|меня|мной|мой|моя|моё|мои|моего|my|me|i'm|i've|i'd)\b|(^|\s)i\s", re.I)
_SECOND_PERSON = re.compile(r"\b(вы|вас|вам|ваш|ваша|ваше|ваши|you|your|you're|you've)\b", re.I)
_BYLINE = re.compile(r"^([Bb]y|BY|[Аа]втор:?)\s+[A-ZА-ЯЁ][\w’'.-]+(\s+[A-ZА-ЯЁ][\w’'.-]+){0,2}\s+(?=[A-ZА-ЯЁ])")
_ANAPHORA = re.compile(r"^(это|эти|этот|эта|поэтому|также|однако|но|и|а|при этом|кроме того|впрочем|отсюда|тогда|"
                       r"it|this|that|these|those|but|and|however|so|also|then|here|there|they)\b", re.I)
_JUNK = re.compile(r"подпис|subscribe|newsletter|cookie|реклам|advertis|click here|sign up|читайте также|read more|"
                   r"photo:|фото:|источник:|source:|©", re.I)
_GENERIC_HEAD = re.compile(r"^(заключени|вывод|итог|введени|faq|вопросы и ответы|conclusion|summary|introduction|key takeaways|"
                           r"takeaways|related|comments|комментари|об авторе|about the author|share|contents|оглавлени|содержани|"
                           r"references|sources|источники|ссылки|подпис|subscribe|read more|что дальше|what's next|table of contents|"
                           r"frequently asked)", re.I)
_SENT_SPLIT = re.compile(r"(?<=[.!?…])\s+(?=[«\"“(A-ZА-ЯЁ0-9])")
_ABBR = re.compile(r"\b(т\.е|т\.к|т\.д|т\.п|др|пр|г|гг|руб|тыс|млн|млрд|им|ул|см|стр|ст|ч|п|пп|подп|абз|ред|утв|рис|табл|e\.g|i\.e|mr|mrs|ms|dr|inc|ltd|co|vs|etc|u\.s|u\.k|no|st)\.$", re.I)


def _stem(w: str) -> str:
    w = w.lower().replace("ё", "е")
    return w[:6] if re.match(r"[а-я]", w) else re.sub(r"(ing|ed|es|s|ly|ment|ments|ion|ions)$", "", w)[:7]


def _tokens(s: str) -> list[str]:
    return [_stem(w) for w in re.findall(r"[A-Za-zА-Яа-яЁё][A-Za-zА-Яа-яЁё-]{2,}", s) if w.lower() not in _STOP]


_SERVICE = re.compile(r"this post was originally published on this site\.?|read complete article.*$|see also\b.*$|"
                      r"the post .*? appeared first on .*$|continue reading.*$|читать (далее|полностью).*$", re.I)


def _strip_service(t: str) -> str:
    return _SERVICE.sub(" ", t or "").strip()


def split_sentences(text: str) -> list[str]:
    raw = _SENT_SPLIT.split(re.sub(r"\s+", " ", text).strip())
    out: list[str] = []
    for part in raw:  # склеиваем ложные разрывы после сокращений («т.е.», «U.S.»)
        if out and _ABBR.search(out[-1]):
            out[-1] += " " + part
        else:
            out.append(part)
    return [s.strip() for s in out if s.strip()]


def _headings(blocks: list[dict]) -> list[str]:
    heads = []
    for b in blocks:
        if b.get("type") != "h":
            continue
        h = re.sub(r"^[\d.\s)–—-]+", "", b["text"]).strip(" .:;—-")
        if not 3 <= len(h) <= 80 or _GENERIC_HEAD.search(h) or h.endswith("?") and len(h) > 60:
            continue
        if h.lower() not in (x.lower() for x in heads):
            heads.append(h)
    return heads


def _lower_first(s: str) -> str:
    if re.match(r"^[А-ЯЁ]\s", s):  # «У Kimi Code…» → «у Kimi Code…»
        return s[0].lower() + s[1:]
    return _lower_first_word(s)


def _lower_first_word(s: str) -> str:
    # «Python» и «SQL» оставляем как есть, «Статистика и эксперименты» → «статистика и эксперименты»
    if len(s) > 1 and s[0].isupper() and s[1].islower() and not re.match(r"^[A-Z][a-z]+[A-Z]", s):
        first_word = s.split()[0]
        if re.match(r"[А-ЯЁ]", first_word) or first_word.lower() in _STOP or len(s.split()) > 1:
            return s[0].lower() + s[1:]
    return s


_CLAUSE = re.compile(r",\s+(?=(?:но|однако|а|зато|but|while|whereas)\s)|;\s+|\s+—\s+(?=[а-яa-z])")


def _clauses(s: str) -> list[str]:
    """Части длинного предложения, которые могут сами по себе передать суть."""
    if len(s) <= 200:
        return []
    out = []
    for part in _CLAUSE.split(s):
        part = re.sub(r"^(но|однако|а|зато|but|while|whereas)\s+", "", part.strip(), flags=re.I).strip(" ,;—")
        if 60 <= len(part) <= 260:
            part = part[0].upper() + part[1:]
            out.append(part if part.endswith((".", "!", "…")) else part + ".")
    return out


def summarize(title: str, blocks: list[dict] | None = None, text: str = "", lang: str = "ru",
              kind: str = "news", max_chars: int = MAX_CHARS, lead: str = "") -> str:
    """Возвращает 2–3 предложения о том, про что статья.

    blocks — полный текст (заголовки и абзацы), text — запасной текст (анонс из RSS),
    lead — редакционный анонс / описание страницы (предложения из него получают бонус).
    """
    blocks = blocks or []
    paras = [_strip_service(b["text"]) for b in blocks if b.get("type") == "p"] or ([_strip_service(text)] if text else [])
    paras = [x for x in paras if x]
    lead = _strip_service(lead)
    # кандидаты: (порядковый номер, предложение, откуда: intro / outro / middle / lead / clause)
    all_sent: list[tuple[int, str, str]] = []
    n_par = len(paras)
    norm = lambda x: re.sub(r"\W+", " ", x.lower()).strip()
    lead_sents = [_BYLINE.sub("", x) for x in split_sentences(lead)] if lead else []
    lead_norms = {norm(x) for x in lead_sents}
    for pi, p in enumerate(paras):
        zone = "intro" if pi < 3 else "middle"   # в последних абзацах чаще призывы и ссылки, чем выводы
        for s in split_sentences(p):
            s = _BYLINE.sub("", s)
            all_sent.append((len(all_sent), s, "lead" if norm(s) in lead_norms else zone))
    body_norms = {norm(x[1]) for x in all_sent}
    for i, s in enumerate(lead_sents):  # редакционный анонс, которого нет в тексте, ставим в начало
        if norm(s) not in body_norms:
            all_sent.append((-1000 + i, s, "lead"))
    if not all_sent:
        return ""
    sentences: list[tuple[int, str, str]] = []
    for idx, s, zone in all_sent:
        sentences.append((idx, s, zone))
        for cl in _clauses(s):
            sentences.append((idx, cl, "clause:" + zone))

    doc_tf: dict[str, int] = {}
    for _, s, _z in all_sent:
        for t in set(_tokens(s)):
            doc_tf[t] = doc_tf.get(t, 0) + 1
    title_t = set(_tokens(title))
    n = len(all_sent)
    news_like = kind == "news" or n <= 8

    scored = []
    for idx, s, zone in sentences:
        toks = set(_tokens(s))
        if not toks or _JUNK.search(s):
            continue
        about = sum(1 for p in _ABOUT if p.search(s))
        base_zone = zone.split(":")[-1]
        # в длинных материалах суть ищем во вступлении, выводах, анонсе и фразах «о чём»
        if not news_like and base_zone == "middle" and not about:
            continue
        L = len(s)
        central = sum(math.log(1 + doc_tf.get(t, 0)) for t in toks) / math.sqrt(len(toks) + 2)
        score = central
        score += 2.5 * len(toks & title_t)
        score += 2.5 * about
        if base_zone == "lead":
            score += 1.0
        if zone.startswith("clause"):
            score -= 0.5
        if _FIRST_PERSON.search(s):
            score -= 2.5
        if _SECOND_PERSON.search(s):
            score -= 1.5
        if _ANAPHORA.search(s):
            score -= 1.5
        if "?" in s:
            score -= 2.0
        if s[:1] in "«\"“—–-" or s.endswith((":", "…")):
            score -= 2.0
        if L < 50:
            score -= 3.0
        elif L > 300:
            score -= 3.0 + (L - 300) / 80
        elif L > 230:
            score -= 1.0
        # позиция: в новостях суть обычно в первых предложениях
        pos = 0 if idx < 0 else idx / max(1, n - 1)
        score += (2.0 if news_like else 0.8) * (1 - pos) ** 2
        scored.append((score, idx, s, toks))

    heads = _headings(blocks)
    heads_line = ""
    if len(heads) >= 3:
        listed = "; ".join(_lower_first(h) for h in heads[:5])
        heads_line = (f"В статье разобраны: {listed}." if lang == "ru" else f"The article covers: {listed}.")
        if len(heads_line) > 230:
            heads_line = heads_line[:227].rsplit(";", 1)[0] + "."

    budget = max_chars - (len(heads_line) + 1 if heads_line else 0)
    want = 1 if heads_line else 3
    chosen: list[tuple[int, str, set]] = []
    used = 0
    for score, idx, s, toks in sorted(scored, key=lambda x: -x[0]):
        if len(chosen) >= want:
            break
        if used + len(s) > budget and chosen:
            continue
        if any(len(toks & c[2]) / max(1, len(toks | c[2])) > 0.45 for c in chosen):
            continue  # слишком похоже на уже выбранное
        if len(s) > budget:
            continue
        chosen.append((idx, s, toks))
        used += len(s) + 1
        if not heads_line and len(chosen) >= 2 and used > budget * 0.6:
            break
    if not chosen and scored:
        best = max(scored, key=lambda x: x[0])
        s = best[2]
        chosen = [(best[1], s[: budget].rsplit(" ", 1)[0].rstrip(",;:—- ") + "…", best[3])]
    out = " ".join(s for _, s, _ in sorted(chosen))
    return (out + (" " + heads_line if heads_line else "")).strip()
