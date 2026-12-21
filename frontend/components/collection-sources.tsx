"use client";

import { useState } from "react";
import { api, errorText } from "@/lib/api";

type Sources = {
  pdf: { url: string; collected_at: string; page_count: string; selected: string; blank: string; errors: string;
    pages: {number: number; ocr: boolean; text: string}[] }[];
  news: { url: string; title: string; date: string | null; collected_at: string; snippet: string }[];
};

function collected(value: string) {
  return value && !isNaN(Date.parse(value)) ? new Date(value).toLocaleString("ru-RU") : "дата неизвестна";
}

export function CollectionSources({ runId }: { runId: string }) {
  const [sources, setSources] = useState<Sources | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState("");
  async function load() {
    if (loading || sources) return;
    setLoading(true);
    setError("");
    try { setSources(await api<Sources>("/runs/" + encodeURIComponent(runId) + "/sources")); }
    catch (cause) { setError(errorText(cause)); }
    finally { setLoading(false); }
  }
  return <details className="research-settings" onToggle={e => { if (e.currentTarget.open) void load(); }}>
    <summary>PDF и новости о сотрудничестве со Сбером</summary>
    {loading && <p>Загружаем сохранённые материалы…</p>}
    {error && <p role="alert">{error} <button type="button" className="text-button" onClick={load}>Повторить</button></p>}
    {sources && <>
      <h3>PDF последнего сбора</h3>
      {!sources.pdf.length && <p>В этом сборе нет обработанных PDF.</p>}
      {sources.pdf.map((report, i) => <section key={i}>
        <p><a href={report.url} target="_blank" rel="noreferrer">Открыть оригинал PDF ↗</a> · Получен {collected(report.collected_at)}</p>
        <p>Выбраны страницы {report.selected || "—"} из {report.page_count || "—"}. Раскройте страницу, чтобы сверить текст с оригиналом.</p>
        {report.blank && <p>Страницы без текста — {report.blank}</p>}
        {report.errors && <p>Ошибки распознавания — {report.errors}</p>}
        {report.pages.map(page => <details key={page.number}>
          <summary>Страница {page.number} · {page.ocr ? "Распознана со скана (OCR)" : "Текстовый слой"}</summary>
          <a target="_blank" rel="noreferrer" href={report.url.split("#")[0] + "#page=" + page.number}>Сверить с оригиналом ↗</a>
          <p style={{whiteSpace:"pre-wrap",overflowWrap:"anywhere",maxHeight:320,overflowY:"auto"}}>{page.text}</p>
        </details>)}
      </section>)}
      <h3>Новости о сотрудничестве со Сбером</h3>
      {!sources.news.length && <p>В обработанных источниках подходящих публикаций не найдено.</p>}
      {sources.news.map((item,i) => <article key={i}>
        <a href={item.url} target="_blank" rel="noreferrer">{item.title} ↗</a>
        <p>Публикация · {item.date || "дата неизвестна"} · Получено {collected(item.collected_at)}</p>
        <p>{item.snippet}</p>
      </article>)}
    </>}
  </details>;
}
