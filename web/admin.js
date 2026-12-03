/* HR-дайджест · вкладка «Сбор»: Dashboard, Профили, Настройка разметки, Задачи, Логи */
"use strict";

const app = document.getElementById("app");
let CATS = {};          // id -> {name,color,icon}
let MIN_FEED = 10;      // порог качества ленты, %
let SOURCES = [];       // каталог источников
let pollTimer = null;   // автообновление текущей страницы
// Файл для просмотра: данные встроены в страницу, сервера нет, изменения недоступны
let SNAP = window.HRD_SNAPSHOT || null;

// В файле для просмотра данные хранит оболочка файла и передаёт их при открытии «Сбора»
function waitSnapshot() {
  if (SNAP || !window.HRD_SNAPSHOT_WAIT) return Promise.resolve();
  return new Promise((resolve) => {
    addEventListener("message", (e) => {
      if (e.source === window.parent && e.data && e.data.hrd === "data") { SNAP = e.data.snapshot; resolve(); }
    });
    window.parent.postMessage({ hrd: "need-data" }, "*");
  });
}

/* ---------------------------------------------------------------- утилиты */
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const $ = (sel, root = document) => root.querySelector(sel);
const $$ = (sel, root = document) => [...root.querySelectorAll(sel)];
const fmtN = (n) => (n ?? 0).toLocaleString("ru-RU");
const pct = (a, b) => b ? Math.round(100 * a / b) : 0;

async function api(method, path, body) {
  if (SNAP) return snapApi(method, path);
  const r = await fetch(path, { method, headers: body ? { "Content-Type": "application/json" } : {}, body: body ? JSON.stringify(body) : undefined });
  let data = null;
  try { data = await r.json(); } catch (_) { /* пустой ответ */ }
  if (!r.ok) throw new Error((data && data.error) || `Ошибка ${r.status}`);
  return data;
}
/* ------------------------------------------- режим «файл для просмотра» */
const RO_MSG = "Это файл для просмотра: запуск сбора и правки доступны только в рабочей версии дайджеста.";

// Журнал решений — самая большая часть данных; оболочка файла передаёт его отдельно, по запросу
let DEC_PROMISE = null;
function snapDecisionsAll() {
  if (SNAP.decisions) return Promise.resolve(SNAP.decisions);
  if (!DEC_PROMISE) {
    DEC_PROMISE = new Promise((resolve) => {
      addEventListener("message", function onDec(e) {
        if (e.source === window.parent && e.data && e.data.hrd === "decisions") {
          removeEventListener("message", onDec);
          SNAP.decisions = e.data.decisions || [];
          resolve(SNAP.decisions);
        }
      });
      window.parent.postMessage({ hrd: "need-decisions" }, "*");
    });
  }
  return DEC_PROMISE;
}

async function snapDecisions(q) {
  const lc = (x) => String(x ?? "").toLowerCase();
  const term = lc(q.get("q") || "");
  return (await snapDecisionsAll()).filter(d => {
    for (const k of ["job_id", "decision", "source", "category", "kind"]) {
      const v = q.get(k === "job_id" ? "job_id" : k);
      if (v && d[k] !== v) return false;
    }
    const rv = q.get("reviewed");
    if (rv === "none" ? d.reviewed : (rv && d.reviewed !== rv)) return false;
    if (term && !(lc(d.title).includes(term) || lc(d.reason).includes(term) || lc(d.summary).includes(term))) return false;
    return true;
  });
}

function snapPage(list, q, def) {
  const limit = +(q.get("limit") || def), offset = +(q.get("offset") || 0);
  return { total: list.length, items: list.slice(offset, offset + limit) };
}

async function snapApi(method, path) {
  if (method !== "GET") throw new Error(RO_MSG);
  const [p, qs] = path.split("?");
  const q = new URLSearchParams(qs || "");
  const copy = (x) => JSON.parse(JSON.stringify(x));
  let m;
  if (p === "/api/queue") return { workers: 1, pending: 0, running: 0 };
  if (p === "/api/dashboard") return copy(SNAP.dashboard);
  if (p === "/api/labeling") return copy(SNAP.labeling);
  if (p === "/api/sources") return copy(SNAP.sources);
  if (p === "/api/profiles") return copy(SNAP.profiles);
  if ((m = p.match(/^\/api\/profiles\/([\w-]+)$/))) {
    const pr = SNAP.profiles.find(x => x.id === m[1]);
    if (!pr) throw new Error("Профиль не найден");
    return copy({ ...pr, jobs: SNAP.jobs.filter(j => j.profile_id === pr.id).slice(0, 10) });
  }
  if (p === "/api/jobs") {
    const list = SNAP.jobs.filter(j => ["status", "kind"].every(k => !q.get(k) || j[k] === q.get(k)) && (!q.get("profile") || j.profile_id === q.get("profile")));
    return copy(snapPage(list, q, 20));
  }
  if ((m = p.match(/^\/api\/jobs\/([\w-]+)$/))) {
    const j = SNAP.jobs.find(x => x.id === m[1]);
    if (!j) throw new Error("Задача не найдена");
    const counts = {}, logCounts = {};
    (await snapDecisionsAll()).forEach(d => { if (d.job_id === j.id) counts[d.decision] = (counts[d.decision] || 0) + 1; });
    SNAP.logs.forEach(l => { if (l.job_id === j.id) logCounts[l.level] = (logCounts[l.level] || 0) + 1; });
    return copy({ ...j, counts, log_counts: logCounts });
  }
  if (p === "/api/logs") {
    const term = (q.get("q") || "").toLowerCase();
    const list = SNAP.logs.filter(l => ["job_id", "level", "stage"].every(k => !q.get(k) || l[k] === q.get(k)) &&
      (!term || (l.message || "").toLowerCase().includes(term) || (l.source || "").toLowerCase().includes(term)));
    return copy(snapPage(list, q, 100));
  }
  if (p === "/api/decisions") {
    const list = await snapDecisions(q);
    const dec = {}, src = {};
    list.forEach(d => { dec[d.decision] = (dec[d.decision] || 0) + 1; src[d.source] = (src[d.source] || 0) + 1; });
    const source = Object.entries(src).sort((a, b) => b[1] - a[1]).slice(0, 80).map(([k, n]) => ({ k, n }));
    return copy({ ...snapPage(list, q, 50), facets: { decision: dec, source } });
  }
  if ((m = p.match(/^\/api\/decisions\/(\d+)$/))) {
    const d = (await snapDecisionsAll()).find(x => String(x.id) === m[1]);
    if (!d) throw new Error("Запись не найдена");
    return copy(d);
  }
  throw new Error("Недоступно в файле для просмотра");
}

async function snapCsv(q) {
  const rows = await snapDecisions(q);
  const cell = (v) => `"${String(v ?? "").replace(/"/g, '""')}"`;
  const head = ["Время", "Задача", "Решение", "Причина", "Источник", "Заголовок", "Ссылка", "Тема", "Тип", "Релевантность", "Сработавшие слова", "Проверка"];
  const lines = [head.map(cell).join(";")].concat(rows.map(r => [r.ts, r.job_id, r.decision, r.reason, r.source, r.title, r.url,
    r.category, r.kind, r.relevance, JSON.stringify(r.matched || {}), r.reviewed || ""].map(cell).join(";")));
  const a = document.createElement("a");
  a.href = URL.createObjectURL(new Blob(["\ufeff" + lines.join("\r\n")], { type: "text/csv;charset=utf-8" }));
  a.download = "hr_digest_decisions.csv";
  document.body.appendChild(a); a.click(); a.remove();
}

const GET = (p) => api("GET", p);
const POST = (p, b = {}) => api("POST", p, b);
const PUT = (p, b) => api("PUT", p, b);
const DEL = (p) => api("DELETE", p);

function toast(msg, err = false) {
  const t = document.createElement("div");
  t.className = "toast" + (err ? " err" : "");
  t.textContent = msg;
  document.body.appendChild(t);
  setTimeout(() => t.remove(), err ? 5000 : 2600);
}

function fmtTime(iso, withYear = false) {
  if (!iso) return "—";
  const d = new Date(iso);
  return d.toLocaleString("ru-RU", { day: "2-digit", month: "2-digit", year: withYear ? "numeric" : undefined, hour: "2-digit", minute: "2-digit" });
}
function fmtDate(iso) { return iso ? new Date(iso).toLocaleDateString("ru-RU", { day: "numeric", month: "short", year: "numeric" }) : "—"; }
function ago(iso) {
  if (!iso) return "—";
  const s = (Date.now() - new Date(iso)) / 1000;
  if (s < 60) return "только что";
  if (s < 3600) return `${Math.floor(s / 60)} мин назад`;
  if (s < 86400) return `${Math.floor(s / 3600)} ч назад`;
  return fmtTime(iso);
}
function inTime(iso) {
  if (!iso) return "—";
  const s = (new Date(iso) - Date.now()) / 1000;
  if (s <= 60) return "скоро";
  if (s < 3600) return `через ${Math.round(s / 60)} мин`;
  if (s < 86400) return `через ${Math.round(s / 3600)} ч`;
  return fmtTime(iso);
}
function dur(a, b) {
  if (!a) return "—";
  const s = Math.max(0, ((b ? new Date(b) : new Date()) - new Date(a)) / 1000);
  if (s < 60) return `${Math.round(s)} с`;
  if (s < 3600) return `${Math.floor(s / 60)} мин ${Math.round(s % 60)} с`;
  return `${Math.floor(s / 3600)} ч ${Math.round((s % 3600) / 60)} мин`;
}

const STATUS = {
  pending: ["В очереди", "info"], running: ["Выполняется", "warn"], completed: ["Завершено", "ok"],
  failed: ["Ошибка", "err"], cancelled: ["Отменено", ""],
};
const statusChip = (s) => `<span class="chip ${STATUS[s]?.[1] || ""}">${s === "running" ? "⏳ " : ""}${STATUS[s]?.[0] || s}</span>`;

const STAGES = [["fetch", "Загрузка"], ["filter", "Фильтрация и разметка"], ["dedupe", "Дедупликация"], ["enrich", "Текст статей"], ["save", "Сохранение"], ["translate", "Перевод анонсов"]];
const STAGE_LABEL = { queued: "В очереди", start: "Старт", fetch: "Загрузка", filter: "Фильтрация", dedupe: "Дедупликация", enrich: "Текст статей", save: "Сохранение", translate: "Перевод анонсов", done: "Завершено", relabel: "Переразметка", error: "Ошибка" };

const SCHEDULE = {
  manual: ["Ручной запуск", "Запускать вручную"], "1h": ["Каждый час", "24 раза в сутки"], "6h": ["Каждые 6 часов", "4 раза в сутки"],
  "12h": ["Каждые 12 часов", "2 раза в сутки"], "24h": ["Раз в сутки", "Ежедневно"], "48h": ["Каждые 2 дня", "Через день"], "168h": ["Раз в неделю", "Еженедельно"],
};
const KIND = { practice: "Практика", analytics: "Аналитика", news: "Новость" };
const TRIGGER = { schedule: "По расписанию", wake: "При включении компьютера", manual: "Вручную", cli: "Из терминала" };
const DECISION = {
  saved: ["Сохранён", "ok"], duplicate: ["Дубликат", "info"], rejected: ["Отклонён", "err"],
  relabeled: ["Переразмечен", "warn"], unchanged: ["Без изменений", ""], summarized: ["Описание обновлено", "prim"],
};
const decChip = (d) => `<span class="chip ${DECISION[d]?.[1] || ""}">${DECISION[d]?.[0] || d}</span>`;
const catName = (c) => CATS[c]?.name || c || "—";
const catChip = (c) => c ? `<span class="chip" style="background:color-mix(in srgb, ${CATS[c]?.color || "#888"} 16%, transparent);color:${CATS[c]?.color || "inherit"}">${esc(CATS[c]?.icon || "")} ${esc(catName(c))}</span>` : "";
const initials = (name) => (name || "?").replace(/[^\p{L}\p{N} ]/gu, "").split(/\s+/).filter(Boolean).slice(0, 2).map(w => w[0]).join("").toUpperCase() || "?";
const srcTypeIcon = (t) => ({ search: "🔍", telegram: "✈️" }[t] || "📡");
const SRC_TYPE = { rss: "RSS", search: "Поиск Bing", telegram: "Telegram" };

const funnelOf = (j) => j.funnel || {};

/* ------------------------------------------------------------- роутер */
const ROUTES = [
  [/^\/?$/, "dashboard", pageDashboard],
  [/^\/profiles$/, "profiles", pageProfiles],
  [/^\/profiles\/new$/, "profiles", () => pageProfileEdit(null)],
  [/^\/profiles\/([\w-]+)$/, "profiles", (m) => pageProfileEdit(m[1])],
  [/^\/labeling$/, "labeling", pageLabeling],
  [/^\/jobs$/, "jobs", pageJobs],
  [/^\/jobs\/new$/, "jobs", pageJobNew],
  [/^\/jobs\/([\w-]+)$/, "jobs", (m) => pageJob(m[1])],
  [/^\/logs$/, "logs", pageLogs],
  [/^\/publish$/, "publish", pagePublish],
];

function parseHash() {
  const h = location.hash.replace(/^#/, "") || "/";
  const [path, qs] = h.split("?");
  return { path, params: new URLSearchParams(qs || "") };
}

async function router() {
  clearInterval(pollTimer);
  pollTimer = null;
  const { path } = parseHash();
  for (const [rx, tab, fn] of ROUTES) {
    const m = path.match(rx);
    if (m) {
      $$("#tabs a").forEach(a => a.classList.toggle("active", a.dataset.tab === tab));
      if (SNAP && /\/new$/.test(path)) {
        app.innerHTML = `<div class="card card-b"><b>Недоступно в файле для просмотра.</b><p class="muted">${RO_MSG}</p></div>`;
        return;
      }
      app.innerHTML = `<div class="empty">Загрузка…</div>`;
      try {
        await fn(m);
        if (SNAP && (/^\/profiles\/./.test(path) || path === "/labeling")) {
          $$("input, select, textarea", app).forEach(el => { el.disabled = true; });
        }
      } catch (e) { app.innerHTML = `<div class="card card-b"><b>Не удалось загрузить страницу.</b><p class="muted">${esc(e.message)}</p></div>`; }
      window.scrollTo(0, 0);
      return;
    }
  }
  app.innerHTML = `<div class="empty">Страница не найдена. <a href="#/">На Dashboard</a></div>`;
}
window.addEventListener("hashchange", router);

function setHashParams(params) {
  const { path } = parseHash();
  const qs = new URLSearchParams(params).toString();
  history.replaceState(null, "", `#${path}${qs ? "?" + qs : ""}`);
}

async function refreshQueue() {
  try {
    const q = await GET("/api/queue");
    const busy = q.running > 0;
    $("#queue").innerHTML = `<span class="pulse ${busy ? "busy" : ""}"></span>${q.workers} воркер · ${busy ? "выполняется задача · " : ""}${q.pending} в очереди`;
  } catch (_) {
    $("#queue").innerHTML = `<span class="pulse" style="background:var(--err)"></span>сервер недоступен`;
  }
}

async function loadMeta() {
  const [lab, sources] = await Promise.all([GET("/api/labeling"), GET("/api/sources")]);
  CATS = Object.fromEntries(lab.settings.categories.map(c => [c.id, c]));
  MIN_FEED = +lab.settings.min_relevance_feed || 0;
  SOURCES = sources;
}

/* ============================================================ DASHBOARD */
async function pageDashboard() {
  const render = async () => {
    const d = await GET("/api/dashboard");
    const f = d.funnel_24h || {};
    const db = d.db || {};
    const maxDay = Math.max(1, ...d.daily.map(x => x.found));
    app.innerHTML = `
    <div class="hero">
      <h2>Pipeline обработки</h2>
      <p>Мониторинг и управление сбором материалов · за последние 24 часа (${d.jobs_24h} ${plural(d.jobs_24h, ["задача", "задачи", "задач"])})</p>
      <div class="kpis">
        ${kpi("Найдено", f.found, "за 24 часа")}
        ${kpi("По темам", f.relevant, `${pct(f.relevant, f.found)}% от найденного`)}
        ${kpi("Дубликаты", f.duplicates, `${pct(f.duplicates, f.relevant)}% от релевантных`)}
        ${kpi("Сохранено новых", f.saved, `${pct(f.saved, f.relevant)}% от релевантных`)}
        ${kpi("Отклонено", (f.rejected || 0) + (f.too_old || 0), "см. журнал решений")}
      </div>
    </div>

    <div class="card" style="margin-top:18px">${d.active_jobs.length ? `
      <div class="card-h"><h3>Активные задачи</h3></div>
      <div class="card-b stack">${d.active_jobs.map(activeJobRow).join("")}</div>` :
      `<div class="empty">Нет активных задач${SNAP ? "" : ` · <a href="#/jobs/new">запустить сбор</a>`}</div>`}
    </div>

    <div class="grid g3" style="margin-top:18px">
      <div class="card">
        <div class="card-h"><h3>Профили сбора</h3><a href="#/profiles/new" class="small">＋ Добавить</a></div>
        <div class="card-b">${d.profiles.map(p => `
          <div class="list-row">
            <span class="dot" style="background:${p.active ? "var(--ok)" : "var(--text-3)"}"></span>
            <div class="grow">
              <a href="#/profiles/${p.id}" style="color:var(--text);font-weight:600">${esc(p.name)}</a>
              <div class="small muted">${srcTypeIcon(p.type)} ${p.source_ids.length} ${plural(p.source_ids.length, ["источник", "источника", "источников"])} · ${SCHEDULE[p.schedule][0].toLowerCase()}${p.last_job ? ` · ${STATUS[p.last_job.status]?.[0].toLowerCase()} ${ago(p.last_job.created_at)}` : ""}</div>
            </div>
            <button class="btn sm" data-run="${p.id}">▶ Запустить</button>
          </div>`).join("") || `<div class="empty">Профилей нет</div>`}
        </div>
      </div>
      <div class="card">
        <div class="card-h"><h3>Эффективность источников</h3><span class="small muted">сохранено / найдено</span></div>
        <div class="card-b" style="max-height:360px;overflow:auto">${d.sources_efficiency.map(s => `
          <div style="margin-bottom:12px">
            <div class="row between small"><span class="row" style="gap:8px"><span class="tag">${esc(initials(s.name))}</span><span class="ellipsis" style="max-width:190px">${esc(s.name)}</span>${s.errors ? `<span class="chip err" title="Ошибок загрузки">${s.errors}</span>` : ""}</span><b class="num">${pct(s.saved, s.found)}%</b></div>
            <div class="bar" style="margin-top:5px"><i style="width:${pct(s.saved, s.found)}%"></i></div>
            <div class="small muted num">${fmtN(s.saved)} / ${fmtN(s.found)} · по темам ${fmtN(s.relevant)}</div>
          </div>`).join("") || `<div class="empty">Появится после первых задач</div>`}
        </div>
      </div>
      <div class="card">
        <div class="card-h"><h3>Последние задачи</h3><a href="#/jobs" class="small">Все →</a></div>
        <div class="card-b">${d.recent_jobs.map(j => `
          <a class="list-row" href="#/jobs/${j.id}" style="color:inherit;text-decoration:none">
            <div class="grow">
              <div style="font-weight:600" class="ellipsis">${esc(j.profile_name)}</div>
              <div class="small muted">${jobSummary(j)}</div>
            </div>
            <div class="right">${statusChip(j.status)}<div class="small muted">${fmtTime(j.created_at)}</div></div>
          </a>`).join("") || `<div class="empty">Задач ещё не было</div>`}
        </div>
      </div>
    </div>

    <div class="grid g2" style="margin-top:18px">
      <div class="card">
        <div class="card-h"><h3>📚 База данных (всего)</h3><a href="#/logs?tab=decisions" class="small">Журнал решений →</a></div>
        <div class="card-b">
          <div class="grid g3" style="gap:10px">
            ${miniStat("Материалов в базе", db.total)}
            ${miniStat("✓ В ленте", db.in_feed, pct(db.in_feed, db.total) + "%")}
            ${miniStat("↓ Ниже порога", db.below, pct(db.below, db.total) + "%")}
            ${miniStat("✋ Ручные правки", db.manual)}
            ${miniStat("🙈 Скрыто", db.hidden)}
            ${miniStat("⟳ Нужна переразметка", db.outdated, `<a href="#/labeling">открыть</a>`)}
            ${miniStat("🌐 Без перевода", db.untranslated, db.untranslated ? `<a href="#" data-translate>перевести</a>` : "все зарубежные переведены")}
          </div>
          <div style="margin-top:16px" class="stack">
            ${Object.entries(d.by_category).sort((a, b) => b[1] - a[1]).map(([c, n]) => `
              <div class="scorebar"><span class="ellipsis">${esc(CATS[c]?.icon || "")} ${esc(catName(c))}</span><div class="bar"><i style="width:${pct(n, db.total)}%;background:${CATS[c]?.color || "var(--primary)"}"></i></div><span class="num right">${n}</span></div>`).join("")}
          </div>
          <div class="row small muted" style="margin-top:14px">
            <span>Практики: <b>${fmtN(db.practice)}</b></span><span>Аналитика: <b>${fmtN(db.analytics)}</b></span><span>Новости: <b>${fmtN(db.news)}</b></span>
            <span>· Россия: <b>${fmtN(db.ru)}</b></span><span>Мир: <b>${fmtN(db.world)}</b></span>
          </div>
        </div>
      </div>
      <div class="card">
        <div class="card-h"><h3>📈 Эффективность пайплайна (за месяц)</h3></div>
        <div class="card-b">${d.daily.length ? `
          <div class="mini-chart">${d.daily.map(x => `
            <div class="col" title="${x.day}: найдено ${x.found}, по темам ${x.relevant}, сохранено ${x.saved}">
              <i style="height:${100 * (x.found - x.relevant) / maxDay}%;background:var(--surface-3)"></i>
              <i style="height:${100 * (x.relevant - x.saved) / maxDay}%;background:color-mix(in srgb, var(--primary) 40%, transparent)"></i>
              <i style="height:${100 * x.saved / maxDay}%;background:var(--primary)"></i>
            </div>`).join("")}</div>
          <div class="row between small muted"><span>${fmtDate(d.daily[0].day)}</span><span>${fmtDate(d.daily[d.daily.length - 1].day)}</span></div>
          <div class="legend"><span><i class="dot" style="background:var(--surface-3)"></i>Отсеяно</span><span><i class="dot" style="background:color-mix(in srgb, var(--primary) 40%, transparent)"></i>Дубликаты / без описания</span><span><i class="dot" style="background:var(--primary)"></i>Сохранено</span></div>` :
          `<div class="empty">Нет данных за последний месяц</div>`}
        </div>
      </div>
    </div>`;
    $$("[data-run]").forEach(b => b.onclick = () => runProfile(b.dataset.run));
    $$("[data-translate]").forEach(b => b.onclick = async (e) => {
      e.preventDefault();
      const j = await POST("/api/translate/backfill");
      toast("Перевод анонсов запущен"); location.hash = `#/jobs/${j.id}`;
    });
    refreshQueue();
    return d.active_jobs.length > 0;
  };
  const busy = await render();
  pollTimer = setInterval(async () => { if (!document.hidden) await render(); }, busy ? 2500 : 10000);
}
function jobSummary(j) {
  const f = funnelOf(j);
  if (j.kind === "relabel") return `${fmtN(f.total)} проверено → ${fmtN(f.changed)} изменено`;
  if (j.kind === "translate") return `${fmtN(f.translated)} из ${fmtN(f.total)} переведено`;
  if (j.kind === "resummarize") return `${fmtN(f.changed)} из ${fmtN(f.total)} описаний обновлено`;
  return `${fmtN(f.found)} найдено → ${fmtN(f.saved)} сохранено`;
}
const kpi = (l, v, s) => `<div class="kpi"><div class="l">${l}</div><div class="v">${fmtN(v)}</div><div class="s">${s}</div></div>`;
const miniStat = (l, v, s = "") => `<div class="panel"><div class="small muted">${l}</div><div style="font-size:20px;font-weight:700" class="num">${fmtN(v)}</div>${s ? `<div class="small muted">${s}</div>` : ""}</div>`;
function plural(n, f) { n = Math.abs(n || 0); const m10 = n % 10, m100 = n % 100; return f[m10 === 1 && m100 !== 11 ? 0 : m10 >= 2 && m10 <= 4 && (m100 < 10 || m100 >= 20) ? 1 : 2]; }

function activeJobRow(j) {
  const f = funnelOf(j);
  return `<a href="#/jobs/${j.id}" style="color:inherit;text-decoration:none" class="panel">
    <div class="row between"><b>${esc(j.profile_name)}</b>${statusChip(j.status)}</div>
    <div class="row between small muted" style="margin:6px 0"><span>${STAGE_LABEL[j.stage] || j.stage || ""}</span><span class="num">${Math.round(j.progress)}%</span></div>
    <div class="bar thick"><i style="width:${j.progress}%"></i></div>
    ${j.kind === "collect" ? `<div class="small muted" style="margin-top:6px">Найдено ${fmtN(f.found)} · по темам ${fmtN(f.relevant)} · новых ${fmtN(f.new)} · сохранено ${fmtN(f.saved)}</div>` : ""}
  </a>`;
}

async function runProfile(pid) {
  try {
    const j = await POST(`/api/profiles/${pid}/run`);
    toast("Задача поставлена в очередь");
    location.hash = `#/jobs/${j.id}`;
  } catch (e) { toast(e.message, true); }
}

/* ============================================================== ПРОФИЛИ */
async function pageProfiles() {
  const profiles = await GET("/api/profiles");
  app.innerHTML = `
  <div class="page-head">
    <div><h1>Профили поиска</h1><p>Настройки автоматического сбора материалов: источники, фильтры и расписание</p></div>
    <a class="btn primary" href="#/profiles/new">＋ Создать профиль</a>
  </div>
  <input class="inp" id="pSearch" placeholder="Поиск по названию, описанию или источнику…" style="margin-bottom:16px">
  <div class="grid g3" id="pGrid"></div>`;
  const draw = (q = "") => {
    const list = profiles.filter(p => !q || (p.name + " " + p.description + " " + p.sources.map(s => s.name).join(" ")).toLowerCase().includes(q));
    $("#pGrid").innerHTML = list.map(p => `
      <div class="card pcard">
        <div class="row between" style="align-items:flex-start;flex-wrap:nowrap">
          <div class="row" style="flex-wrap:nowrap;align-items:flex-start"><span class="dot" style="margin-top:7px;background:${p.active ? "var(--ok)" : "var(--text-3)"}"></span><b>${esc(p.name)}</b></div>
          <span class="chip ${p.active ? "ok" : ""}">${p.active ? "Активен" : "Неактивен"}</span>
        </div>
        <div class="desc">${esc(p.description || "Без описания")}</div>
        <div>
          <div class="row between small muted" style="margin-bottom:6px"><span>Источники</span><span class="chip prim">${srcTypeIcon(p.type)} ${SRC_TYPE[p.type] || p.type}</span></div>
          <div class="initials">${p.sources.slice(0, 14).map(s => `<span title="${esc(s.name)}">${esc(initials(s.name))}</span>`).join("")}${p.sources.length > 14 ? `<span>+${p.sources.length - 14}</span>` : ""}</div>
        </div>
        <div class="row between small muted">
          <span>🕒 ${SCHEDULE[p.schedule][0]}</span><span>${p.source_ids.length} ${plural(p.source_ids.length, ["источник", "источника", "источников"])}</span>
        </div>
        <div class="small muted">${p.schedule !== "manual" && p.active ? `Следующий запуск: <b>${inTime(p.next_run_at)}</b> (${fmtTime(p.next_run_at)})` :
          (p.last_job ? `Последний запуск: ${ago(p.last_job.created_at)} · ${STATUS[p.last_job.status]?.[0]}` : "Ещё не запускался")}</div>
        <div class="foot">
          <div class="row" style="gap:4px">
            <a class="btn ghost sm" href="#/profiles/${p.id}" title="Редактировать">✎</a>
            <button class="btn ghost sm" data-dup="${p.id}" title="Дублировать">⧉</button>
            <button class="btn ghost sm danger" data-del="${p.id}" title="Удалить">🗑</button>
          </div>
          <div class="row" style="gap:6px">
            <a class="btn sm" href="#/jobs?profile=${p.id}">Детализация</a>
            <button class="btn primary sm" data-run="${p.id}">▶ Запустить</button>
          </div>
        </div>
      </div>`).join("") || `<div class="empty">Ничего не найдено</div>`;
    $$("[data-run]").forEach(b => b.onclick = () => runProfile(b.dataset.run));
    $$("[data-dup]").forEach(b => b.onclick = async () => { await POST(`/api/profiles/${b.dataset.dup}/duplicate`); toast("Профиль скопирован"); pageProfiles(); });
    $$("[data-del]").forEach(b => b.onclick = async () => {
      const p = profiles.find(x => x.id === b.dataset.del);
      if (!confirm(`Удалить профиль «${p.name}»? История задач сохранится.`)) return;
      await DEL(`/api/profiles/${p.id}`); toast("Профиль удалён"); pageProfiles();
    });
  };
  draw();
  $("#pSearch").oninput = (e) => draw(e.target.value.trim().toLowerCase());
}

/* --------------------------------------------- выбор источников (каталог) */
function sourcePicker(container, { type, selected, onChange }) {
  const st = { q: "", group: "", sel: new Set(selected) };
  const draw = () => {
    const list = SOURCES.filter(s => s.type === type);
    const selIn = (g) => list.filter(s => s.group_name === g && st.sel.has(s.id)).length;
    const groups = [...new Set(list.map(s => s.group_name))].sort((a, b) => selIn(b) - selIn(a));
    const visible = list.filter(s => (!st.group || s.group_name === st.group) &&
      (!st.q || (s.name + " " + (s.url || "") + " " + (s.query || "") + " " + catName(s.topic)).toLowerCase().includes(st.q)));
    const byGroup = groups.map(g => [g, visible.filter(s => s.group_name === g)]).filter(([, l]) => l.length);
    container.innerHTML = `
      <div class="filters" style="margin-bottom:10px">
        <input class="inp sm search" data-k="q" placeholder="${type === "search" ? "Поиск по запросам…" : "Поиск по названию или адресу…"}" value="${esc(st.q)}">
        <select class="inp sm" data-k="group"><option value="">Все группы</option>${groups.map(g => `<option ${g === st.group ? "selected" : ""}>${esc(g)}</option>`).join("")}</select>
        <span class="chip prim">Выбрано: ${st.sel.size}</span>
      </div>
      <div class="catalog"><div class="catalog-list">${byGroup.map(([g, l]) => `
        <div class="group-h"><span>${esc(g)} · ${l.length}</span>
          <span class="row" style="gap:6px"><button class="btn ghost sm" data-all="${esc(g)}">Выбрать все</button><button class="btn ghost sm" data-none="${esc(g)}">Снять</button></span></div>
        ${l.map(s => `
          <label class="src-row">
            <input type="checkbox" data-id="${s.id}" ${st.sel.has(s.id) ? "checked" : ""} style="margin-top:3px">
            <div class="grow">
              <div class="row" style="gap:6px"><span class="nm">${esc(s.name)}</span>${s.topic ? catChip(s.topic) : ""}${s.general ? `<span class="chip" title="Берутся только материалы с HR-признаками">общая лента</span>` : ""}${s.custom ? `<span class="chip warn">свой</span>` : ""}${s.lang ? `<span class="tag">${s.lang.toUpperCase()}</span>` : ""}</div>
              <div class="sub">${esc(s.type === "rss" ? s.url : s.type === "telegram" ? s.url.replace("https://t.me/s/", "t.me/") : "Bing News · " + (s.lang === "ru" ? "русский" : "английский"))}</div>
            </div>
            ${s.custom ? `<button class="btn ghost sm danger" data-rm="${s.id}" title="Удалить из каталога">✕</button>` : ""}
          </label>`).join("")}`).join("") || `<div class="empty">Нет источников</div>`}
      </div></div>`;
    $$("[data-k]", container).forEach(el => el.oninput = el.onchange = () => {
      st[el.dataset.k] = el.dataset.k === "q" ? el.value.trim().toLowerCase() : el.value;
      const pos = el.selectionStart; draw();
      const again = $(`[data-k="${el.dataset.k}"]`, container); again.focus(); if (pos != null && again.setSelectionRange) again.setSelectionRange(pos, pos);
    });
    $$("input[data-id]", container).forEach(cb => cb.onchange = () => { const id = +cb.dataset.id; cb.checked ? st.sel.add(id) : st.sel.delete(id); onChange([...st.sel]); draw(); });
    $$("[data-all]", container).forEach(b => b.onclick = (e) => { e.preventDefault(); visible.filter(s => s.group_name === b.dataset.all).forEach(s => st.sel.add(s.id)); onChange([...st.sel]); draw(); });
    $$("[data-none]", container).forEach(b => b.onclick = (e) => { e.preventDefault(); list.filter(s => s.group_name === b.dataset.none).forEach(s => st.sel.delete(s.id)); onChange([...st.sel]); draw(); });
    $$("[data-rm]", container).forEach(b => b.onclick = async (e) => {
      e.preventDefault();
      if (!confirm("Удалить этот источник из каталога? Он будет убран из всех профилей.")) return;
      await DEL(`/api/sources/${b.dataset.rm}`); st.sel.delete(+b.dataset.rm); SOURCES = await GET("/api/sources"); onChange([...st.sel]); draw();
    });
  };
  draw();
  return { setType(t) { type = t; st.group = ""; draw(); }, redraw: draw, add(id) { st.sel.add(id); onChange([...st.sel]); draw(); } };
}

function addSourceForm(container, getType, onAdded) {
  const draw = () => {
    const type = getType();
    const topicSelect = `<select class="inp" data-f="topic"><option value="">— определять по словам —</option>${Object.values(CATS).map(c => `<option value="${c.id}">${esc(c.name)}</option>`).join("")}</select>`;
    container.innerHTML = type === "telegram" ? `
      <div class="panel stack">
        <b>Добавить свой Telegram-канал</b>
        <div class="grid g2" style="gap:10px">
          <div><label class="f">Канал</label><input class="inp" data-f="handle" placeholder="@kadrovoedelojournal или https://t.me/kadrovoedelojournal"></div>
          <div><label class="f">Тема по умолчанию</label>${topicSelect}</div>
        </div>
        <div class="hint">Подходят только публичные каналы: у них открывается страница t.me/s/имя_канала. Название подставится из канала. Рекламные посты (erid, «на правах рекламы») отсекаются стоп-словами профиля.</div>
        <div class="row"><button class="btn sm" data-act="test">Проверить</button><button class="btn primary sm" data-act="add">Добавить в каталог</button><span class="small muted" data-out></span></div>
      </div>` : type === "rss" ? `
      <div class="panel stack">
        <b>Добавить свою RSS-ленту</b>
        <div class="grid g2" style="gap:10px">
          <div><label class="f">Адрес RSS</label><input class="inp" data-f="url" placeholder="https://example.com/feed/"></div>
          <div><label class="f">Название</label><input class="inp" data-f="name" placeholder="например, Кадровое дело"></div>
          <div><label class="f">Регион</label><select class="inp" data-f="region"><option value="ru">Россия</option><option value="world">Мир</option></select></div>
          <div><label class="f">Тема по умолчанию</label><select class="inp" data-f="topic"><option value="">— определять по словам —</option>${Object.values(CATS).map(c => `<option value="${c.id}">${esc(c.name)}</option>`).join("")}</select></div>
        </div>
        <label class="row small"><input type="checkbox" data-f="general"> Общая лента (не HR-издание): брать только материалы с HR-признаками</label>
        <div class="row"><button class="btn sm" data-act="test">Проверить</button><button class="btn primary sm" data-act="add">Добавить в каталог</button><span class="small muted" data-out></span></div>
      </div>` : `
      <div class="panel stack">
        <b>Добавить поисковый запрос</b>
        <div class="grid g3" style="gap:10px">
          <div><label class="f">Запрос</label><input class="inp" data-f="query" placeholder='например, "кадровый резерв" кейс'></div>
          <div><label class="f">Язык поиска</label><select class="inp" data-f="lang"><option value="ru">Русский</option><option value="en">Английский</option></select></div>
          <div><label class="f">Тема запроса</label><select class="inp" data-f="topic">${Object.values(CATS).map(c => `<option value="${c.id}">${esc(c.name)}</option>`).join("")}</select></div>
        </div>
        <div class="hint">Кавычки — точная фраза. Материалы из поиска проходят строгую проверку: нужен HR-признак и сильное ключевое слово.</div>
        <div class="row"><button class="btn sm" data-act="test">Проверить</button><button class="btn primary sm" data-act="add">Добавить в каталог</button><span class="small muted" data-out></span></div>
      </div>`;
    const val = () => Object.fromEntries($$("[data-f]", container).map(el => [el.dataset.f, el.type === "checkbox" ? el.checked : el.value.trim()]));
    $("[data-act=test]", container).onclick = async () => {
      const out = $("[data-out]", container); out.textContent = "Проверяю…";
      try {
        const [r] = await POST("/api/sources/test", { ...val(), type });
        out.innerHTML = r.ok ? `✅ ${r.items} ${type === "telegram" ? "постов на первой странице" : "элементов"}, свежий от ${fmtDate(r.newest)} · «${esc(r.sample[0] || "")}»` : `❌ ${esc(r.error)}`;
      } catch (e) { out.textContent = "❌ " + e.message; }
    };
    $("[data-act=add]", container).onclick = async () => {
      try {
        const s = await POST("/api/sources", { ...val(), type });
        SOURCES = await GET("/api/sources");
        toast("Источник добавлен и выбран");
        onAdded(s.id); draw();
      } catch (e) { toast(e.message, true); }
    };
  };
  draw();
  return { redraw: draw };
}

async function pageProfileEdit(pid) {
  await loadMeta();
  const p = pid ? await GET(`/api/profiles/${pid}`) : {
    name: "", description: "", type: "rss", source_ids: [], exclude_words: [], min_relevance: 10, max_age_days: 180,
    max_per_source: 100, enrich: 1, enrich_limit: 400, schedule: "manual", first_run_at: null, active: 1,
  };
  const st = { ...p, source_ids: [...p.source_ids] };
  const localDT = (iso) => iso ? new Date(new Date(iso).getTime() - new Date().getTimezoneOffset() * 60000).toISOString().slice(0, 16) : "";
  app.innerHTML = `
  <a class="back" href="#/profiles">← Назад к профилям</a>
  <div class="page-head">
    <div><h1>${pid ? "Профиль: " + esc(p.name) : "Создание профиля поиска"}</h1><p>Настройте автоматический сбор материалов для HR-дайджеста</p></div>
    ${pid ? `<div class="row"><button class="btn" id="runNow">▶ Запустить сейчас</button><button class="btn danger" id="delP">🗑 Удалить</button></div>` : ""}
  </div>
  <div class="wizard-nav"><a href="#" data-go="s1">1. Тема</a><a href="#" data-go="s2">2. Подключение</a><a href="#" data-go="s3">3. Фильтры</a><a href="#" data-go="s4">4. Расписание</a></div>
  <div class="stack" style="gap:18px">
    <div class="card card-b section" id="s1">
      <div class="section-title"><span class="num-badge">1</span>Основная информация</div>
      <div class="grid g2">
        <div><label class="f">Название профиля *</label><input class="inp" id="fName" value="${esc(st.name)}" placeholder="например, C&B — зарубежные кейсы"></div>
        <div><label class="f">Описание</label><input class="inp" id="fDesc" value="${esc(st.description || "")}" placeholder="Краткое описание профиля…"></div>
      </div>
      <label class="f" style="margin-top:16px">Тип источника</label>
      <div class="opt-cards" id="fType" style="max-width:780px">
        <div class="opt-card ${st.type === "rss" ? "on" : ""}" data-v="rss"><div class="t">📡 RSS-ленты</div><div class="d">Профильные HR-издания и деловые ленты</div></div>
        <div class="opt-card ${st.type === "search" ? "on" : ""}" data-v="search"><div class="t">🔍 Поиск Bing News</div><div class="d">Тематические запросы на русском и английском</div></div>
        <div class="opt-card ${st.type === "telegram" ? "on" : ""}" data-v="telegram"><div class="t">✈️ Telegram-каналы</div><div class="d">Публичные каналы: ведомства, кадровики, HR-эксперты</div></div>
      </div>
      <div class="hint">Один профиль использует один способ сбора — как в образце.</div>
    </div>

    <div class="card card-b section" id="s2">
      <div class="section-title"><span class="num-badge">2</span>Источники</div>
      <div id="picker"></div>
      <div id="addSrc" style="margin-top:14px"></div>
      <div id="testOut" style="margin-top:14px"></div>
    </div>

    <div class="card card-b section" id="s3">
      <div class="section-title"><span class="num-badge">3</span>Фильтры</div>
      <div class="grid g3">
        <div><label class="f">Мин. релевантность: <span id="relV">${st.min_relevance}</span>%</label><input type="range" min="0" max="100" step="5" id="fRel" value="${st.min_relevance}"><div class="hint">Релевантность = балл темы × 10. Профильные HR-издания проходят с 10%, поиск и общие ленты — от 30%.</div></div>
        <div><label class="f">Глубина (дней)</label><input class="inp" type="number" min="1" max="3650" id="fAge" value="${st.max_age_days}"><div class="hint">Материалы старше не берутся</div></div>
        <div><label class="f">Макс. на источник</label><input class="inp" type="number" min="1" max="500" id="fMax" value="${st.max_per_source}"><div class="hint">Сколько элементов ленты разбирать</div></div>
      </div>
      <div class="grid g2" style="margin-top:16px">
        <div>
          <label class="switch"><input type="checkbox" id="fEnrich" ${st.enrich ? "checked" : ""}><span class="tr"></span><b>Догружать описания со страниц</b></label>
          <div class="hint">Для коротких анонсов открывается страница статьи, чтобы в карточке было 2–3 предложения. Медленнее, но качественнее.</div>
          <label class="f" style="margin-top:10px">Лимит догрузки за задачу</label><input class="inp" type="number" min="0" max="2000" id="fEnrichLim" value="${st.enrich_limit}" style="max-width:160px">
        </div>
        <div><label class="f">Стоп-слова (через запятую или с новой строки)</label><textarea class="inp" id="fExcl" placeholder="вебинар, распродажа, курс">${esc((st.exclude_words || []).join("\n"))}</textarea><div class="hint">Материал с таким словом в заголовке или анонсе будет отклонён (видно в журнале решений).</div></div>
      </div>
    </div>

    <div class="card card-b section" id="s4">
      <div class="section-title"><span class="num-badge">4</span>Расписание</div>
      <label class="switch" style="margin-bottom:14px"><input type="checkbox" id="fActive" ${st.active ? "checked" : ""}><span class="tr"></span><div><b>Активен</b><div class="small muted">Профиль будет запускаться по расписанию</div></div></label>
      <label class="f">Периодичность запуска</label>
      <div class="opt-cards" id="fSched">${Object.entries(SCHEDULE).map(([k, [t, d]]) => `<div class="opt-card ${st.schedule === k ? "on" : ""}" data-v="${k}"><div class="t">${t}</div><div class="d">${d}</div></div>`).join("")}</div>
      <div style="margin-top:14px;max-width:320px"><label class="f">Время первого запуска</label><input class="inp" type="datetime-local" id="fFirst" value="${localDT(st.first_run_at)}"><div class="hint">Если указано — расписание начнётся с этого времени. Если нет — запустится сразу. Работает, пока запущен сервер.</div></div>
      ${pid && st.next_run_at ? `<div class="small muted" style="margin-top:8px">Следующий запуск: <b>${fmtTime(st.next_run_at)}</b></div>` : ""}
    </div>

    ${pid && p.jobs?.length ? `<div class="card"><div class="card-h"><h3>Последние запуски профиля</h3><a class="small" href="#/jobs?profile=${pid}">Все →</a></div><div class="card-b">${p.jobs.map(j => `
      <a class="list-row" href="#/jobs/${j.id}" style="color:inherit;text-decoration:none"><div class="grow">${fmtTime(j.created_at)} · ${(TRIGGER[j.trigger] || "вручную").toLowerCase()}</div><span class="small muted">${fmtN(funnelOf(j).found)} найдено → ${fmtN(funnelOf(j).saved)} сохранено</span>${statusChip(j.status)}</a>`).join("")}</div></div>` : ""}

    <div class="row ro-hide" style="justify-content:flex-end;position:sticky;bottom:0;background:var(--bg);padding:12px 0;border-top:1px solid var(--border)">
      <a class="btn" href="#/profiles">Отмена</a>
      <button class="btn" id="testSrc">Проверить источники</button>
      <button class="btn primary" id="saveP">Сохранить профиль</button>
    </div>
  </div>`;

  const picker = sourcePicker($("#picker"), { type: st.type, selected: st.source_ids, onChange: (ids) => st.source_ids = ids });
  const adder = addSourceForm($("#addSrc"), () => st.type, (id) => picker.add(id));
  $$("#fType .opt-card").forEach(c => c.onclick = () => {
    if (st.type === c.dataset.v) return;
    if (st.source_ids.length && !confirm("Сменить тип источника? Выбранные источники будут сброшены.")) return;
    st.type = c.dataset.v; st.source_ids = [];
    $$("#fType .opt-card").forEach(x => x.classList.toggle("on", x === c));
    const fresh = sourcePicker($("#picker"), { type: st.type, selected: [], onChange: (ids) => st.source_ids = ids });
    Object.assign(picker, fresh); adder.redraw();
  });
  $$("#fSched .opt-card").forEach(c => c.onclick = () => { st.schedule = c.dataset.v; $$("#fSched .opt-card").forEach(x => x.classList.toggle("on", x === c)); });
  $("#fRel").oninput = (e) => $("#relV").textContent = e.target.value;
  $$("[data-go]").forEach(a => a.onclick = (e) => { e.preventDefault(); $("#" + a.dataset.go).scrollIntoView({ behavior: "smooth" }); });

  const collect = () => ({
    name: $("#fName").value.trim(), description: $("#fDesc").value.trim(), type: st.type, source_ids: st.source_ids,
    min_relevance: +$("#fRel").value, max_age_days: +$("#fAge").value, max_per_source: +$("#fMax").value,
    enrich: $("#fEnrich").checked, enrich_limit: +$("#fEnrichLim").value,
    exclude_words: $("#fExcl").value.split(/[,\n]/).map(s => s.trim()).filter(Boolean),
    schedule: st.schedule, active: $("#fActive").checked,
    first_run_at: $("#fFirst").value ? new Date($("#fFirst").value).toISOString() : null,
  });
  $("#saveP").onclick = async () => {
    const body = collect();
    if (!body.name) return toast("Введите название профиля", true);
    if (!body.source_ids.length) return toast("Выберите хотя бы один источник", true);
    try {
      const saved = pid ? await PUT(`/api/profiles/${pid}`, body) : await POST("/api/profiles", body);
      toast("Профиль сохранён");
      location.hash = `#/profiles/${saved.id}`;
      if (pid) pageProfileEdit(pid);
    } catch (e) { toast(e.message, true); }
  };
  $("#testSrc").onclick = async () => {
    if (!st.source_ids.length) return toast("Выберите источники для проверки", true);
    const out = $("#testOut");
    out.innerHTML = `<div class="panel">Проверяю ${st.source_ids.length} ${plural(st.source_ids.length, ["источник", "источника", "источников"])}… Поиск Bing проверяется дольше.</div>`;
    out.scrollIntoView({ behavior: "smooth", block: "center" });
    try {
      const res = await POST("/api/sources/test", { ids: st.source_ids });
      out.innerHTML = `<div class="table-wrap card"><table class="t"><thead><tr><th>Источник</th><th>Статус</th><th class="right">Элементов</th><th>Самый свежий</th><th class="right">Время</th><th>Пример</th></tr></thead><tbody>${res.map(r => `
        <tr><td>${esc(r.name)}</td><td>${r.ok ? `<span class="chip ok">OK</span>` : `<span class="chip err">${esc(r.error)}</span>`}</td><td class="right num">${r.items}</td><td class="nowrap">${r.newest ? fmtDate(r.newest) : "—"}</td><td class="right num">${r.ms} мс</td><td class="small muted">${esc(r.sample[0] || "")}</td></tr>`).join("")}</tbody></table></div>`;
    } catch (e) { out.innerHTML = `<div class="panel">❌ ${esc(e.message)}</div>`; }
  };
  if (pid) {
    $("#runNow").onclick = () => runProfile(pid);
    $("#delP").onclick = async () => { if (!confirm(`Удалить профиль «${p.name}»?`)) return; await DEL(`/api/profiles/${pid}`); toast("Профиль удалён"); location.hash = "#/profiles"; };
  }
}

/* =================================================== НАСТРОЙКА РАЗМЕТКИ */
async function pageLabeling() {
  await loadMeta();
  const { settings, stats } = await GET("/api/labeling");
  const st = JSON.parse(JSON.stringify(settings));
  const lines = (a) => (a || []).join("\n");
  const unlines = (s) => s.split("\n").map(x => x.trim()).filter(Boolean);
  const ver = settings.version || 1;

  app.innerHTML = `
  <div class="page-head"><div><h1>Разметка материалов</h1><p>Темы, ключевые слова и пороги, по которым материалы попадают в ленту. Изменения применяются к новым задачам; для уже скачанного — переразметка внизу.</p></div>
    <span class="chip prim">Версия правил: ${ver}</span></div>
  <div class="grid g4">
    ${statCard("📦", "Всего материалов", stats.total, "var(--primary-soft)")}
    ${statCard("🕘", "Старая разметка (до сервера)", stats.legacy, "var(--warn-soft)")}
    ${statCard("⟳", "Нужно обновить", stats.outdated, "var(--info-soft)")}
    ${statCard("✓", "Актуально", stats.actual, "var(--ok-soft)")}
  </div>

  <div class="card card-b" style="margin-top:18px">
    <div class="row between"><div><h3>Темы (категории)</h3><div class="small muted">Видны в карточках и фильтрах ленты. <b>Сильные признаки</b> дают тему сами по себе (+3 в заголовке, +1 в тексте). <b>Слабые</b> — вполовину и только вместе с сильными. Одна строка — одно слово или регулярное выражение (\\b — граница слова).</div></div>
      <button class="btn sm" id="addCat">＋ Добавить тему</button></div>
    <div class="grid g2" id="cats" style="margin-top:14px"></div>
  </div>

  <div class="grid g2" style="margin-top:18px">
    <div class="card card-b stack">
      <h3>Пороги</h3>
      <div><label class="f">Порог качества ленты: <span id="mrfV">${st.min_relevance_feed}</span>%</label><input type="range" min="0" max="100" step="5" id="mrf" value="${st.min_relevance_feed}"><div class="hint">Материалы ниже порога остаются в базе, но не попадают в ленту.</div></div>
      <div class="grid g2">
        <div><label class="f">Мин. балл · HR-издания</label><input class="inp" type="number" step="0.5" min="0" id="msh" value="${st.min_score_hr}"></div>
        <div><label class="f">Мин. балл · общие ленты и поиск</label><input class="inp" type="number" step="0.5" min="0" id="msg" value="${st.min_score_general}"></div>
      </div>
      <details class="adv"><summary>HR-признаки, практики и аналитика</summary>
        <div class="stack" style="margin-top:10px">
          <div><label class="f">HR-признаки (обязательны для общих лент и поиска)</label><textarea class="inp code" id="anch" rows="6">${esc(lines(st.anchors))}</textarea></div>
          <div><label class="f">Признаки практики / кейса</label><textarea class="inp code" id="prac" rows="6">${esc(lines(st.practice))}</textarea></div>
          <div><label class="f">Признаки аналитики / исследования</label><textarea class="inp code" id="anal" rows="5">${esc(lines(st.analytics))}</textarea></div>
        </div>
      </details>
      <div class="row"><button class="btn primary" id="saveLab">Сохранить настройки</button><button class="btn" id="resetLab">Сбросить к настройкам по умолчанию</button></div>
      <div id="labWarn"></div>
    </div>
    <div class="card card-b stack ro-hide">
      <h3>Проверить разметку на примере</h3>
      <div class="small muted">Вставьте заголовок и анонс — увидите тему, балл, тип и сработавшие слова. Учитываются несохранённые правки на этой странице.</div>
      <input class="inp" id="tTitle" placeholder="Заголовок" value="Как компания пересобрала систему грейдов и премий">
      <textarea class="inp" id="tText" rows="3" placeholder="Анонс / текст">Опыт внедрения грейдирования для 5 000 сотрудников: что сработало и какие ошибки допустили.</textarea>
      <label class="row small"><input type="checkbox" id="tGen"> Как из общей ленты / поиска (строгая проверка)</label>
      <div><button class="btn" id="tRun">Проверить</button></div>
      <div id="tOut"></div>
    </div>
  </div>

  <div class="card card-b" style="margin-top:18px">
    <div class="row between"><div><h3>Описания статей</h3>
      <div class="small muted" style="max-width:820px">Описание в карточке — 2–3 предложения о том, про что статья. Они выбираются из полного текста: учитываются слова заголовка, фразы «в статье разбираем…», «исследование показало…», вступление и подзаголовки; вступления от первого лица, вопросы и детали из середины отбрасываются. Если сайт не отдаёт страницу — описание строится по анонсу. Описания, исправленные вручную, не перезаписываются.</div></div>
      <button class="btn primary" id="rebuildSum">✎ Пересобрать описания</button></div>
  </div>

  <div class="card card-b ro-hide" style="margin-top:18px">
    <h3>Переразметка скачанных материалов</h3>
    <div class="small muted" style="margin-bottom:14px">Пересчитывает тему, тип и релевантность по текущим правилам. Материалы с ручными правками не трогаются. Запуск — только по кнопке.</div>
    <div class="grid g4">
      <div><label class="f">Скачаны с</label><input class="inp" type="date" id="rFrom"></div>
      <div><label class="f">Скачаны по</label><input class="inp" type="date" id="rTo"></div>
      <div><label class="f">Что переразметить</label><select class="inp" id="rScope"><option value="outdated">Требующие обновления</option><option value="all">Все в выбранной группе</option></select></div>
      <div><label class="f">Лимит</label><input class="inp" type="number" id="rLimit" value="1000" min="1" max="20000"></div>
    </div>
    <div class="row" style="margin:10px 0 14px"><div class="seg" id="rQuick"><button data-d="0">Сегодня</button><button data-d="7">7 дней</button><button data-d="30">30 дней</button><button data-d="" class="on">Без периода</button></div></div>
    <div class="grid g2">
      <div><label class="f">Источник</label><select class="inp" id="rSrc"><option value="">Все источники</option>${stats.by_source.map(s => `<option value="${esc(s.name)}">${esc(s.name)} (${s.n})</option>`).join("")}</select></div>
      <div><label class="f">Текущая тема</label><select class="inp" id="rCat"><option value="">Все текущие темы</option>${stats.by_category.map(s => `<option value="${esc(s.name)}">${esc(catName(s.name))} (${s.n})</option>`).join("")}</select></div>
    </div>
    <div class="row" style="margin-top:14px"><button class="btn primary" id="rRun">⟳ Запустить переразметку</button><span class="small muted">Изменения по каждому материалу будут в журнале решений задачи.</span></div>
  </div>`;

  const drawCats = () => {
    $("#cats").innerHTML = st.categories.map((c, i) => `
      <div class="cat-card" data-i="${i}">
        <div class="head">
          <input type="color" data-f="color" value="${esc(c.color || "#45A19F")}" title="Цвет">
          <input class="inp" data-f="icon" value="${esc(c.icon || "")}" style="width:52px;text-align:center" title="Значок">
          <input class="inp" data-f="name" value="${esc(c.name)}">
          <button class="btn ghost sm danger" data-rm="${i}" title="Удалить тему">✕</button>
        </div>
        <div class="grid g2" style="gap:10px">
          <div><label class="f small">Сильные признаки · ${c.strong?.length || 0}</label><textarea class="inp code" data-f="strong" rows="7">${esc(lines(c.strong))}</textarea></div>
          <div><label class="f small">Слабые признаки · ${c.weak?.length || 0}</label><textarea class="inp code" data-f="weak" rows="7">${esc(lines(c.weak))}</textarea></div>
        </div>
      </div>`).join("");
    $$(".cat-card").forEach(card => {
      const c = st.categories[+card.dataset.i];
      $$("[data-f]", card).forEach(el => el.oninput = () => { c[el.dataset.f] = ["strong", "weak"].includes(el.dataset.f) ? unlines(el.value) : el.value; });
    });
    $$("[data-rm]").forEach(b => b.onclick = () => {
      const c = st.categories[+b.dataset.rm];
      if (!confirm(`Удалить тему «${c.name}»? Материалы с этой темой при переразметке получат другую.`)) return;
      st.categories.splice(+b.dataset.rm, 1); drawCats();
    });
  };
  drawCats();
  const gather = () => ({
    ...st, min_relevance_feed: +$("#mrf").value, min_score_hr: +$("#msh").value, min_score_general: +$("#msg").value,
    anchors: unlines($("#anch").value), practice: unlines($("#prac").value), analytics: unlines($("#anal").value),
  });
  $("#addCat").onclick = () => { st.categories.push({ id: "", name: "Новая тема", color: "#64748b", icon: "📌", strong: [], weak: [] }); drawCats(); };
  $("#mrf").oninput = (e) => $("#mrfV").textContent = e.target.value;
  $("#saveLab").onclick = async () => {
    try {
      const r = await PUT("/api/labeling", gather());
      toast(r.settings.version !== ver ? `Сохранено. Правила обновлены до версии ${r.settings.version}` : "Сохранено");
      if (r.warnings?.length) $("#labWarn").innerHTML = `<div class="panel" style="color:var(--warn)">Некорректные выражения (будут искаться как обычный текст):<br>${r.warnings.map(esc).join("<br>")}</div>`;
      else pageLabeling();
    } catch (e) { toast(e.message, true); }
  };
  $("#resetLab").onclick = async () => { if (!confirm("Вернуть темы, ключевые слова и пороги к исходным?")) return; await POST("/api/labeling/reset"); toast("Настройки сброшены"); pageLabeling(); };
  $("#tRun").onclick = async () => {
    const r = await POST("/api/labeling/test", { title: $("#tTitle").value, text: $("#tText").value, general: $("#tGen").checked, settings: gather() });
    $("#tOut").innerHTML = `<div class="panel stack" style="gap:8px">
      <div class="row">${r.accepted ? `<span class="chip ok">Принят</span> ${catChip(r.category)} <span class="chip">${KIND[r.kind]}</span> <b>${r.relevance}%</b>` : `<span class="chip err">Отклонён</span> <span>${esc(r.reason)}</span>`}</div>
      ${matchedHtml(r.matched, r.scores)}
      ${r.kind_words?.length ? `<div class="small muted">Тип: ${r.kind_words.map(esc).join(", ")}</div>` : ""}
    </div>`;
  };
  $$("#rQuick button").forEach(b => b.onclick = () => {
    $$("#rQuick button").forEach(x => x.classList.toggle("on", x === b));
    if (b.dataset.d === "") { $("#rFrom").value = ""; $("#rTo").value = ""; return; }
    const d = new Date(); d.setDate(d.getDate() - +b.dataset.d);
    $("#rFrom").value = d.toISOString().slice(0, 10); $("#rTo").value = new Date().toISOString().slice(0, 10);
  });
  $("#rebuildSum").onclick = async () => {
    if (!confirm("Пересобрать описания всех материалов по полному тексту? Это займёт несколько минут; ручные правки сохранятся.")) return;
    const j = await POST("/api/summaries/rebuild");
    toast("Пересборка описаний запущена"); location.hash = `#/jobs/${j.id}`;
  };
  $("#rRun").onclick = async () => {
    const j = await POST("/api/labeling/relabel", { from: $("#rFrom").value || null, to: $("#rTo").value || null, scope: $("#rScope").value,
      source: $("#rSrc").value || null, category: $("#rCat").value || null, limit: +$("#rLimit").value });
    toast("Переразметка запущена"); location.hash = `#/jobs/${j.id}`;
  };
}
const statCard = (ic, l, v, bg) => `<div class="card stat"><div class="ic" style="background:${bg}">${ic}</div><div><div class="v">${fmtN(v)}</div><div class="l">${l}</div></div></div>`;

function matchedHtml(m, scores) {
  if (!m) return "";
  const parts = [];
  if (m.hr_признак) parts.push(`<div class="small"><span class="muted">HR-признак:</span> <span class="words"><span>${esc(m.hr_признак)}</span></span></div>`);
  const themes = m["темы"] || {};
  const maxS = Math.max(1, ...Object.values(scores || {}));
  const keys = [...new Set([...Object.keys(scores || {}), ...Object.keys(themes)])].sort((a, b) => (scores?.[b] || 0) - (scores?.[a] || 0));
  for (const c of keys) {
    const words = themes[c] || [];
    parts.push(`<div class="scorebar"><span class="ellipsis">${esc(CATS[c]?.icon || "")} ${esc(catName(c))}</span><div class="bar"><i style="width:${100 * (scores?.[c] || 0) / maxS}%;background:${CATS[c]?.color || "var(--primary)"}"></i></div><span class="num right">${(scores?.[c] || 0).toFixed(1).replace(".0", "")}</span></div>
      <div class="words" style="margin:-4px 0 4px 190px">${words.map(w => `<span class="${w.includes("(заг.)") ? "title" : ""} ${w.endsWith("~") ? "weak" : ""}">${esc(w.replace(" (заг.)", "").replace(" ~", ""))}</span>`).join("") || `<span class="muted small">подсказка источника / запроса</span>`}</div>`);
  }
  if (m["тип"]?.length) parts.push(`<div class="small"><span class="muted">Тип материала:</span> ${m["тип"].map(esc).join(", ")}</div>`);
  return parts.length ? `<div class="stack" style="gap:6px">${parts.join("")}<div class="small muted">Подсветка — слово в заголовке (×3), курсив — слабый признак.</div></div>` : "";
}

/* ================================================================ ЗАДАЧИ */
async function pageJobs() {
  const { params } = parseHash();
  const profiles = await GET("/api/profiles");
  const st = { status: params.get("status") || "", profile: params.get("profile") || "", kind: params.get("kind") || "", page: 0, size: 20 };
  app.innerHTML = `
  <div class="page-head"><div><h1>Задачи обработки</h1><p>История и мониторинг задач пайплайна</p></div>
    <div class="row"><button class="btn" id="refresh">⟳ Обновить</button><a class="btn primary" href="#/jobs/new">＋ Новая задача</a></div></div>
  <div class="filters">
    <select class="inp sm" id="fS"><option value="">Все статусы</option>${Object.entries(STATUS).map(([k, [t]]) => `<option value="${k}" ${st.status === k ? "selected" : ""}>${t}</option>`).join("")}</select>
    <select class="inp sm" id="fP"><option value="">Все профили</option>${profiles.map(p => `<option value="${p.id}" ${st.profile === p.id ? "selected" : ""}>${esc(p.name)}</option>`).join("")}</select>
    <select class="inp sm" id="fK"><option value="">Все типы задач</option><option value="collect" ${st.kind === "collect" ? "selected" : ""}>Только сбор</option><option value="relabel" ${st.kind === "relabel" ? "selected" : ""}>Только переразметка</option><option value="translate" ${st.kind === "translate" ? "selected" : ""}>Только перевод</option><option value="resummarize" ${st.kind === "resummarize" ? "selected" : ""}>Только описания</option></select>
  </div>
  <div class="card table-wrap"><table class="t"><thead><tr><th>Профиль</th><th>Статус</th><th>Этап</th><th class="right">Найдено</th><th class="right">По темам</th><th class="right">Сохранено</th><th>Создана</th><th>Длительность</th><th class="right">Действия</th></tr></thead><tbody id="jt"></tbody></table></div>
  <div class="row between" style="margin-top:12px"><span class="small muted" id="jInfo"></span><div class="row"><button class="btn sm" id="prev">← Назад</button><button class="btn sm" id="next">Вперёд →</button></div></div>`;
  const load = async () => {
    const qs = new URLSearchParams({ limit: st.size, offset: st.page * st.size });
    if (st.status) qs.set("status", st.status);
    if (st.profile) qs.set("profile", st.profile);
    if (st.kind) qs.set("kind", st.kind);
    const r = await GET("/api/jobs?" + qs);
    $("#jt").innerHTML = r.items.map(j => {
      const f = funnelOf(j);
      const rel = j.kind === "relabel", trn = j.kind === "translate", sum = j.kind === "resummarize";
      return `<tr class="click" data-href="#/jobs/${j.id}">
        <td><div class="row" style="gap:8px;flex-wrap:nowrap"><span class="tag" title="${TRIGGER[j.trigger] || "Вручную"}">${rel ? "REL" : trn ? "TRN" : sum ? "SUM" : j.trigger === "schedule" ? "SCH" : j.trigger === "wake" ? "ON" : "MAN"}</span><div><div style="font-weight:600">${esc(j.profile_name)}</div><div class="small muted mono">${j.id}</div></div></div></td>
        <td>${statusChip(j.status)}</td>
        <td class="nowrap">${j.status === "running" ? `${STAGE_LABEL[j.stage] || j.stage} · ${Math.round(j.progress)}%<div class="bar" style="margin-top:4px;width:110px"><i style="width:${j.progress}%"></i></div>` : (j.status === "completed" ? "✓ " : "") + (STAGE_LABEL[j.stage] || "—")}</td>
        <td class="right num">${fmtN(rel || trn || sum ? f.total : f.found)}</td><td class="right num">${rel || sum ? fmtN(f.changed) + " изм." : trn ? fmtN(f.translated) + " пер." : fmtN(f.relevant)}</td><td class="right num"><b>${rel || trn || sum ? "—" : fmtN(f.saved)}</b></td>
        <td class="nowrap">${fmtTime(j.created_at)}</td><td class="nowrap">${j.started_at ? dur(j.started_at, j.finished_at) : "—"}</td>
        <td class="right nowrap">
          ${["pending", "running"].includes(j.status) ? `<button class="btn ghost sm" data-cancel="${j.id}" title="Отменить">⏹</button>` : `<button class="btn ghost sm" data-retry="${j.id}" title="Повторить">↻</button>`}
          <a class="btn ghost sm" href="#/logs?tab=decisions&job=${j.id}" title="Журнал решений">📄</a>
          ${j.status !== "running" ? `<button class="btn ghost sm danger" data-del="${j.id}" title="Удалить">🗑</button>` : ""}
        </td></tr>`;
    }).join("") || `<tr><td colspan="9"><div class="empty">Задач нет</div></td></tr>`;
    $("#jInfo").textContent = `Показано ${r.items.length ? st.page * st.size + 1 : 0}–${st.page * st.size + r.items.length} из ${r.total}`;
    $("#prev").disabled = st.page === 0;
    $("#next").disabled = (st.page + 1) * st.size >= r.total;
    $$("tr[data-href]").forEach(tr => tr.onclick = (e) => { if (!e.target.closest("button,a")) location.hash = tr.dataset.href; });
    bindJobActions(load);
    refreshQueue();
    return r.items.some(j => ["pending", "running"].includes(j.status));
  };
  const sync = () => { st.page = 0; setHashParams(Object.fromEntries(Object.entries({ status: st.status, profile: st.profile, kind: st.kind }).filter(([, v]) => v))); load(); };
  $("#fS").onchange = (e) => { st.status = e.target.value; sync(); };
  $("#fP").onchange = (e) => { st.profile = e.target.value; sync(); };
  $("#fK").onchange = (e) => { st.kind = e.target.value; sync(); };
  $("#prev").onclick = () => { st.page--; load(); };
  $("#next").onclick = () => { st.page++; load(); };
  $("#refresh").onclick = load;
  await load();
  pollTimer = setInterval(() => { if (!document.hidden) load(); }, 3000);
}

function bindJobActions(reload, afterDelete = reload) {
  $$("[data-cancel]").forEach(b => b.onclick = async () => { await POST(`/api/jobs/${b.dataset.cancel}/cancel`); toast("Отмена запрошена"); reload(); });
  $$("[data-retry]").forEach(b => b.onclick = async () => { const j = await POST(`/api/jobs/${b.dataset.retry}/retry`); toast("Задача перезапущена"); location.hash = `#/jobs/${j.id}`; });
  $$("[data-del]").forEach(b => b.onclick = async () => {
    if (!confirm("Удалить задачу вместе с её логами и журналом решений? Сохранённые материалы останутся в базе.")) return;
    try { await DEL(`/api/jobs/${b.dataset.del}`); toast("Задача удалена"); afterDelete(); } catch (e) { toast(e.message, true); }
  });
}

async function pageJobNew() {
  await loadMeta();
  const profiles = await GET("/api/profiles");
  const st = { mode: "profile", profile: profiles[0]?.id || "", type: "rss", source_ids: [] };
  app.innerHTML = `
  <a class="back" href="#/jobs">← Назад к задачам</a>
  <div class="page-head"><div><h1>Новая задача</h1><p>Запуск сбора по профилю или разовая задача со своими источниками</p></div></div>
  <div class="seg" id="mode" style="margin-bottom:16px"><button data-v="profile" class="on">По профилю</button><button data-v="adhoc">Разовая задача</button></div>
  <div id="body"></div>`;
  const draw = () => {
    if (st.mode === "profile") {
      $("#body").innerHTML = `<div class="card card-b stack">
        <div><label class="f">Профиль</label><select class="inp" id="jp" style="max-width:480px">${profiles.map(p => `<option value="${p.id}" ${p.id === st.profile ? "selected" : ""}>${esc(p.name)} · ${p.source_ids.length} ист.</option>`).join("")}</select></div>
        <div id="pInfo" class="small muted"></div>
        <div><button class="btn primary" id="go">▶ Запустить</button></div></div>`;
      const info = () => { const p = profiles.find(x => x.id === $("#jp").value); $("#pInfo").innerHTML = p ? `${esc(p.description || "")}<br>Глубина ${p.max_age_days} дн. · мин. релевантность ${p.min_relevance}% · ${p.enrich ? "с догрузкой описаний" : "без догрузки описаний"} · <a href="#/profiles/${p.id}">изменить профиль</a>` : ""; };
      $("#jp").onchange = (e) => { st.profile = e.target.value; info(); };
      info();
      $("#go").onclick = () => runProfile($("#jp").value);
    } else {
      $("#body").innerHTML = `<div class="card card-b stack">
        <div class="grid g2"><div><label class="f">Название задачи</label><input class="inp" id="jt" placeholder="например, Проверка новых источников"></div>
          <div><label class="f">Тип источников</label><select class="inp" id="jtype"><option value="rss">📡 RSS-ленты</option><option value="search" ${st.type === "search" ? "selected" : ""}>🔍 Поиск Bing News</option><option value="telegram" ${st.type === "telegram" ? "selected" : ""}>✈️ Telegram-каналы</option></select></div></div>
        <div id="jpick"></div><div id="jadd"></div>
        <div class="grid g4">
          <div><label class="f">Мин. релевантность, %</label><input class="inp" type="number" id="jrel" value="10" min="0" max="100"></div>
          <div><label class="f">Глубина (дней)</label><input class="inp" type="number" id="jage" value="30" min="1"></div>
          <div><label class="f">Макс. на источник</label><input class="inp" type="number" id="jmax" value="100" min="1"></div>
          <div><label class="f">Догрузка описаний</label><select class="inp" id="jen"><option value="1">Да</option><option value="0">Нет (быстрее)</option></select></div>
        </div>
        <div class="row"><button class="btn primary" id="go">▶ Скачать</button><span class="small muted">Решения по каждому материалу будут в логах задачи.</span></div></div>`;
      const pk = sourcePicker($("#jpick"), { type: st.type, selected: st.source_ids, onChange: (ids) => st.source_ids = ids });
      addSourceForm($("#jadd"), () => st.type, (id) => pk.add(id));
      $("#jtype").onchange = (e) => { st.type = e.target.value; st.source_ids = []; draw(); };
      $("#go").onclick = async () => {
        if (!st.source_ids.length) return toast("Выберите хотя бы один источник", true);
        try {
          const j = await POST("/api/jobs", { params: { title: $("#jt").value.trim() || "Разовый запуск", source_ids: st.source_ids, min_relevance: +$("#jrel").value,
            max_age_days: +$("#jage").value, max_per_source: +$("#jmax").value, enrich: $("#jen").value === "1" } });
          toast("Задача поставлена в очередь"); location.hash = `#/jobs/${j.id}`;
        } catch (e) { toast(e.message, true); }
      };
    }
  };
  $$("#mode button").forEach(b => b.onclick = () => { st.mode = b.dataset.v; $$("#mode button").forEach(x => x.classList.toggle("on", x === b)); draw(); });
  draw();
}

async function pageJob(jid) {
  await loadMeta();
  let tab = parseHash().params.get("tab") || "decisions";
  const shell = () => {
    app.innerHTML = `
    <a class="back" href="#/jobs">← Назад к задачам</a>
    <div id="jHead"></div>
    <div class="tabs2" id="jTabs" style="margin-top:22px">
      <button data-t="decisions">Решения по материалам</button><button data-t="sources">Источники</button><button data-t="log">Лог этапов</button>
    </div>
    <div id="jBody"></div>`;
    $$("#jTabs button").forEach(b => b.onclick = () => { tab = b.dataset.t; setHashParams({ tab }); drawTab(); });
  };
  let job = null;
  const drawHead = async () => {
    job = await GET(`/api/jobs/${jid}`);
    const f = funnelOf(job);
    const rel = job.kind === "relabel", trn = job.kind === "translate", sum = job.kind === "resummarize";
    const idx = STAGES.findIndex(s => s[0] === job.stage);
    $("#jHead").innerHTML = `
      <div class="page-head" style="margin-bottom:16px">
        <div><div class="row"><h1>${esc(job.profile_name)}</h1>${statusChip(job.status)}<span class="tag">${rel ? "Переразметка" : trn ? "Перевод" : sum ? "Описания" : TRIGGER[job.trigger] || "Вручную"}</span></div>
          <p class="mono">${job.id} · создана ${fmtTime(job.created_at, true)} · ${job.started_at ? "длительность " + dur(job.started_at, job.finished_at) : "ещё не начата"}</p></div>
        <div class="row">
          ${["pending", "running"].includes(job.status) ? `<button class="btn danger" data-cancel="${job.id}">⏹ Отменить</button>` : `<button class="btn" data-retry="${job.id}">↻ Повторить</button><button class="btn danger" data-del="${job.id}">🗑 Удалить</button>`}
          ${job.profile_id ? `<a class="btn" href="#/profiles/${job.profile_id}">Профиль</a>` : ""}
        </div>
      </div>
      ${job.error_message ? `<div class="panel" style="color:var(--err);margin-bottom:14px">⚠️ ${esc(job.error_message)}</div>` : ""}
      ${sum ? `
        <div class="card card-b"><div class="row between small muted" style="margin-bottom:6px"><span>${job.stage === "translate" ? "Перевод новых описаний" : "Загрузка текста и описания"}</span><span class="num">${Math.round(job.progress)}%</span></div><div class="bar thick"><i style="width:${job.progress}%"></i></div></div>
        <div class="grid g5" style="margin-top:14px">${statCard("📦", "Материалов", f.total, "var(--primary-soft)")}${statCard("📄", "С полным текстом", f.full_text, "var(--ok-soft)")}${statCard("⛔", "Только анонс", (f.blocked || 0) + (f.short || 0), "var(--warn-soft)")}${statCard("✎", "Описание обновлено", f.changed, "var(--info-soft)")}${statCard("🌐", "Переведено", f.translated, "var(--surface-2)")}</div>` : trn ? `
        <div class="card card-b"><div class="row between small muted" style="margin-bottom:6px"><span>Перевод заголовков и анонсов</span><span class="num">${Math.round(job.progress)}%</span></div><div class="bar thick"><i style="width:${job.progress}%"></i></div></div>
        <div class="grid g3" style="margin-top:14px">${statCard("🌐", "Без перевода было", f.total, "var(--primary-soft)")}${statCard("✓", "Переведено", f.translated, "var(--ok-soft)")}${statCard("⚠", "Ошибок", f.errors, "var(--err-soft)")}</div>` : rel ? `
        <div class="card card-b"><div class="row between small muted" style="margin-bottom:6px"><span>Переразметка</span><span class="num">${Math.round(job.progress)}%</span></div><div class="bar thick"><i style="width:${job.progress}%"></i></div></div>
        <div class="grid g4" style="margin-top:14px">${statCard("📦", "Проверено", f.total, "var(--primary-soft)")}${statCard("✎", "Изменено", f.changed, "var(--warn-soft)")}${statCard("=", "Без изменений", f.unchanged, "var(--surface-2)")}${statCard("↓", "Ниже порога", f.below, "var(--err-soft)")}</div>` : `
        <div class="steps">${STAGES.map(([k, t], i) => {
          const cls = job.status === "completed" || i < idx ? "done" : (i === idx && job.status === "running" ? "active" : "");
          return `<div class="step ${cls}"><div class="n">${cls === "done" ? "✓ " : ""}Этап ${i + 1}</div><div class="t">${t}</div></div>`;
        }).join("")}</div>
        <div class="card card-b" style="margin-top:12px"><div class="row between small muted" style="margin-bottom:6px"><span>${STAGE_LABEL[job.stage] || job.stage}</span><span class="num">${Math.round(job.progress)}%</span></div><div class="bar thick"><i style="width:${job.progress}%"></i></div></div>
        <div class="grid g5" style="margin-top:14px">
          ${funnelCard("Источников", f.sources, f.sources_failed ? `<span style="color:var(--err)">${f.sources_failed} с ошибкой</span>` : "все ответили")}
          ${funnelCard("Найдено", f.found, `старше глубины: ${fmtN(f.too_old)}`)}
          ${funnelCard("По темам", f.relevant, `отклонено: ${fmtN(f.rejected)}`, "decision=rejected")}
          ${funnelCard("Дубликаты", f.duplicates, `новых: ${fmtN(f.new)}`, "decision=duplicate")}
          ${funnelCard("Сохранено", f.saved, `описаний улучшено: ${fmtN(f.enriched)}${f.no_summary ? ` · без описания: ${f.no_summary}` : ""}${f.translated ? ` · переведено: ${fmtN(f.translated)}` : ""}`, "decision=saved")}
        </div>
        ${f.repeats ? `<p class="small muted" style="margin-top:10px">Из отклонённых и дубликатов ${fmtN(f.repeats)} уже были в журнале с тем же решением — там у них увеличен счётчик «Встречался в N сборах», новые строки не добавлены. В «Решениях по материалам» ниже — только новые решения этой задачи.</p>` : ""}`}`;
    bindJobActions(() => router(), () => { location.hash = "#/jobs"; });
    $$("[data-filter]").forEach(el => el.onclick = () => { tab = "decisions"; drawTab(new URLSearchParams(el.dataset.filter)); });
    return ["pending", "running"].includes(job.status);
  };
  const drawTab = async (preset) => {
    $$("#jTabs button").forEach(b => b.classList.toggle("on", b.dataset.t === tab));
    const body = $("#jBody");
    if (tab === "decisions") {
      decisionsView(body, { job_id: jid, ...(preset ? Object.fromEntries(preset) : {}) }, { hideJob: true });
    } else if (tab === "sources") {
      const rows = Object.entries(job.by_source || {}).sort((a, b) => b[1].found - a[1].found);
      body.innerHTML = rows.length ? `<div class="card table-wrap"><table class="t"><thead><tr><th>Источник</th><th class="right">Найдено</th><th class="right">Старше</th><th class="right">Отклонено</th><th class="right">По темам</th><th class="right">Дубли</th><th class="right">Сохранено</th><th>Ошибка</th><th></th></tr></thead><tbody>${rows.map(([n, s]) => `
        <tr><td><b>${esc(n)}</b></td><td class="right num">${s.found}</td><td class="right num">${s.too_old}</td><td class="right num">${s.rejected}</td><td class="right num">${s.relevant}</td><td class="right num">${s.duplicates}</td><td class="right num"><b>${s.saved}</b></td><td>${s.error ? `<span class="chip err">${esc(s.error)}</span>` : ""}</td>
        <td><a class="small" href="#/logs?tab=decisions&job=${jid}&source=${encodeURIComponent(n)}">решения →</a></td></tr>`).join("")}</tbody></table></div>` : `<div class="empty">Нет данных по источникам${job.kind === "relabel" ? " (переразметка не загружает источники)" : ""}</div>`;
    } else {
      logsTable(body, { job_id: jid });
    }
  };
  shell();
  const busy = await drawHead();
  if (!parseHash().params.get("tab") && job.kind === "translate") tab = "log";  // у перевода нет решений по материалам
  drawTab();
  if (busy) {
    pollTimer = setInterval(async () => {
      if (document.hidden) return;
      const still = await drawHead();
      if (!still) { clearInterval(pollTimer); drawTab(); refreshQueue(); }
    }, 1500);
  }
}
const funnelCard = (l, v, s, filter) => `<div class="card stat" ${filter ? `data-filter="${filter}" style="cursor:pointer" title="Показать в журнале решений"` : ""}><div><div class="l">${l}</div><div class="v">${fmtN(v)}</div><div class="small muted">${s}</div></div></div>`;

/* ========================================== ЖУРНАЛ РЕШЕНИЙ (ручная проверка) */
async function decisionsView(container, init = {}, { hideJob = false } = {}) {
  const st = { job_id: "", decision: "", source: "", category: "", kind: "", reviewed: "", q: "", page: 0, size: 50, ...init };
  const jobs = hideJob ? [] : (await GET("/api/jobs?limit=100")).items;
  container.innerHTML = `
    <div class="filters">
      ${hideJob ? "" : `<select class="inp sm" data-k="job_id"><option value="">Все задачи</option>${jobs.map(j => `<option value="${j.id}" ${st.job_id === j.id ? "selected" : ""}>${fmtTime(j.created_at)} · ${esc(j.profile_name)}</option>`).join("")}</select>`}
      <select class="inp sm" data-k="decision"><option value="">Все решения</option>${Object.entries(DECISION).map(([k, [t]]) => `<option value="${k}" ${st.decision === k ? "selected" : ""}>${t}</option>`).join("")}</select>
      <select class="inp sm" data-k="source"><option value="">Все источники</option></select>
      <select class="inp sm" data-k="category"><option value="">Все темы</option>${Object.values(CATS).map(c => `<option value="${c.id}" ${st.category === c.id ? "selected" : ""}>${esc(c.name)}</option>`).join("")}</select>
      <select class="inp sm" data-k="kind"><option value="">Все типы</option>${Object.entries(KIND).map(([k, t]) => `<option value="${k}" ${st.kind === k ? "selected" : ""}>${t}</option>`).join("")}</select>
      <select class="inp sm" data-k="reviewed"><option value="">Проверка: все</option><option value="none" ${st.reviewed === "none" ? "selected" : ""}>Не проверено</option><option value="ok" ${st.reviewed === "ok" ? "selected" : ""}>✓ Верно</option><option value="wrong" ${st.reviewed === "wrong" ? "selected" : ""}>✗ Ошибка</option></select>
      <input class="inp sm search" data-k="q" placeholder="Поиск по заголовку, причине, тексту…" value="${esc(st.q)}">
      <a class="btn sm" data-csv>⬇ CSV</a>
    </div>
    <div class="row" data-facets style="margin-bottom:12px"></div>
    <div class="card" data-list><div class="empty">Загружаю журнал решений…</div></div>
    <div class="row between" style="margin-top:12px"><span class="small muted" data-info></span><div class="row"><button class="btn sm" data-prev>← Назад</button><button class="btn sm" data-next>Вперёд →</button></div></div>`;

  const qs = () => {
    const p = new URLSearchParams();
    for (const k of ["job_id", "decision", "source", "category", "kind", "reviewed", "q"]) if (st[k]) p.set(k, st[k]);
    return p;
  };
  const load = async () => {
    const p = qs(); p.set("limit", st.size); p.set("offset", st.page * st.size);
    const r = await GET("/api/decisions?" + p);
    const srcSel = $("[data-k=source]", container);
    srcSel.innerHTML = `<option value="">Все источники</option>` + r.facets.source.map(s => `<option value="${esc(s.k)}" ${st.source === s.k ? "selected" : ""}>${esc(s.k)} (${s.n})</option>`).join("") +
      (st.source && !r.facets.source.some(s => s.k === st.source) ? `<option selected value="${esc(st.source)}">${esc(st.source)}</option>` : "");
    $("[data-facets]", container).innerHTML = Object.entries(r.facets.decision).map(([k, n]) => `<button class="chip ${DECISION[k]?.[1] || ""}" data-fd="${k}" style="border:0;cursor:pointer">${DECISION[k]?.[0] || k}: ${fmtN(n)}</button>`).join("") +
      `<span class="small muted">· всего ${fmtN(r.total)}</span>`;
    $$("[data-fd]", container).forEach(b => b.onclick = () => { st.decision = st.decision === b.dataset.fd ? "" : b.dataset.fd; $("[data-k=decision]", container).value = st.decision; st.page = 0; sync(); });
    $("[data-list]", container).innerHTML = r.items.map(decRow).join("") || `<div class="empty">Записей нет. Решения появляются после запуска задач.</div>`;
    $("[data-info]", container).textContent = `Показано ${r.items.length ? st.page * st.size + 1 : 0}–${st.page * st.size + r.items.length} из ${fmtN(r.total)}`;
    $("[data-prev]", container).disabled = st.page === 0;
    $("[data-next]", container).disabled = (st.page + 1) * st.size >= r.total;
    $("[data-csv]", container).href = "/api/decisions.csv?" + qs();
    if (SNAP) $("[data-csv]", container).onclick = (e) => { e.preventDefault(); snapCsv(qs()); };
    bindDecRows(container, load);
  };
  const sync = () => {
    const cur = Object.fromEntries(parseHash().params);
    for (const k of ["decision", "source", "category", "kind", "reviewed", "q"]) { if (st[k]) cur[k] = st[k]; else delete cur[k]; }
    if (!hideJob) { if (st.job_id) cur.job = st.job_id; else delete cur.job; }
    setHashParams(cur);
    load();
  };
  let qT;
  $$("[data-k]", container).forEach(el => {
    el.onchange = () => { st[el.dataset.k] = el.value; st.page = 0; sync(); };
    if (el.dataset.k === "q") el.oninput = () => { clearTimeout(qT); qT = setTimeout(() => { st.q = el.value.trim(); st.page = 0; sync(); }, 350); };
  });
  $("[data-prev]", container).onclick = () => { st.page--; load(); };
  $("[data-next]", container).onclick = () => { st.page++; load(); };
  await load();
}

function decRow(d) {
  const inFeed = isInFeed(d);
  const effCat = d.a_category || d.category;
  const effKind = d.a_kind || d.kind;
  return `<div class="dec" data-id="${d.id}">
    <div class="dec-h" data-toggle>
      <div>${decChip(d.decision)}<div class="small muted" style="margin-top:4px">${fmtTime(d.ts)}</div></div>
      <div style="min-width:0">
        <div class="dec-title">${esc(d.title)}</div>
        <div class="dec-meta">${esc(d.source || "")} · ${fmtDate(d.published)} ${d.lang && d.lang !== "ru" ? "· 🌍 " + d.lang.toUpperCase() : ""}</div>
        ${d.reason ? `<div class="dec-reason">↳ ${esc(d.reason)}</div>` : ""}
        ${d.repeats > 1 ? `<div class="small muted">Встречался в ${fmtN(d.repeats)} сборах${d.last_seen ? `, последний раз ${fmtTime(d.last_seen)}` : ""}</div>` : ""}
      </div>
      <div class="right" style="display:flex;flex-direction:column;gap:5px;align-items:flex-end">
        <div class="row" style="gap:5px;justify-content:flex-end">${effCat ? catChip(effCat) : ""}${effKind ? `<span class="chip">${KIND[effKind]}</span>` : ""}${d.relevance != null ? `<span class="chip">${d.relevance}%</span>` : ""}</div>
        <div class="row" style="gap:5px">${d.a_manual ? `<span class="chip warn" title="Тема или тип исправлены вручную">✋ вручную</span>` : ""}${d.article_id ? (d.a_hidden ? `<span class="chip">скрыт из ленты</span>` : inFeed ? `<span class="chip ok">в ленте</span>` : `<span class="chip" title="Релевантность ниже порога ленты ${MIN_FEED}%">ниже порога</span>`) : ""}
          ${d.reviewed === "ok" ? `<span class="chip ok">✓ проверено</span>` : d.reviewed === "wrong" ? `<span class="chip err">✗ ошибка</span>` : ""}</div>
      </div>
    </div>
    <div class="dec-b hidden" data-body></div>
  </div>`;
}

const isInFeed = (d) => !!d.article_id && d.a_hidden === 0 && (d.a_manual === 1 || (d.a_relevance ?? 0) >= MIN_FEED);

function bindDecRows(container, reload) {
  $$(".dec", container).forEach(row => {
    $("[data-toggle]", row).onclick = async () => {
      const body = $("[data-body]", row);
      if (!body.classList.contains("hidden")) { body.classList.add("hidden"); return; }
      body.classList.remove("hidden");
      body.innerHTML = `<div class="muted small">Загрузка…</div>`;
      const d = await GET(`/api/decisions/${row.dataset.id}`);
      const topScored = Object.entries(d.scores || {}).sort((a, b) => b[1] - a[1])[0]?.[0];
      const defCat = d.a_category || d.category || topScored || Object.keys(CATS)[0];
      const canEdit = !!d.article_id;
      const visible = isInFeed(d);
      body.innerHTML = `
        ${d.summary ? `<div class="panel">${esc(d.summary)}</div>` : ""}
        <div class="small"><a href="${esc(d.url)}" target="_blank" rel="noopener noreferrer">Открыть источник ↗</a>${d.lang && d.lang !== "ru" ? (d.article_id && !SNAP ? ` · <a href="/read/${d.article_id}" target="_blank" rel="noopener">перевод ↗</a>` : ` · <a href="https://translate.google.com/translate?sl=auto&tl=ru&u=${encodeURIComponent(d.url)}" target="_blank" rel="noopener noreferrer">перевод Google ↗</a>`) : ""} · <span class="muted">задача <a href="#/jobs/${d.job_id}">${d.job_id}</a></span></div>
        ${matchedHtml(d.matched, d.scores) || `<div class="small muted">Сработавших слов нет.</div>`}
        <div class="panel row dec-actions" style="gap:8px">
          <span class="small" style="font-weight:700">Проверка:</span>
          <button class="btn sm ${d.reviewed === "ok" ? "ok-on" : ""}" data-rv="ok">✓ Решение верное</button>
          <button class="btn sm ${d.reviewed === "wrong" ? "err-on" : ""}" data-rv="wrong">✗ Ошибка разметки</button>
          <span style="flex:1"></span>
          <select class="inp sm" data-cat style="width:auto">${Object.values(CATS).map(c => `<option value="${c.id}" ${defCat === c.id ? "selected" : ""}>${esc(c.name)}</option>`).join("")}</select>
          <select class="inp sm" data-kind style="width:auto">${Object.entries(KIND).map(([k, t]) => `<option value="${k}" ${(d.a_kind || d.kind || "news") === k ? "selected" : ""}>${t}</option>`).join("")}</select>
          ${canEdit ? `${visible || d.a_hidden ? `<button class="btn sm" data-set>Сохранить тему и тип</button>` : `<button class="btn primary sm" data-set title="Ручная правка: материал попадёт в ленту независимо от порога">＋ Принять в ленту</button>`}
            ${d.a_hidden ? `<button class="btn sm" data-show>Вернуть в ленту</button>` : visible ? `<button class="btn sm danger" data-hide>Исключить из ленты</button>` : ""}
            ${d.a_manual ? `<button class="btn sm ghost" data-auto title="Снова размечать автоматически">↺ авто</button>` : ""}` :
            `<button class="btn primary sm" data-accept>＋ Принять в ленту</button>`}
        </div>`;
      const act = async (fn, msg) => { try { await fn(); toast(msg); reload(); } catch (e) { toast(e.message, true); } };
      $$("[data-rv]", body).forEach(b => b.onclick = () => act(() => POST(`/api/decisions/${d.id}/review`, { reviewed: d.reviewed === b.dataset.rv ? null : b.dataset.rv }), "Отметка сохранена"));
      const cat = () => $("[data-cat]", body).value, kind = () => $("[data-kind]", body).value;
      if (canEdit) {
        $("[data-set]", body).onclick = () => act(() => POST(`/api/articles/${d.article_id}`, { action: "set", category: cat(), kind: kind() }), "Тема и тип сохранены (ручная правка)");
        $("[data-hide]", body) && ($("[data-hide]", body).onclick = () => act(() => POST(`/api/articles/${d.article_id}`, { action: "hide" }), "Материал исключён из ленты"));
        $("[data-show]", body) && ($("[data-show]", body).onclick = () => act(() => POST(`/api/articles/${d.article_id}`, { action: "show" }), "Материал возвращён в ленту"));
        $("[data-auto]", body) && ($("[data-auto]", body).onclick = () => act(() => POST(`/api/articles/${d.article_id}`, { action: "auto" }), "Ручная правка снята — переразметка обновит тему"));
      } else {
        $("[data-accept]", body).onclick = () => act(() => POST(`/api/decisions/${d.id}/accept`, { category: cat(), kind: kind() }), "Материал добавлен в ленту");
      }
    };
  });
}

/* ------------------------------------------------------- лог этапов */
async function logsTable(container, init = {}) {
  const st = { level: "", stage: "", q: "", page: 0, size: 100, ...init };
  container.innerHTML = `
    <div class="filters">
      <select class="inp sm" data-k="level"><option value="">Все уровни</option><option value="info">info</option><option value="warn">warn</option><option value="error">error</option></select>
      <select class="inp sm" data-k="stage"><option value="">Все этапы</option>${Object.entries(STAGE_LABEL).filter(([k]) => !["queued", "done"].includes(k)).map(([k, t]) => `<option value="${k}" ${st.stage === k ? "selected" : ""}>${t}</option>`).join("")}<option value="done">Завершение</option></select>
      <input class="inp sm search" data-k="q" placeholder="Поиск по сообщению или источнику…">
    </div>
    <div class="card table-wrap"><table class="t"><thead><tr><th>Время</th><th>Уровень</th><th>Этап</th>${st.job_id ? "" : "<th>Задача</th>"}<th>Сообщение</th><th class="right">Время, мс</th></tr></thead><tbody data-rows></tbody></table></div>
    <div class="row between" style="margin-top:12px"><span class="small muted" data-info></span><div class="row"><button class="btn sm" data-prev>← Назад</button><button class="btn sm" data-next>Вперёд →</button></div></div>`;
  const load = async () => {
    const p = new URLSearchParams({ limit: st.size, offset: st.page * st.size });
    for (const k of ["job_id", "level", "stage", "q"]) if (st[k]) p.set(k, st[k]);
    const r = await GET("/api/logs?" + p);
    $("[data-rows]", container).innerHTML = r.items.map(l => `
      <tr class="log-row ${l.meta ? "click" : ""}" data-meta='${esc(l.meta ? JSON.stringify(l.meta, null, 1) : "")}'>
        <td class="nowrap mono">${fmtTime(l.ts)}</td><td><span class="lvl ${l.level}">${l.level}</span></td><td class="nowrap">${STAGE_LABEL[l.stage] || l.stage}</td>
        ${st.job_id ? "" : `<td class="nowrap"><a href="#/jobs/${l.job_id}">${esc(l.profile_name || l.job_id)}</a></td>`}
        <td>${esc(l.message)}${l.meta ? ` <span class="small muted">▸ детали</span>` : ""}</td><td class="right num">${l.duration_ms ?? ""}</td></tr>`).join("") ||
      `<tr><td colspan="6"><div class="empty">Записей нет</div></td></tr>`;
    $$("tr[data-meta]", container).forEach(tr => tr.onclick = () => {
      if (!tr.dataset.meta) return;
      const nx = tr.nextElementSibling;
      if (nx && nx.classList.contains("meta-row")) { nx.remove(); return; }
      tr.insertAdjacentHTML("afterend", `<tr class="meta-row"><td colspan="6"><pre class="mono panel" style="margin:0;white-space:pre-wrap;max-height:320px;overflow:auto">${esc(tr.dataset.meta)}</pre></td></tr>`);
    });
    $("[data-info]", container).textContent = `Показано ${r.items.length ? st.page * st.size + 1 : 0}–${st.page * st.size + r.items.length} из ${fmtN(r.total)}`;
    $("[data-prev]", container).disabled = st.page === 0;
    $("[data-next]", container).disabled = (st.page + 1) * st.size >= r.total;
  };
  let qT;
  $$("[data-k]", container).forEach(el => {
    el.onchange = () => { st[el.dataset.k] = el.value; st.page = 0; load(); };
    if (el.dataset.k === "q") el.oninput = () => { clearTimeout(qT); qT = setTimeout(() => { st.q = el.value.trim(); st.page = 0; load(); }, 350); };
  });
  $("[data-prev]", container).onclick = () => { st.page--; load(); };
  $("[data-next]", container).onclick = () => { st.page++; load(); };
  await load();
}

/* ================================================================= ЛОГИ */
async function pageLogs() {
  await loadMeta();
  const { params } = parseHash();
  let tab = params.get("tab") || "decisions";
  const all = (await GET("/api/jobs?limit=200")).items;
  const cnt = (s) => all.filter(j => j.status === s).length;
  const errs = await GET("/api/logs?level=error&limit=1");
  const warns = await GET("/api/logs?level=warn&limit=1");
  app.innerHTML = `
  <div class="page-head"><div><h1>Детальные логи</h1><p>Журнал загрузки, фильтрации, разметки и решений по каждому материалу — для ручной проверки</p></div>
    <button class="btn" id="refresh">⟳ Обновить</button></div>
  <div class="grid g5">
    ${statCard("⏳", "Выполняется", cnt("running") + cnt("pending"), "var(--info-soft)")}
    ${statCard("✓", "Завершено", cnt("completed"), "var(--ok-soft)")}
    ${statCard("⊗", "Ошибок задач", cnt("failed"), "var(--err-soft)")}
    ${statCard("⚠", "Предупреждений", warns.total, "var(--warn-soft)")}
    ${statCard("⛔", "Ошибок итого", errs.total, "var(--err-soft)")}
  </div>
  <div class="tabs2" id="lt" style="margin-top:20px">
    <button data-t="decisions">Решения по материалам</button>
    <button data-t="jobs">Задачи (${all.length})</button>
    <button data-t="pipeline">Pipeline логи</button>
    <button data-t="fetch">Загрузки источников</button>
  </div>
  <div id="lb"></div>`;
  $("#refresh").onclick = () => router();
  const draw = () => {
    $$("#lt button").forEach(b => b.classList.toggle("on", b.dataset.t === tab));
    const body = $("#lb");
    if (tab === "decisions") {
      const p = parseHash().params;
      decisionsView(body, Object.fromEntries(["decision", "source", "category", "kind", "reviewed", "q"].map(k => [k, p.get(k) || ""]).concat([["job_id", p.get("job") || ""]])));
    } else if (tab === "jobs") {
      body.innerHTML = `<div class="stack">${all.map(j => {
        const f = funnelOf(j);
        const rel = j.kind === "relabel";
        return `<div class="card">
          <div class="row between" style="padding:14px 18px;cursor:pointer" data-exp="${j.id}">
            <div class="row">${statusChip(j.status)}<b>${esc(j.profile_name)}</b><span class="small muted mono">${j.id}</span><span class="small muted">${fmtTime(j.created_at)}</span></div>
            <div class="row small muted">${rel ? `${fmtN(f.total)} проверено · ${fmtN(f.changed)} изменено` : `${fmtN(f.saved)}/${fmtN(f.found)} сохранено`} · ${j.started_at ? dur(j.started_at, j.finished_at) : "—"}<div class="bar" style="width:90px"><i style="width:${j.progress}%"></i></div><span class="num">${Math.round(j.progress)}%</span></div>
          </div>
          <div class="hidden" data-expb="${j.id}" style="padding:0 18px 18px"></div>
        </div>`;
      }).join("") || `<div class="empty">Задач нет</div>`}</div>`;
      $$("[data-exp]").forEach(h => h.onclick = () => {
        const b = $(`[data-expb="${h.dataset.exp}"]`);
        if (!b.classList.contains("hidden")) { b.classList.add("hidden"); return; }
        b.classList.remove("hidden");
        const j = all.find(x => x.id === h.dataset.exp);
        const f = funnelOf(j);
        b.innerHTML = (j.kind === "collect" ? `
          <div class="small" style="font-weight:700;margin-bottom:8px">Воронка обработки</div>
          <div class="row" style="gap:6px;margin-bottom:14px">${[["Найдено", f.found], ["Не старше глубины", (f.found || 0) - (f.too_old || 0)], ["По темам", f.relevant], ["Новых", f.new], ["Сохранено", f.saved]]
            .map(([l, v], i) => `${i ? "<span class='muted'>→</span>" : ""}<div class="panel" style="text-align:center;padding:8px 14px"><div style="font-weight:700;font-size:18px" class="num">${fmtN(v)}</div><div class="small muted">${l}</div></div>`).join("")}
            <a class="btn sm" href="#/jobs/${j.id}" style="margin-left:auto">Открыть задачу →</a></div>` : `<div class="row" style="margin-bottom:10px"><a class="btn sm" href="#/jobs/${j.id}">Открыть задачу →</a></div>`) + `<div data-lg></div>`;
        logsTable($("[data-lg]", b), { job_id: j.id });
      });
    } else if (tab === "pipeline") {
      logsTable(body, {});
    } else {
      logsTable(body, { stage: "fetch" });
    }
  };
  $$("#lt button").forEach(b => b.onclick = () => { tab = b.dataset.t; setHashParams({ tab }); draw(); });
  draw();
}

/* =========================================================== ПУБЛИКАЦИЯ */
async function pagePublish() {
  const c = await GET("/api/publish");
  const ok = !!c.last_ok;
  app.innerHTML = `
  <div class="page-head"><div><h1>Публикация ленты</h1><p>Свежая лента выкладывается в интернет (GitHub Pages), и файл руководителя при открытии подтягивает её оттуда</p></div></div>
  <div class="grid g2">
    <div class="card card-b stack">
      <h3>Состояние</h3>
      ${ok ? `<div class="row"><span class="chip ok">Работает</span>${c.enabled ? `<span class="chip prim">Автопубликация после сборов</span>` : `<span class="chip warn">Автопубликация выключена</span>`}</div>
        <dl class="kv">
          <dt>Ссылка на ленту</dt><dd><a href="${esc(c.pages_url)}" target="_blank" rel="noopener">${esc(c.pages_url)}</a></dd>
          <dt>Последняя публикация</dt><dd>${fmtTime(c.last_ok, true)} · ${(c.size / 1048576).toFixed(1)} МБ · ${c.took_s} с</dd>
          <dt>Ожидает публикации</dt><dd>${c.busy ? "публикуется сейчас…" : c.dirty ? "да — выложится после окончания задач (не чаще раза в 5 минут)" : "нет, всё выложено"}</dd>
        </dl>
        <div class="small muted">Файл для руководителя, скачанный кнопкой «Скачать для отправки» после первой публикации, при каждом открытии сам загружает свежую ленту с этой ссылки. Если сеть не пускает — показывает встроенную копию.</div>` :
        `<div class="row"><span class="chip">Не настроено</span></div><div class="small muted">Выполните шаги справа, затем нажмите «Опубликовать сейчас».</div>`}
      ${c.last_error ? `<div class="panel" style="color:var(--err)">⚠️ Последняя ошибка (${fmtTime(c.last_error_at)}): ${esc(c.last_error)}</div>` : ""}
      <div><label class="f">Репозиторий GitHub</label><input class="inp" id="pRepo" value="${esc(c.repo || "")}" placeholder="имя-пользователя/hr-digest"></div>
      <div><label class="f">Ключ доступа (fine-grained token)</label><input class="inp" id="pTok" type="password" autocomplete="off" placeholder="${c.token_set ? "сохранён " + esc(c.token_hint) + " — оставьте пустым, чтобы не менять" : "github_pat_…"}">
        <div class="hint">Ключ хранится только на этом компьютере (в базе дайджеста) и отправляется только на GitHub.</div></div>
      <label class="switch"><input type="checkbox" id="pAuto" ${c.enabled !== false ? "checked" : ""}><span class="tr"></span><b>Публиковать автоматически после каждого сбора</b></label>
      <div class="row">
        <button class="btn" id="pSave">Сохранить</button>
        <button class="btn" id="pCheck">Проверить доступ</button>
        <button class="btn primary" id="pNow">⇪ Опубликовать сейчас</button>
        <span class="small muted" id="pOut"></span>
      </div>
    </div>
    <div class="card card-b stack">
      <h3>Как настроить (один раз, ~10 минут)</h3>
      <ol class="steps-list">
        <li>Зарегистрируйтесь на <a href="https://github.com/signup" target="_blank" rel="noopener">github.com</a>, если аккаунта нет.</li>
        <li>Создайте репозиторий: кнопка <b>«+» → New repository</b>, название <span class="kbd">hr-digest</span>, видимость <b>Public</b>, затем <b>Create repository</b>.</li>
        <li>Создайте ключ: аватар → <b>Settings → Developer settings → Personal access tokens → Fine-grained tokens → Generate new token</b>.
          <ul style="margin:6px 0 0;padding-left:18px">
            <li>Repository access: <b>Only select repositories</b> → <span class="kbd">hr-digest</span></li>
            <li>Permissions → Repository permissions: <b>Contents — Read and write</b>, <b>Pages — Read and write</b></li>
            <li>Срок действия: максимальный. Когда истечёт, создайте новый ключ и вставьте его сюда.</li>
          </ul></li>
        <li>Скопируйте ключ (начинается с <span class="kbd">github_pat_</span>) и вставьте слева вместе с именем репозитория <span class="kbd">имя-пользователя/hr-digest</span>.</li>
        <li>Включите сайт: в репозитории <b>Settings → Pages</b> → Source: <b>Deploy from a branch</b>, Branch: <b>main</b>, <b>/ (root)</b> → <b>Save</b>.</li>
        <li>Нажмите <b>«Опубликовать сейчас»</b>. Через 1–2 минуты лента откроется по ссылке.</li>
        <li>Скачайте новый файл кнопкой <b>«Скачать для отправки»</b> в ленте и отправьте руководителю — дальше он будет обновляться сам.</li>
      </ol>
      <div class="panel small">⚠️ Лента и «Сбор» (без ключей и настроек публикации) будут доступны любому, у кого есть ссылка. Поисковики её не индексируют (стоит запрет), но ссылку лучше не публиковать открыто.</div>
    </div>
  </div>`;
  const out = $("#pOut");
  const save = () => PUT("/api/publish", { repo: $("#pRepo").value, token: $("#pTok").value, enabled: $("#pAuto").checked });
  $("#pSave").onclick = async () => { try { await save(); toast("Сохранено"); pagePublish(); } catch (e) { toast(e.message, true); } };
  $("#pCheck").onclick = async () => {
    out.textContent = "Проверяю…";
    try { await save(); const r = await POST("/api/publish/check"); out.textContent = `✅ Доступ есть: ${r.owner}/${r.name}, ветка ${r.default_branch}`; }
    catch (e) { out.textContent = "❌ " + e.message; }
  };
  $("#pNow").onclick = async () => {
    out.textContent = "Публикую… На быстром интернете — до минуты, через мобильный интернет и VPN — до нескольких минут.";
    $("#pNow").disabled = true;
    try { await save(); await POST("/api/publish/now"); toast("Лента опубликована"); pagePublish(); }
    catch (e) { out.textContent = "❌ " + e.message; $("#pNow").disabled = false; }
  };
}

/* =============================================================== старт */
$("#themeBtn").onclick = () => {
  const root = document.documentElement;
  const dark = root.dataset.theme ? root.dataset.theme === "dark" : matchMedia("(prefers-color-scheme: dark)").matches;
  root.dataset.theme = dark ? "light" : "dark";
  try { localStorage.setItem("hrd-theme", root.dataset.theme); } catch (_) { /* приватный режим */ }
};
try { const t = localStorage.getItem("hrd-theme"); if (t) document.documentElement.dataset.theme = t; } catch (_) { /* приватный режим */ }

function setupReadonly() {
  document.documentElement.classList.add("readonly");
  const b = $("#roBanner");
  b.hidden = false;
  const win = SNAP.window_days ? ` Задачи, логи и журнал решений — за последние ${SNAP.window_days} дн.; повторные решения по одному материалу показаны один раз.` : "";
  b.textContent = `📄 Версия для просмотра — данные от ${fmtTime(SNAP.generated_at, true)}.${win} Запуск сбора, проверка источников и правки доступны в рабочей версии дайджеста.`;
  document.addEventListener("click", (e) => {
    const a = e.target.closest("a[href]");
    if (!a) return;
    const href = a.getAttribute("href");
    if (href === "/" || href === "/admin") {
      e.preventDefault();
      if (href === "/") window.parent.postMessage({ hrd: "feed" }, "*");
      else location.hash = "#/";
    }
  });
}

(async () => {
  await waitSnapshot();
  if (SNAP) setupReadonly();
  try { await loadMeta(); } catch (_) { /* покажем ошибку на странице */ }
  refreshQueue();
  setInterval(() => { if (!document.hidden) refreshQueue(); }, 5000);
  router();
})();
