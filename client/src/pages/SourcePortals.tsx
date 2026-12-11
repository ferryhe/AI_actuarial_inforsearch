import { useEffect, useMemo, useState } from "react";
import { Link, useLocation, useSearch } from "wouter";
import { ArrowLeft, ArrowRight, Compass, ExternalLink, Search } from "lucide-react";
import { useTranslation } from "@/components/Layout";
import { apiGet, formatApiErrorDetail } from "@/lib/api";
import { formatDateTime } from "@/lib/date-format";
import { DATABASE_PAGE_SIZE } from "@/lib/database-query";
import { buildFileDetailPath } from "@/lib/navigation";

interface PortalUpdate {
  acquired_on: string;
  description_zh: string;
  description_en: string;
  ai_discovery?: { materials: { url: string; title: string }[]; partial: boolean };
}

interface PortalIntakeUpdate {
  acquired_on: string;
  new_count: number;
  backfill_count: number;
  other_count: number;
  files: {
    url: string;
    title: string;
    first_seen?: string;
    timing: "new" | "backfill" | "other";
    published_on: string | null;
    available?: boolean;
  }[];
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
  intake_updates?: PortalIntakeUpdate[];
  catalog_runs?: PortalCatalogRun[];
}

interface PortalCatalogRun {
  run_id: string;
  site_id: string;
  date_local: string;
  baseline: string;
  reason: string | null;
  history_remaining: number | null;
  history_cursor: string | null;
  request_count: number;
  request_limit: number;
  progress?: { changed: { finished: number }; history: { finished: number } };
  discoveries: { url: string; parent_url?: string; title?: string; change: string; kind: string }[];
  stops: { url: string; reason?: string; http_status?: number }[];
  originals: {
    url: string; event: string; lane?: string; relation_role?: string; material_id?: string; version_id?: string;
    observed_on?: string; observation_run_id?: string;
    targets: Record<string, { first_seen_local_date?: string; version_first_seen?: string; ack_received_at?: string; status: string; material_status: string; timing?: string; confirmed_first_seen?: { first_seen_local_date?: string; version_first_seen?: string }; backlog_write?: { phase: "daily_backlog" | "backlog"; execution_id: string }; intake_run_pending?: boolean }>;
  }[];
  targets: Record<string, { material_id: string; timing: "new" | "backfill" | "other" }[]>;
  target_intake_status?: Record<string, "complete" | "pending" | "not_recorded">;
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
    apiGet<{ portals?: SourcePortal[]; other_intake_updates?: PortalIntakeUpdate[] }>("/api/source-portals")
      .then((result) => {
        if (cancelled) return;
        const cards = result.portals || [];
        if (result.other_intake_updates?.length) {
          setPortals([...cards, {
            portal_key: "other-intake",
            url: "",
            title_zh: "其他来源",
            title_en: "Other Sources",
            institution_zh: "资料库",
            institution_en: "Library",
            overview_zh: "来自其他渠道或来源待确认的入库记录。",
            overview_en: "Intake from other channels and sources awaiting attribution.",
            updates: [],
            intake_updates: result.other_intake_updates,
          }]);
        } else {
          setPortals(cards);
        }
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

function intakeCounts(update: PortalIntakeUpdate, t: ReturnType<typeof useTranslation>["t"]) {
  return [
    t("source_portals.new_count", { count: update.new_count }),
    t("weekly.backfill_count", { count: update.backfill_count }),
    t("weekly.other_intake_count", { count: update.other_count }),
  ].join(" · ");
}

function PortalObservation({ update }: { update: PortalUpdate }) {
  const { lang, t } = useTranslation();
  const description = observationDescription(update, lang);
  const discovery = update.ai_discovery;
  const label = <span className="mr-2 font-medium">{t("source_portals.observation_label")}</span>;
  if (!discovery) {
    return <p className="mt-1 break-words text-sm leading-relaxed">{label}{" "}{description}</p>;
  }
  const { materials, partial } = discovery;
  const directory = description.split("\n").slice(1).join("\n");
  return (
    <div className="mt-1 break-words text-sm leading-relaxed">
      <p>{label}{materials.length === 0 && t("source_portals.ai_none")}</p>
      {materials.length > 0 && (
        <details className="group" data-testid="source-portal-ai-details">
          <summary className="min-h-[44px] cursor-pointer rounded-sm py-2 font-medium text-primary focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-primary">
            {t("source_portals.ai_details", { count: materials.length })}
            <span className="ml-4 line-clamp-1 font-normal text-muted-foreground group-open:hidden">
              {materials.slice(0, 3).map((material) => material.title).join(" · ")}
            </span>
          </summary>
          <ul className="ml-4 list-disc space-y-1 pb-1 pl-4">
            {materials.map((material) => (
              <li key={material.url} className="[overflow-wrap:anywhere]">
                <a href={material.url} className="text-primary underline underline-offset-2">{material.title}</a>
              </li>
            ))}
          </ul>
        </details>
      )}
      {partial && <p className="text-muted-foreground">{t("source_portals.ai_partial")}</p>}
      {directory && <p className="whitespace-pre-line">{directory}</p>}
    </div>
  );
}

function PortalTimeline({ portal, returnPath }: { portal: SourcePortal; returnPath: string }) {
  const { lang, t } = useTranslation();
  const observations = new Map(portal.updates.map((update) => [update.acquired_on, update]));
  const intakeByDay = new Map((portal.intake_updates || []).map((update) => [update.acquired_on, update]));
  const runsByDay = new Map<string, PortalCatalogRun[]>();
  for (const run of portal.catalog_runs || []) {
    const runs = runsByDay.get(run.date_local);
    if (runs) runs.push(run);
    else runsByDay.set(run.date_local, [run]);
  }
  const days = [...new Set([...observations.keys(), ...intakeByDay.keys(), ...runsByDay.keys()])].sort().reverse();

  if (!days.length) {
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
        {days.map((day) => {
          const observation = observations.get(day);
          const intake = intakeByDay.get(day);
          const count = intake?.files.length ?? 0;
          return (
            <li key={day} className="min-w-0 py-3" data-testid="source-portal-activity-day">
              <time dateTime={day} className="text-sm font-semibold">{formatDate(day, lang)}</time>
              {observation && <PortalObservation update={observation} />}
              <p className="mt-1 text-xs text-muted-foreground">
                {t("source_portals.intake_total", { count })}
                {intake ? " · " + intakeCounts(intake, t) : null}
              </p>
              {intake && count > 0 ? (
                <details className="mt-1" data-testid="source-portal-intake-details">
                  <summary className="min-h-[44px] cursor-pointer rounded-sm py-3 text-sm font-medium text-primary focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-primary">
                    {t("source_portals.intake_details", { count })}
                  </summary>
                  <ul className="space-y-2 pb-1">
                    {intake.files.map((file) => (
                      <li key={file.url + " " + (file.first_seen ?? "")} className="flex flex-wrap items-baseline justify-between gap-x-3 gap-y-1 text-sm">
                        {file.available === false ? (
                          <span className="min-w-0 [overflow-wrap:anywhere]">{file.title}</span>
                        ) : (
                          <Link href={buildFileDetailPath(file.url, returnPath)} className="min-w-0 text-primary [overflow-wrap:anywhere] hover:underline">
                            {file.title}
                          </Link>
                        )}
                        <span className="text-xs text-muted-foreground">
                          {t("source_portals.intake_" + file.timing)}{file.published_on ? " · " + file.published_on : ""}
                        </span>
                      </li>
                    ))}
                  </ul>
                </details>
              ) : null}
              {runsByDay.get(day)?.map((run) => <PortalCatalogDetails key={run.run_id} run={run} />)}
            </li>
          );
        })}
      </ol>
    </>
  );
}

function PortalCatalogDetails({ run }: { run: PortalCatalogRun }) {
  const { lang, t } = useTranslation();
  const discoveries = [...new Map(run.discoveries.filter((item) => item.change === "new_url" || item.change === "initial").map((item) => [item.url, item])).values()];
  const pages = discoveries.filter((item) => item.kind === "page").length;
  const files = discoveries.length - pages;
  const sharedRotation = run.site_id === "soa";
  const sharedLabel = t("source_portals.catalog_soa_shared");
  const remaining = t("weekly.catalog_history").replace("{count}", String(run.history_remaining ?? t("weekly.catalog_unknown")));
  const progress = run.progress ? t("source_portals.catalog_progress", {
    recent: run.progress.changed.finished, history: run.progress.history.finished,
  }) : null;
  const cursor = run.history_cursor ? `${t("source_portals.catalog_cursor")} · ${run.history_cursor}` : null;
  return (
    <details className="mt-2 min-w-0" data-testid="source-portal-catalog-run">
      <summary className="cursor-pointer py-2 text-sm font-medium text-primary">
        {t("source_portals.collection_run")} · {t(`weekly.catalog_baseline_${run.baseline}`)}
        {run.reason ? ` · ${t(`source_portals.catalog_reason_${run.reason}`)}` : null}
      </summary>
      <div className="space-y-1 text-xs [overflow-wrap:anywhere]">
        <p>{run.site_id} · <code>{run.run_id}</code> · HTTP {run.request_count}/{run.request_limit}</p>
        {sharedRotation ? (
          <div role="group" aria-label={sharedLabel} className="space-y-1 rounded-md border border-border px-2 py-1">
            <p className="font-medium">{sharedLabel}</p>
            <p>{remaining}</p>
            {progress ? <p>{progress}</p> : null}
            {cursor ? <p>{cursor}</p> : null}
          </div>
        ) : null}
        <p>{t("source_portals.catalog_discoveries", { pages, files })}{sharedRotation ? null : ` · ${remaining}`}</p>
        {!sharedRotation && progress ? <p>{progress}</p> : null}
        {Object.entries(run.targets).map(([target, rows]) => {
          const status = run.target_intake_status?.[target];
          const unrecorded = status === "not_recorded"
            || (!status && (run.reason === "unrecorded" || run.reason === "readback"));
          const attributionPending = run.originals.some((item) => item.targets[target]?.intake_run_pending);
          const pending = t(attributionPending ? "source_portals.catalog_reason_attribution" : "source_portals.catalog_reason_readback");
          const counts = `${t("weekly.first_material_count").replace("{count}", String(rows.length))} · ${t("weekly.material_breakdown")
            .replace("{recent}", String(rows.filter((row) => row.timing === "new").length))
            .replace("{history}", String(rows.filter((row) => row.timing === "backfill").length))
            .replace("{pending}", String(rows.filter((row) => row.timing === "other").length))}`;
          return (
            <p key={target}>
              {t(`weekly.catalog_${target}`)} · {rows.length === 0 && unrecorded
                ? t("weekly.catalog_baseline_not_recorded")
                : status === "pending" ? (rows.length ? `${counts} · ${pending}` : pending) : counts}
            </p>
          );
        })}
        <ul className="space-y-1">
          {!sharedRotation && cursor ? <li>{cursor}</li> : null}
          {run.stops.map((item) => <li key={item.url}>
            {t("weekly.catalog_stop")} · <a href={item.url}>{item.url}</a>
            {item.reason ? ` · ${t(`source_portals.catalog_reason_${item.reason}`)}` : null}
            {item.http_status ? ` (HTTP ${item.http_status})` : null}
          </li>)}
          {run.discoveries.map((item, index) => <li key={`${item.url}-${index}`}>{t(`weekly.catalog_change_${item.change}`)} · <a href={item.url}>{item.title || item.url}</a></li>)}
          {run.originals.map((item, index) => (
            <li key={`${item.url}-${index}`}>
              {t(`weekly.catalog_event_${item.event === "supplement" ? item.relation_role === "introduction" ? "supplement_page" : "supplement_pdf" : item.event}`)} · <a href={item.url}>{item.url}</a>
              {item.material_id ? ` · #${item.material_id}` : null}
              {item.lane ? ` · ${t(`weekly.catalog_lane_${item.lane}`)}` : null}
              {item.observed_on ? <p className="text-muted-foreground">
                {t("source_portals.catalog_original_observation")} {formatDate(item.observed_on, lang)} · <code>{item.observation_run_id}</code>
              </p> : null}
              {Object.entries(item.targets).map(([target, ack]) => {
                const original = ack.version_first_seen ?? ack.confirmed_first_seen?.version_first_seen;
                const previous = ack.confirmed_first_seen?.first_seen_local_date;
                return <p key={target} className="text-muted-foreground">
                  {t(`weekly.catalog_${target}`)} · {ack.first_seen_local_date ? `${t("weekly.catalog_first_seen")} ${formatDate(ack.first_seen_local_date, lang)} · ${t(`weekly.catalog_timing_${ack.timing || "other"}`)}` : t("weekly.catalog_pending")}
                  {previous ? ` · ${t("weekly.catalog_confirmed_first_seen")} ${formatDate(previous, lang)}` : null}
                  {original ? ` · ${t("weekly.catalog_version_first_seen")} ${formatDateTime(original, lang, { year: "numeric", month: "short", day: "numeric", timeZone: "America/New_York" })}`
                    : ack.status === "acknowledged" ? ` · ${t("weekly.catalog_version_first_seen_unknown")}` : null}
                  {ack.ack_received_at ? ` · ${t("source_portals.catalog_ack_time")} ${ack.ack_received_at}` : null}
                  {ack.intake_run_pending ? ` · ${t("source_portals.catalog_reason_attribution")}` : null}
                  {ack.backlog_write ? <> · {t(`source_portals.catalog_${ack.backlog_write.phase}`)} <code>{ack.backlog_write.execution_id}</code></> : null}
                </p>;
              })}
            </li>
          ))}
        </ul>
      </div>
    </details>
  );
}

function portalListHref(query: string, page: number) {
  const params = new URLSearchParams();
  if (query) params.set("query", query);
  if (page > 1) params.set("page", String(page));
  const suffix = params.toString();
  return suffix ? `/source-portals?${suffix}` : "/source-portals";
}

function portalDetailHref(portalKey: string, query: string, page: number) {
  const suffix = portalListHref(query, page).split("?")[1];
  return `/source-portals/${encodeURIComponent(portalKey)}${suffix ? `?${suffix}` : ""}`;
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
                const latestIntake = portal.intake_updates?.[0];
                const latestDate = [...portal.updates.map((update) => update.acquired_on),
                  ...(latestIntake ? [latestIntake.acquired_on] : []),
                  ...(portal.catalog_runs?.map((run) => run.date_local) || [])]
                  .sort((left, right) => right.localeCompare(left))[0];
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
                          {latestIntake ? (
                            <p className="mt-1 leading-relaxed" data-testid="source-portal-intake-counts">
                              {latestIntake.acquired_on !== latestDate ? (
                                <time className="block" dateTime={latestIntake.acquired_on}>
                                  {formatDate(latestIntake.acquired_on, lang)}
                                </time>
                              ) : null}
                              {intakeCounts(latestIntake, t)}
                            </p>
                          ) : null}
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
    </div>
  );
}

export function SourcePortalDetail({ params }: { params?: { portalKey?: string } }) {
  const { lang, t } = useTranslation();
  const { portals, loading, error, retryLoad } = useSourcePortals();
  const search = useSearch();
  const portal = portals.find((item) => item.portal_key === params?.portalKey);
  const returnPath = useLocation()[0] + (search ? `?${search}` : "");
  const backHref = portalListHref(
    new URLSearchParams(search).get("query") || "",
    parsePage(search),
  );

  return (
    <div className="space-y-5">
      <Link href={backHref} className="inline-flex min-h-[44px] items-center gap-2 rounded-md text-sm font-medium text-primary hover:underline focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-primary" data-testid="source-portal-back">
        <ArrowLeft className="h-4 w-4" aria-hidden="true" />
        {t("source_portals.back_to_list")}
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
            <PortalTimeline key={portal.portal_key} portal={portal} returnPath={returnPath} />
          </section>
        </article>
      )}
    </div>
  );
}
