import { useEffect, useMemo, useState } from "react";
import { Link, useLocation, useSearch } from "wouter";
import { ArrowLeft, ArrowRight, Compass, ExternalLink, Search } from "lucide-react";
import { useTranslation } from "@/components/Layout";
import { apiGet, formatApiErrorDetail } from "@/lib/api";
import { DATABASE_PAGE_SIZE } from "@/lib/database-query";
import type { PublicationReference } from "@/lib/date-format";
import { buildFileDetailPath } from "@/lib/navigation";

type IntakeTiming = "new" | "backfill" | "other";
const intakeTimings: IntakeTiming[] = ["new", "backfill", "other"];

interface IntakeEntry {
  url: string;
  title: string;
  title_zh?: string;
  title_en?: string;
  available?: boolean;
  timing: IntakeTiming;
  published_on: string | null;
  publication_reference?: PublicationReference;
  since_baseline: boolean;
}

interface PortalUpdate {
  acquired_on: string;
  description_zh: string;
  description_en: string;
  manual_intake?: boolean;
  ai_discovery?: { materials: { url: string; title: string }[]; partial: boolean };
}

interface SourcePortal {
  portal_key: string;
  url: string;
  title_zh: string;
  title_en: string;
  institution_zh: string;
  institution_en: string;
  overview_zh: string;
  overview_en: string;
  entry_links?: { url: string; title_zh: string; title_en: string }[];
  updates: PortalUpdate[];
}

function useSourcePortals() {
  const { t } = useTranslation();
  const [portals, setPortals] = useState<SourcePortal[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  const [retry, setRetry] = useState(0);

  useEffect(() => {
    let cancelled = false;
    setLoading(true);
    setError("");
    apiGet<{ portals?: SourcePortal[] }>("/api/source-portals")
      .then((result) => {
        if (!cancelled) setPortals(result.portals ?? []);
      })
      .catch((reason) => {
        if (!cancelled) setError(formatApiErrorDetail(reason) || t("source_portals.load_error"));
      })
      .finally(() => {
        if (!cancelled) setLoading(false);
      });
    return () => {
      cancelled = true;
    };
  }, [retry, t]);

  return { portals, loading, error, retryLoad: () => setRetry((value) => value + 1) };
}

function localized(lang: string, zh: string, en: string) {
  return lang === "zh" ? zh : en;
}

function intakeTitle(entry: IntakeEntry, lang: string) {
  return (lang === "zh" ? entry.title_zh : entry.title_en) || entry.title;
}

function observationDescription(update: PortalUpdate, lang: string) {
  if (lang === "zh") {
    return update.description_zh
      .replace(/^新发现(\d+)份AI资料(?=：)/, "发现 $1 条 AI 资料线索")
      .replace(/^未发现新的AI资料。/, "未发现新的 AI 资料线索。");
  }
  return update.description_en
    .replace(/^Found (\d+) new AI material(s?)(?=:)/, "Found $1 AI resource lead$2")
    .replace(/^No new AI materials were found\./, "No new AI resource leads were found.");
}

function formatDate(value: string, lang: string) {
  const [year, month, day] = value.split("-").map(Number);
  return new Intl.DateTimeFormat(lang === "zh" ? "zh-CN" : "en-US", {
    year: "numeric",
    month: "short",
    day: "numeric",
    timeZone: "UTC",
  }).format(new Date(Date.UTC(year, month - 1, day)));
}

function PortalObservation({ update, intake = [] }: { update: PortalUpdate; intake?: IntakeEntry[] }) {
  const { lang, t } = useTranslation();
  const description = observationDescription(update, lang);
  const discovery = update.ai_discovery;
  const materials = discovery?.materials ?? [];
  const collected = new Map(intake.filter((entry) => entry.available).map((entry) => [entry.url, entry]));
  const publicText = (discovery ? description.split("\n").slice(1).join("\n") : description).trim();
  const firstLine = publicText.split("\n", 1)[0];
  const preview = firstLine.length > 160 ? `${firstLine.slice(0, 160).trimEnd()}…` : firstLine;
  const hasFullSummary = preview !== publicText;
  return (
    <div className="mt-1 break-words text-sm leading-relaxed">
      {discovery && materials.length === 0 && <p>{t("source_portals.ai_none")}</p>}
      {preview && <p>{preview}</p>}
      {discovery?.partial && <p className="text-muted-foreground">{t("source_portals.ai_partial")}</p>}
      {(materials.length > 0 || hasFullSummary) && (
        <details data-testid={materials.length > 0 ? "source-portal-ai-details" : "source-portal-summary-details"}>
          <summary className="min-h-[44px] cursor-pointer rounded-sm py-2 font-medium text-primary focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-primary">
            {materials.length > 0
              ? t("source_portals.ai_details", { count: materials.length })
              : t("source_portals.full_summary")}
          </summary>
          {materials.length > 0 && (
            <ul className="ml-4 list-disc space-y-1 pb-1 pl-4">
              {materials.map((material) => {
                const entry = collected.get(material.url);
                const className = "text-primary underline underline-offset-2";
                return (
                  <li key={material.url} className="[overflow-wrap:anywhere]">
                    {entry ? (
                      <Link href={buildFileDetailPath(entry.url, dailyHref(update.acquired_on))} className={className}>
                        {intakeTitle(entry, lang)}
                      </Link>
                    ) : (
                      <a href={material.url} className={className}>{material.title}</a>
                    )}
                  </li>
                );
              })}
            </ul>
          )}
          {hasFullSummary && <p className="whitespace-pre-line">{publicText}</p>}
        </details>
      )}
    </div>
  );
}

function PortalTimeline({ updates }: { updates: PortalUpdate[] }) {
  const { lang, t } = useTranslation();

  if (!updates.length) {
    return (
      <p className="mt-2 text-sm leading-relaxed text-muted-foreground" data-testid="source-portal-no-updates">
        {t("source_portals.no_updates")}
      </p>
    );
  }

  return (
    <>
      <p className="mt-2 text-xs text-muted-foreground">{t("source_portals.activity_dates")}</p>
      <ol className="mt-4 divide-y divide-border" data-testid="source-portal-activity">
        {updates.map((update) => (
          <li key={update.acquired_on} className="min-w-0 py-3" data-testid="source-portal-activity-day">
            <time dateTime={update.acquired_on} className="text-sm font-semibold">
              {formatDate(update.acquired_on, lang)}
            </time>
            <PortalObservation update={update} />
          </li>
        ))}
      </ol>
    </>
  );
}

function portalListHref(query: string, page: number) {
  const params = new URLSearchParams();
  if (query) params.set("query", query);
  if (page > 1) params.set("page", String(page));
  if (!params.size) params.set("view", "sources");
  const suffix = params.toString();
  return suffix ? `/source-portals?${suffix}` : "/source-portals";
}

function portalDetailHref(portalKey: string, query: string, page: number) {
  const suffix = portalListHref(query, page).split("?")[1];
  return `/source-portals/${encodeURIComponent(portalKey)}${suffix ? `?${suffix}` : ""}`;
}

function dailyHref(day: string) {
  return day ? `/source-portals?day=${encodeURIComponent(day)}` : "/source-portals";
}

function SourceDailyCollection({ portals }: { portals: SourcePortal[] }) {
  const { lang, t } = useTranslation();
  const [, navigate] = useLocation();
  const requestedDay = new URLSearchParams(useSearch()).get("day");
  const days = useMemo(
    () => [...new Set(portals.flatMap((portal) => portal.updates.map((update) => update.acquired_on)))].sort().reverse(),
    [portals],
  );
  const day = requestedDay && days.includes(requestedDay) ? requestedDay : days[0];
  const [result, setResult] = useState<{ day: string; intake?: Record<string, IntakeEntry[]> }>();
  const [retry, setRetry] = useState(0);
  useEffect(() => {
    if (!day) return;
    let cancelled = false;
    setResult(undefined);
    apiGet<{ intake: Record<string, IntakeEntry[]> }>(`/api/source-portals/daily?day=${encodeURIComponent(day)}`)
      .then(({ intake }) => { if (!cancelled) setResult({ day, intake }); })
      .catch(() => { if (!cancelled) setResult({ day }); });
    return () => { cancelled = true; };
  }, [day, retry]);

  if (!day) return <p className="text-sm text-muted-foreground">{t("source_portals.no_updates")}</p>;
  const loadingIntake = result?.day !== day;
  const intake = loadingIntake ? undefined : result.intake;

  return (
    <section className="space-y-4" aria-label={t("source_portals.daily")} data-testid="source-portals-daily">
      <div className="flex flex-wrap items-center gap-2">
        <label htmlFor="source-daily-date" className="text-sm font-medium">{t("source_portals.collection_day")}</label>
        <select id="source-daily-date" value={day} className="min-h-[44px] max-w-full rounded-lg border border-border bg-card px-3 text-sm"
          onChange={(event) => navigate(dailyHref(event.target.value))}>
          {days.map((value) => <option key={value} value={value}>{formatDate(value, lang)}</option>)}
        </select>
      </div>
      <p className="text-xs text-muted-foreground">{t("source_portals.recent_rule")}</p>
      {loadingIntake ? (
        <p className="text-sm text-muted-foreground" role="status">{t("source_portals.loading_intake")}</p>
      ) : !intake ? (
        <SourcePortalError error={t("source_portals.intake_error")} onRetry={() => setRetry((value) => value + 1)} />
      ) : null}
      <ul key={day} className="divide-y divide-border rounded-xl border border-border bg-card">
        {portals.flatMap((portal) => {
          const update = portal.updates.find((item) => item.acquired_on === day);
          if (!update) return [];
          const entries = intake?.[portal.portal_key] ?? [];
          const grouped = intakeTimings.map((timing) => [timing, entries.filter((entry) => entry.timing === timing)] as const);
          return (
            <li key={portal.portal_key} className="min-w-0 p-4" data-testid="source-daily-row">
              <h2 className="break-words text-base font-semibold">
                <Link className="text-primary hover:underline" href={`/source-portals/${encodeURIComponent(portal.portal_key)}?day=${encodeURIComponent(day)}`}>
                  {localized(lang, portal.title_zh, portal.title_en)}
                </Link>
              </h2>
              {!update.manual_intake && (
                <p className="mt-1 text-sm text-muted-foreground">{t("source_portals.catalog_checked")}</p>
              )}
              {(!loadingIntake || !update.ai_discovery?.materials.length) && (
                <PortalObservation update={update} intake={entries} />
              )}
              {intake && !entries.length ? (
                <p className="mt-2 text-sm text-muted-foreground">{t("source_portals.no_intake")}</p>
              ) : null}
              {entries.length > 0 && (
                <details className="mt-2" data-testid="source-daily-intake">
                  <summary className="min-h-[44px] cursor-pointer py-2 text-sm font-medium text-primary">
                    {grouped.map(([timing, items]) => t(`source_portals.intake_${timing}`, { count: items.length })).join(" · ")}
                  </summary>
                  {grouped.map(([timing, items]) => items.length > 0 && (
                    <div key={timing} className="space-y-1 pb-3 text-sm">
                      <h3 className="font-medium">{t(`source_portals.intake_${timing}`, { count: items.length })}</h3>
                      <ul className="ml-5 list-disc space-y-1">
                        {items.map((entry) => (
                          <li key={entry.url} className="[overflow-wrap:anywhere]">
                            <Link className="text-primary underline underline-offset-2" href={buildFileDetailPath(entry.url, dailyHref(day))}>
                              {intakeTitle(entry, lang)}
                            </Link>
                            {(entry.published_on || entry.publication_reference) && (
                              <span className="ml-2 text-xs text-muted-foreground">
                                {entry.published_on || entry.publication_reference?.value}
                                {!entry.published_on && <span className="ml-1 rounded border px-1">{t("db.publication_estimated")}</span>}
                              </span>
                            )}
                            {entry.since_baseline && <span className="ml-2 text-xs text-muted-foreground">{t("source_portals.after_baseline")}</span>}
                          </li>
                        ))}
                      </ul>
                    </div>
                  ))}
                </details>
              )}
            </li>
          );
        })}
      </ul>
    </section>
  );
}

function parsePage(search: string) {
  const rawPage = Number(new URLSearchParams(search).get("page") || "1");
  return Number.isSafeInteger(rawPage) && rawPage > 0 ? rawPage : 1;
}

function SourcePortalError({ error, onRetry }: { error: string; onRetry: () => void }) {
  const { t } = useTranslation();
  return (
    <div className="flex flex-col gap-3 rounded-xl border border-destructive/30 bg-destructive/10 p-4 text-sm text-destructive sm:flex-row sm:items-center sm:justify-between" role="alert" data-testid="source-portals-error">
      <span>{t("source_portals.load_error")}: {error}</span>
      <button type="button" className="min-h-[44px] shrink-0 self-start underline sm:self-auto" onClick={onRetry}>
        {t("common.refresh")}
      </button>
    </div>
  );
}

function SourcePortalsLoading() {
  return (
    <div className="space-y-3" role="status" aria-live="polite" aria-busy="true" data-testid="source-portals-loading">
      {[...Array(5)].map((_, index) => <div key={index} className="h-24 rounded-xl bg-muted animate-pulse" />)}
    </div>
  );
}

export default function SourcePortals() {
  const { lang, t } = useTranslation();
  const { portals, loading, error, retryLoad } = useSourcePortals();
  const search = useSearch();
  const [, navigate] = useLocation();
  const params = new URLSearchParams(search);
  const browsing = params.get("view") === "sources" || params.has("query") || params.has("page");
  const query = params.get("query") || "";
  const requestedPage = parsePage(search);

  const filteredPortals = useMemo(() => {
    const normalizedQuery = query.trim().toLocaleLowerCase();
    if (!normalizedQuery) return portals;
    return portals.filter((portal) => [
      portal.title_zh,
      portal.title_en,
      portal.institution_zh,
      portal.institution_en,
      portal.overview_zh,
      portal.overview_en,
    ].some((value) => value.toLocaleLowerCase().includes(normalizedQuery)));
  }, [portals, query]);

  const pageCount = Math.max(1, Math.ceil(filteredPortals.length / DATABASE_PAGE_SIZE));
  const page = Math.min(requestedPage, pageCount);
  const pagePortals = filteredPortals.slice((page - 1) * DATABASE_PAGE_SIZE, page * DATABASE_PAGE_SIZE);

  return (
    <div className="space-y-6">
      <div>
        <h1 className="text-2xl sm:text-3xl font-serif font-bold tracking-tight" data-testid="source-portals-title">
          {t("source_portals.title")}
        </h1>
        <p className="mt-1.5 max-w-2xl text-sm leading-relaxed text-muted-foreground">
          {t("source_portals.subtitle")}
        </p>
      </div>

      <nav className="flex flex-wrap gap-2" aria-label={t("source_portals.title")}>
        {[[dailyHref(""), !browsing, t("source_portals.daily")], [portalListHref(query, requestedPage), browsing, t("source_portals.browse")]].map(([href, active, label]) => (
          <Link key={String(href)} href={String(href)} aria-current={active ? "page" : undefined}
            className={`inline-flex min-h-[44px] items-center rounded-lg px-3 text-sm font-medium ${active ? "bg-primary text-primary-foreground" : "border border-border text-primary"}`}>
            {label}
          </Link>
        ))}
      </nav>
      {!browsing ? (
        error ? <SourcePortalError error={error} onRetry={retryLoad} />
          : loading ? <SourcePortalsLoading /> : <SourceDailyCollection portals={portals} />
      ) : <>
      <div className="rounded-xl border border-border bg-card p-4">
        <label htmlFor="input-source-portal-search" className="mb-1 block text-xs font-medium text-muted-foreground">
          {t("source_portals.search_label")}
        </label>
        <div className="relative">
          <Search className="pointer-events-none absolute left-3 top-1/2 h-4 w-4 -translate-y-1/2 text-muted-foreground" aria-hidden="true" />
          <input
            id="input-source-portal-search"
            type="search"
            value={query}
            onChange={(event) => navigate(portalListHref(event.target.value, 1), { replace: true })}
            placeholder={t("source_portals.search_placeholder")}
            className="min-h-[44px] w-full rounded-lg border border-border bg-background py-2 pl-9 pr-3 text-sm focus:outline-none focus:ring-2 focus:ring-primary/30"
            data-testid="input-source-portal-search"
          />
        </div>
      </div>

      {error && <SourcePortalError error={error} onRetry={retryLoad} />}

      {loading ? (
        <SourcePortalsLoading />
      ) : error ? null : portals.length === 0 ? (
        <div className="rounded-xl border border-dashed border-border bg-card p-10 text-center" data-testid="source-portals-empty">
          <Compass className="mx-auto mb-3 h-12 w-12 text-muted-foreground/40" aria-hidden="true" />
          <p className="font-medium text-muted-foreground">{t("source_portals.empty")}</p>
        </div>
      ) : filteredPortals.length === 0 ? (
        <div className="rounded-xl border border-dashed border-border bg-card p-10 text-center" data-testid="source-portals-no-results">
          <p className="font-medium text-muted-foreground">{t("source_portals.no_results")}</p>
        </div>
      ) : (
        <>
          <div className="overflow-hidden rounded-xl border border-border bg-card" data-testid="source-portals-list" role="table" aria-label={t("source_portals.title")}>
            <div className="hidden border-b border-border bg-muted/40 sm:block" role="rowgroup">
              <div className="grid grid-cols-[minmax(0,1.1fr)_minmax(9rem,0.9fr)_minmax(12rem,2fr)_minmax(8.5rem,auto)] gap-4 px-5 py-3 text-xs font-medium text-muted-foreground" role="row">
                <span role="columnheader">{t("source_portals.column_title")}</span>
                <span role="columnheader">{t("source_portals.column_institution")}</span>
                <span role="columnheader">{t("source_portals.column_overview")}</span>
                <span role="columnheader" className="text-right">{t("source_portals.column_latest")}</span>
              </div>
            </div>
            <div role="rowgroup">
              {pagePortals.map((portal) => {
                const latestDate = portal.updates[0]?.acquired_on;
                const title = localized(lang, portal.title_zh, portal.title_en);
                const institution = localized(lang, portal.institution_zh, portal.institution_en);
                return (
                  <article key={portal.portal_key} className="grid min-w-0 grid-cols-1 items-start gap-y-1.5 border-b border-border px-4 py-3 last:border-b-0 sm:grid-cols-[minmax(0,1.1fr)_minmax(9rem,0.9fr)_minmax(12rem,2fr)_minmax(8.5rem,auto)] sm:gap-4 sm:px-5" data-testid="source-portal-row" role="row">
                    <div className="min-w-0" role="cell">
                      <h2 className="break-words text-sm font-semibold leading-snug">
                        <Link href={portalDetailHref(portal.portal_key, query, page)} className="rounded-sm text-primary hover:underline focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-primary">
                          {title}
                        </Link>
                      </h2>
                      <p className="mt-1 break-words text-xs text-muted-foreground sm:hidden">{institution}</p>
                    </div>
                    <div className="hidden min-w-0 break-words text-sm text-muted-foreground sm:block" role="cell">{institution}</div>
                    <p className="line-clamp-2 min-w-0 break-words text-sm leading-relaxed text-muted-foreground" role="cell">
                      {localized(lang, portal.overview_zh, portal.overview_en)}
                    </p>
                    <div className="min-w-0 break-words text-xs text-muted-foreground sm:text-right" role="cell">
                      {latestDate ? (
                        <>
                          <span className="sm:hidden">{t("source_portals.latest_update")}: </span>
                          <time dateTime={latestDate} className="whitespace-nowrap">{formatDate(latestDate, lang)}</time>
                        </>
                      ) : t("source_portals.no_updates_yet")}
                    </div>
                  </article>
                );
              })}
            </div>
          </div>

          {pageCount > 1 && (
            <nav className="flex flex-col items-center justify-between gap-2 rounded-xl border border-border bg-card px-4 py-2 sm:flex-row" aria-label={t("source_portals.pagination")} data-testid="source-portals-pagination">
              <Link
                href={portalListHref(query, page - 1)}
                aria-disabled={page <= 1}
                tabIndex={page <= 1 ? -1 : undefined}
                className={`inline-flex min-h-[44px] items-center gap-2 rounded-lg px-3 text-sm font-medium ${page <= 1 ? "pointer-events-none text-muted-foreground/50" : "text-primary hover:bg-primary/5"}`}
                data-testid="source-portals-pagination-previous"
              >
                <ArrowLeft className="h-4 w-4" aria-hidden="true" />
                {t("source_portals.previous_page")}
              </Link>
              <span className="text-sm text-muted-foreground" aria-live="polite" data-testid="source-portals-page-label">
                {t("source_portals.page_label", { page, total: pageCount })}
              </span>
              <Link
                href={portalListHref(query, page + 1)}
                aria-disabled={page >= pageCount}
                tabIndex={page >= pageCount ? -1 : undefined}
                className={`inline-flex min-h-[44px] items-center gap-2 rounded-lg px-3 text-sm font-medium ${page >= pageCount ? "pointer-events-none text-muted-foreground/50" : "text-primary hover:bg-primary/5"}`}
                data-testid="source-portals-pagination-next"
              >
                {t("source_portals.next_page")}
                <ArrowRight className="h-4 w-4" aria-hidden="true" />
              </Link>
            </nav>
          )}
        </>
      )}
      </>}
    </div>
  );
}

export function SourcePortalDetail({ params }: { params?: { portalKey?: string } }) {
  const { lang, t } = useTranslation();
  const { portals, loading, error, retryLoad } = useSourcePortals();
  const search = useSearch();
  const portal = portals.find((item) => item.portal_key === params?.portalKey);
  const query = new URLSearchParams(search);
  const day = query.get("day");
  const backHref = day ? dailyHref(day) : portalListHref(query.get("query") || "", parsePage(search));

  return (
    <div className="space-y-5">
      <Link href={backHref} className="inline-flex min-h-[44px] items-center gap-2 rounded-md text-sm font-medium text-primary hover:underline focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-primary" data-testid="source-portal-back">
        <ArrowLeft className="h-4 w-4" aria-hidden="true" />
        {t(day ? "source_portals.back_to_daily" : "source_portals.back_to_list")}
      </Link>

      {error && <SourcePortalError error={error} onRetry={retryLoad} />}

      {loading ? (
        <SourcePortalsLoading />
      ) : error ? null : !portal ? (
        <div className="rounded-xl border border-dashed border-border bg-card p-8 text-center sm:p-10" data-testid="source-portal-not-found">
          <Compass className="mx-auto mb-3 h-12 w-12 text-muted-foreground/40" aria-hidden="true" />
          <h1 className="text-lg font-semibold">{t("source_portals.not_found_title")}</h1>
          <p className="mt-2 text-sm text-muted-foreground">{t("source_portals.not_found_description")}</p>
        </div>
      ) : (
        <article className="min-w-0 rounded-xl border border-border bg-card p-4 sm:p-6" data-testid="source-portal-detail">
          <header className="min-w-0 border-b border-border pb-5">
            <div className="flex min-w-0 flex-col gap-3 sm:flex-row sm:items-start sm:justify-between">
              <div className="min-w-0">
                <h1 className="break-words text-xl font-serif font-bold leading-snug sm:text-2xl" data-testid="source-portal-detail-title">
                  {localized(lang, portal.title_zh, portal.title_en)}
                </h1>
                <p className="mt-1 break-words text-sm text-muted-foreground">
                  {localized(lang, portal.institution_zh, portal.institution_en)}
                </p>
              </div>
              {portal.entry_links?.length ? (
                <div className="flex min-w-0 flex-col gap-2">
                  {portal.entry_links.map((entry) => (
                    <a key={entry.url} href={entry.url} target="_blank" rel="noreferrer"
                      className="inline-flex min-h-[44px] max-w-full items-center gap-2 self-start rounded-lg border border-border px-3 py-2 text-sm text-primary hover:bg-primary/5 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-primary"
                      data-testid="source-portal-entry-link">
                      <ExternalLink className="h-4 w-4 shrink-0" aria-hidden="true" />
                      <span className="break-words">{localized(lang, entry.title_zh, entry.title_en)}</span>
                    </a>
                  ))}
                </div>
              ) : portal.url ? (
                <a
                  href={portal.url}
                  target="_blank"
                  rel="noreferrer"
                  className="inline-flex min-h-[44px] max-w-full items-center gap-2 self-start break-all rounded-lg border border-border px-3 py-2 text-sm text-primary hover:bg-primary/5 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-primary"
                  aria-label={`${t("source_portals.open_source")} ${localized(lang, portal.title_zh, portal.title_en)}`}
                  data-testid="source-portal-original-link"
                >
                  <ExternalLink className="h-4 w-4 shrink-0" aria-hidden="true" />
                  <span className="break-all">{portal.url}</span>
                </a>
              ) : null}
            </div>
            <p className="mt-4 break-words text-sm leading-relaxed text-muted-foreground">
              {localized(lang, portal.overview_zh, portal.overview_en)}
            </p>
          </header>

          <section className="pt-5" aria-label={t("source_portals.updates")}>
            <h2 className="text-base font-semibold">{t("source_portals.updates")}</h2>
            <PortalTimeline updates={portal.updates} />
          </section>
        </article>
      )}
    </div>
  );
}
