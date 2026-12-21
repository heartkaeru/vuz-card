"use client";

import { useEffect, useState } from "react";
import { api, errorText, type Fact, type ResearchRun } from "@/lib/api";
import "./project-catalog.css";

type Source = "university" | "sber";
type Tab = Source | "approved";
type Item = {
  title: string; stale?: boolean; type?: string; description?: string; direction?: string; direction_inferred?: boolean;
  period?: string; status?: string; parent_project?: string; partners?: string[]; duration?: string;
  url?: string; source_url?: string; source_urls?: string[]; collected_at?: string;
};
type Catalog = Partial<Record<Source, { items: Item[]; warnings: string[]; stale: boolean; checked_at: string }>> & { updating?: Source[] };
type Row = Item & { facts?: Fact[]; program?: string; role?: string };
const labels = { approved: "Подтверждено", university: "Найдено на сайте", sber: "Каталог Сбера" };

function normalized(text: string) {
  return text.normalize("NFKC").toLowerCase().replace(/ё/g, "е").replace(/[«»„“”"]/g, "")
    .replace(/\s+/g, " ").trim().replace(/^проект\s+(?=\S)/, "");
}

function approvedRows(run: ResearchRun | null): Row[] {
  if (!run) return [];
  const retired = new Set(run.retired_fact_ids);
  const groups = new Map<string, Fact[]>();
  const current = new Map([...(run.baseline_facts ?? []), ...run.facts].map(f => [f.fact_id, f]));
  for (const f of current.values()) {
    if (f.subject.entity_kind !== "project" || !f.subject.entity_name || retired.has(f.fact_id)
      || f.verification_status !== "verified" || f.validation_status !== "passed" || f.issues.length) continue;
    const key = normalized(f.subject.entity_name);
    const group = groups.get(key) ?? [];
    group.push(f);
    groups.set(key, group);
  }
  return Array.from(groups.values(), facts => {
    const values = (field: string) => [...new Set(facts.filter(f => f.field === "project." + field).map(f => f.value))];
    return { title: values("name")[0] || facts[0].subject.entity_name!, facts,
      description: values("description").join(" · "), status: values("status").join(" · "),
      direction: values("direction").join(" · "), period: values("period").join(" · "),
      program: values("program").join(" · "), role: values("role").join(" · "), partners: values("partner") };
  });
}

function date(value?: string) {
  return value && !isNaN(Date.parse(value)) ? new Date(value).toLocaleString("ru-RU", { dateStyle: "short", timeStyle: "short" }) : "";
}

function Project({ row }: { row: Row }) {
  const evidence = row.facts?.flatMap(f => f.evidence) ?? [];
  const links = new Map<string, string>();
  function link(url?: string, page?: number | null, collected?: string) {
    if (!url) return;
    try {
      const target = new URL(url);
      if (!["http:", "https:"].includes(target.protocol)) return;
      if (page) target.hash = "page=" + page;
      const label = page ? "PDF · стр. " + page : target.hostname.replace(/^www\./, "");
      links.set(target.href, label + (collected ? " · " + date(collected) : ""));
    } catch { return; }
  }
  for (const e of evidence) link(e.url, e.page_number, e.retrieved_at);
  for (const url of [row.source_url, ...(row.source_urls ?? []), row.url]) link(url);
  const fields = [
    ["Направление", row.direction && row.direction + (row.direction_inferred ? " (по тексту)" : "")],
    ["Статус", row.status], ["Период", row.period],
    ["Длительность", row.duration], ["Основной проект", row.parent_project],
    ["Программа", row.program], ["Роль вуза", row.role], ["Партнёры", row.partners?.join(", ")],
    ["Дата сбора", date(row.collected_at)],
  ];
  const missing = row.facts ? "Не подтверждено" : "Нет данных";
  return <article className="project-entry">
    {row.stale && <small>Из предыдущей выгрузки</small>}
    {row.type && row.type !== "не определён" && <small>{row.type}</small>}
    <h3>{row.title}</h3>
    <p><b>Описание</b> · {row.description || missing}</p>
    <dl>{fields.map(([name, value], i) => (value || i < 3) &&
      <div key={name}><dt>{name}</dt><dd>{value || missing}</dd></div>)}</dl>
    <div className="project-links"><b>Источники</b>{links.size ? [...links].map(([href, label]) =>
      <a key={href} target="_blank" rel="noreferrer" href={href} title={href}>{label} ↗</a>) : "Нет ссылки"}</div>
    {evidence.length > 0 && <details><summary>Цитаты из источников</summary>
      {[...new Set(evidence.map(e => e.quote))].map(q => <blockquote key={q}>{q}</blockquote>)}
    </details>}
  </article>;
}

export function ProjectCatalog({ cardId, run }: { cardId: string; run: ResearchRun | null }) {
  const [tab, setTab] = useState<Tab>("approved");
  const [catalog, setCatalog] = useState<Catalog>({});
  const [query, setQuery] = useState("");
  const [busy, setBusy] = useState(true);
  const [error, setError] = useState("");
  const [reload, setReload] = useState(0);
  const path = "/cards/" + encodeURIComponent(cardId) + "/projects";
  useEffect(() => {
    const abort = new AbortController();
    setBusy(true);
    api<Catalog>(path, { signal: abort.signal }).then(data => {
      if (!abort.signal.aborted) { setCatalog(data); setError(""); }
    }).catch(e => { if (!abort.signal.aborted) setError(e.message === "Not Found"
      ? "Сервер не поддерживает загрузку проектов. Перезапустите сервер CRM." : errorText(e)); })
      .finally(() => { if (!abort.signal.aborted) setBusy(false); });
    return () => abort.abort();
  }, [path, run?.run_id, reload]);
  useEffect(() => {
    if (!catalog.updating?.length || busy || error) return;
    const timer = setTimeout(() => setReload(n => n + 1), 4000);
    return () => clearTimeout(timer);
  }, [catalog, busy, error]);
  async function refresh(source: Source) {
    setBusy(true);
    setError("");
    try { setCatalog(await api<Catalog>(path + "/" + source, { method: "POST" })); }
    catch (e) { setError(errorText(e)); }
    finally { setBusy(false); }
  }
  const approved = approvedRows(run);
  const section = tab === "approved" ? undefined : catalog[tab];
  const rows = tab === "approved" ? approved : section?.items ?? [];
  const matches = rows.filter(r => [r.title, r.parent_project, r.direction, r.description, r.type, r.status]
    .join(" ").toLowerCase().includes(query.trim().toLowerCase()));
  return <section className="content-card project-catalog">
    <h2>Проекты</h2>
    <div className="project-choices">{(Object.keys(labels) as Tab[]).map(key =>
      <button type="button" key={key} aria-pressed={tab === key} onClick={() => { setTab(key); setQuery(""); }}>
        {labels[key]} <b>{key === "approved" ? approved.length : catalog[key]?.items.length ?? "—"}</b>
      </button>)}</div>
    <p>{tab === "approved" ? "Принятые факты из исследования. Исходные карточки доступны в разделе «Найдено на сайте»."
      : tab === "sber" ? "Общий каталог программ и курсов Сбера. Присутствие в каталоге не подтверждает участие вуза."
      : "Записи парсера до проверки. Обновление этого списка не меняет принятые факты."}</p>
    <div className="project-tools">
      <input type="search" aria-label="Поиск по проектам" placeholder="Поиск по названию, описанию или направлению" value={query} onChange={e => setQuery(e.target.value)} />
      {tab !== "approved" && <button type="button" className="button button--primary" disabled={busy || catalog.updating?.includes(tab)} onClick={() => refresh(tab)}>
        {catalog.updating?.includes(tab) ? "Идёт сбор…" : busy ? "Загрузка…" : tab === "sber" ? "Обновить каталог Сбера" : "Обновить проекты вуза"}</button>}
    </div>
    {error && <p role="alert">{error}</p>}
    {section && <small>Последняя проверка · {date(section.checked_at)}</small>}
    {section?.stale && <p role="alert">Часть источников недоступна. Записей из предыдущей выгрузки — {section.items.filter(item => item.stale).length}. Проверьте дату сбора.</p>}
    {!!section?.warnings.length && <details><summary>Замечания при сборе ({section.warnings.length})</summary>
      {section.warnings.map((w,i) => <p key={i}>{w}</p>)}</details>}
    {!matches.length && !busy && (tab === "approved" || !catalog.updating?.includes(tab)) && <p>{query ? "По этому запросу ничего не найдено." : tab === "approved"
      ? "Проверенных проектов пока нет. Откройте раздел «Проверка»." : section ? "Проекты не найдены." : "Нажмите кнопку обновления, чтобы получить записи."}</p>}
    <div className="project-results">{matches.map((row,i) => <Project key={tab + row.title + i} row={row} />)}</div>
  </section>;
}
