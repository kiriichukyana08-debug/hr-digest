"""
Публикация ленты в интернет (GitHub Pages), чтобы файл руководителя мог подтягивать свежие данные.

После сборов сервер выкладывает в репозиторий:
  meta.json         — версия (время публикации) и размеры файлов
  feed.json.gz      — свежая лента (сжато)
  admin.json.gz     — вкладка «Сбор»: задачи и логи за последние дни
  decisions.json.gz — журнал решений за последние дни, без повторов (загружается, только когда его открывают)
  index.html        — страница, которая открывает эту ленту по ссылке https://<имя>.github.io/<репозиторий>/
Публикация сохраняет остальные файлы и историю репозитория; параллельные изменения не перезаписываются.
Файлы, которые не изменились с прошлой публикации, повторно не загружаются.

Ключ доступа хранится только в локальной базе (data/hrd.sqlite3) и никуда, кроме GitHub, не отправляется.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import subprocess
import tempfile
import time

from .store import Store, now_iso

API = "https://api.github.com"
KEY = "publish"


class PublishError(Exception):
    pass


def get_config(store: Store) -> dict:
    return store.get_setting(KEY, {}) or {}


def public_config(store: Store) -> dict:
    """Настройки без ключа — для показа в интерфейсе."""
    cfg = dict(get_config(store))
    tok = cfg.pop("token", "")
    cfg["token_set"] = bool(tok)
    cfg["token_hint"] = ("…" + tok[-4:]) if tok else ""
    return cfg


def live_base(store: Store) -> str:
    """Адрес сайта со свежими данными (после первой успешной публикации)."""
    cfg = get_config(store)
    return cfg.get("pages_url", "") if cfg.get("enabled") and cfg.get("last_ok") else ""


def live_url(store: Store) -> str:
    cfg = get_config(store)
    return cfg.get("bundle_url", "") if cfg.get("enabled") and cfg.get("last_ok") else ""


def save_config(store: Store, repo: str | None = None, token: str | None = None, enabled: bool | None = None) -> dict:
    cfg = get_config(store)
    if repo is not None:
        repo = repo.strip().removeprefix("https://github.com/").strip("/")
        if repo and not re.fullmatch(r"[A-Za-z0-9-]+/[A-Za-z0-9._-]+", repo):
            raise PublishError("Репозиторий указывается как имя-пользователя/название, например anna-hr/hr-digest")
        if repo != cfg.get("repo"):
            cfg.update(repo=repo, last_ok=None, pages_url=None, bundle_url=None)
        cfg["repo"] = repo
    if token is not None and token.strip():
        cfg["token"] = token.strip()
    if enabled is not None:
        cfg["enabled"] = bool(enabled)
    store.set_setting(KEY, cfg)
    return cfg


def _gh(token: str, method: str, path: str, body: dict | None = None, timeout: int = 120) -> tuple[int, dict | list | None]:
    """Запрос к GitHub API. Ключ передаётся через stdin, а не в командной строке."""
    url = path if path.startswith("http") else API + path
    conf = (f'header = "Authorization: Bearer {token}"\n'
            'header = "Accept: application/vnd.github+json"\n'
            'header = "X-GitHub-Api-Version: 2022-11-28"\n'
            'header = "User-Agent: hr-digest"\n')
    tmp = None
    cmd = ["curl", "-s", "-m", str(timeout), "-X", method, "-K", "-", "-w", "\n__HTTP__%{http_code}"]
    if body is not None:
        tmp = tempfile.NamedTemporaryFile("w", suffix=".json", delete=False, encoding="utf-8")
        json.dump(body, tmp)
        tmp.close()
        cmd += ["-H", "Content-Type: application/json", "--data-binary", "@" + tmp.name]
    cmd.append(url)
    try:
        r = subprocess.run(cmd, input=conf, capture_output=True, text=True, encoding="utf-8", timeout=timeout + 30)
    finally:
        if tmp:
            os.unlink(tmp.name)
    out = r.stdout
    if "__HTTP__" not in out:
        raise PublishError("GitHub не ответил (нет интернета?)")
    text, code = out.rsplit("\n__HTTP__", 1)
    try:
        data = json.loads(text) if text.strip() else None
    except json.JSONDecodeError:
        data = None
    return int(code or 0), data


def _err(code: int, data, what: str) -> PublishError:
    msg = (data or {}).get("message", "") if isinstance(data, dict) else ""
    hints = {
        0: "GitHub не ответил — нет интернета или связь оборвалась",
        401: "ключ доступа неверный или просрочен",
        403: "у ключа нет нужных прав (нужны Contents и Pages: Read and write)",
        404: "репозиторий не найден или ключ не даёт к нему доступа",
    }
    return PublishError(f"{what}: {hints.get(code, msg or f'HTTP {code}')}")


def check(store: Store) -> dict:
    """Проверяет ключ и репозиторий, включает GitHub Pages. Возвращает сведения о репозитории."""
    cfg = get_config(store)
    if not cfg.get("repo") or not cfg.get("token"):
        raise PublishError("Укажите репозиторий и ключ доступа")
    code, repo = _gh(cfg["token"], "GET", f"/repos/{cfg['repo']}")
    if code != 200:
        raise _err(code, repo, "Репозиторий")
    if repo.get("private"):
        raise PublishError("Репозиторий закрытый (private). Бесплатный GitHub Pages работает только для публичных — сделайте его Public")
    perms = repo.get("permissions") or {}
    if perms and not perms.get("push"):
        raise PublishError("Ключ не даёт права записи в репозиторий (нужно Contents: Read and write)")
    return {"default_branch": repo.get("default_branch") or "main", "owner": repo["owner"]["login"], "name": repo["name"],
            "empty": repo.get("size", 0) == 0}


def _ensure_pages(token: str, repo: str, branch: str) -> str:
    code, pages = _gh(token, "GET", f"/repos/{repo}/pages")
    if code == 404:
        code, pages = _gh(token, "POST", f"/repos/{repo}/pages", {"source": {"branch": branch, "path": "/"}})
        if code in (401, 403, 404, 422):
            raise PublishError(
                "Файлы выложены, но GitHub Pages ещё не включён. Включите его один раз вручную: "
                f"https://github.com/{repo}/settings/pages → Source: «Deploy from a branch», Branch: {branch}, / (root) → Save. "
                "Через 1–2 минуты нажмите «Опубликовать сейчас» ещё раз")
        if code not in (201, 409):
            raise _err(code, pages, "Не удалось включить GitHub Pages")
        if code == 409:
            code, pages = _gh(token, "GET", f"/repos/{repo}/pages")
    elif code != 200:
        raise _err(code, pages, "GitHub Pages")
    url = (pages or {}).get("html_url") or ""
    if not url:
        owner, name = repo.split("/")
        url = f"https://{owner.lower()}.github.io/{name}/"
    return url if url.endswith("/") else url + "/"


def publish(store: Store, files: dict[str, bytes], message: str = "Обновление HR-дайджеста") -> dict:
    """Обновляет только переданные файлы, сохраняя код, расписания и историю."""
    cfg = get_config(store)
    token, repo = cfg.get("token"), cfg.get("repo")
    t0 = time.time()
    info = check(store)
    branch = info["default_branch"]
    code, marker = _gh(token, "GET", f"/repos/{repo}/contents/.hr-cloud.json?ref={branch}")
    if code == 200:
        raise PublishError("Публикацией управляет GitHub Actions. Локальная публикация отключена, чтобы не перезаписать облачную ленту.")
    if code != 404:
        raise _err(code, marker, "Проверка режима публикации")
    if info["empty"]:  # в пустом репозитории Git Data API не работает — создаём первый файл обычным способом
        code, data = _gh(token, "PUT", f"/repos/{repo}/contents/README.md",
                         {"message": "init", "content": base64.b64encode(b"HR digest\n").decode(), "branch": branch})
        if code not in (200, 201):
            raise _err(code, data, "Первичная инициализация репозитория")
    code, head = _gh(token, "GET", f"/repos/{repo}/git/ref/heads/{branch}")
    if code != 200:
        raise _err(code, head, "Чтение текущей версии")
    parent_sha = head["object"]["sha"]
    code, parent = _gh(token, "GET", f"/repos/{repo}/git/commits/{parent_sha}")
    if code != 200:
        raise _err(code, parent, "Чтение дерева текущей версии")
    base_tree = parent["tree"]["sha"]
    # что уже лежит в репозитории: такие же файлы берём оттуда, а не загружаем заново
    code, cur = _gh(token, "GET", f"/repos/{repo}/git/trees/{base_tree}")
    have = {t["sha"] for t in cur.get("tree", []) if t.get("type") == "blob"} if code == 200 and isinstance(cur, dict) else set()
    tree, uploaded = [], 0
    for path, content in files.items():
        sha = hashlib.sha1(b"blob %d\0" % len(content) + content).hexdigest()  # так git считает отпечаток файла
        if sha in have:
            tree.append({"path": path, "mode": "100644", "type": "blob", "sha": sha})
            continue
        uploaded += len(content)
        # большой файл на медленном интернете (мобильный + VPN) может грузиться несколько минут
        # и иногда обрываться — тогда пробуем ещё раз
        for attempt in range(3):
            try:
                code, blob = _gh(token, "POST", f"/repos/{repo}/git/blobs",
                                 {"content": base64.b64encode(content).decode("ascii"), "encoding": "base64"}, timeout=900)
            except PublishError:
                code, blob = 0, None
            if code == 201 or code in (401, 403, 404):
                break
            time.sleep(5 * (attempt + 1))
        if code != 201:
            raise _err(code, blob, f"Загрузка {path}")
        tree.append({"path": path, "mode": "100644", "type": "blob", "sha": blob["sha"]})
    code, tr = _gh(token, "POST", f"/repos/{repo}/git/trees", {"base_tree": base_tree, "tree": tree})
    if code != 201:
        raise _err(code, tr, "Создание дерева файлов")
    code, commit = _gh(token, "POST", f"/repos/{repo}/git/commits", {"message": message, "tree": tr["sha"], "parents": [parent_sha]})
    if code != 201:
        raise _err(code, commit, "Создание коммита")
    code, ref = _gh(token, "PATCH", f"/repos/{repo}/git/refs/heads/{branch}", {"sha": commit["sha"], "force": False})
    if code in (409, 422):
        raise PublishError("Репозиторий обновился параллельно. Изменения сохранены; повторите публикацию.")
    if code not in (200, 201):
        raise _err(code, ref, "Обновление ветки")
    pages_url = _ensure_pages(token, repo, branch)
    status = {
        "last_ok": now_iso(), "last_error": None, "pages_url": pages_url, "bundle_url": None,
        "size": sum(len(v) for v in files.values()), "uploaded": uploaded,
        "commit": commit["sha"][:10], "took_s": round(time.time() - t0, 1),
    }
    cfg.update(status)
    store.set_setting(KEY, cfg)
    return status


def record_error(store: Store, err: str) -> None:
    cfg = get_config(store)
    cfg.update(last_error=err, last_error_at=now_iso())
    store.set_setting(KEY, cfg)
