#!/usr/bin/env python3
"""
HR-дайджест: сбор без запуска сервера (из терминала или по расписанию системы).

  python3 collect.py                 — запустить все активные профили и собрать index.html
  python3 collect.py --profile NAME  — только профили, в названии которых есть NAME
  python3 collect.py --export        — только пересобрать index.html из базы

Задачи, логи и решения пишутся в ту же базу, что использует сервер,
поэтому всё видно во вкладке «Сбор».
"""

from __future__ import annotations

import sys
import time

from hrd import engine
from hrd.store import Store


def main() -> None:
    store = Store()
    import server  # noqa: E402 — переиспользуем экспорт и импорт старых данных

    server.import_legacy()
    if "--export" not in sys.argv:
        name = sys.argv[sys.argv.index("--profile") + 1].lower() if "--profile" in sys.argv else ""
        profiles = [p for p in store.q("SELECT * FROM profiles WHERE active=1 ORDER BY created_at")
                    if name in p["name"].lower()]
        if not profiles:
            sys.exit("Нет активных профилей" + (f" с «{name}» в названии" if name else ""))
        for p in profiles:
            t0 = time.time()
            print(f"▶ {p['name']} ({len(p['source_ids'])} источников)…", flush=True)
            job = store.create_job("collect", p, {}, trigger="cli")
            engine.execute(store, job)
            j = store.get_job(job["id"])
            f = j["funnel"] or {}
            status = {"completed": "готово", "failed": "ошибка", "cancelled": "отменено"}.get(j["status"], j["status"])
            print(f"  {status} за {time.time() - t0:.0f} с: найдено {f.get('found', 0)}, по темам {f.get('relevant', 0)}, "
                  f"дубликатов {f.get('duplicates', 0)}, сохранено {f.get('saved', 0)}"
                  + (f" — {j['error_message']}" if j.get("error_message") else ""))
    html = server.export_snapshot()
    (server.ROOT / "index.html").write_text(html, encoding="utf-8")
    n = store.one("SELECT COUNT(*) AS n FROM articles WHERE hidden=0")["n"]
    print(f"Страница для отправки: {server.ROOT / 'index.html'} ({n} материалов в базе)")


if __name__ == "__main__":
    main()
