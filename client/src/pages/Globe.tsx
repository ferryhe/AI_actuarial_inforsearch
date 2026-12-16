import { useEffect, useState } from "react";
import { Link, useLocation } from "wouter";
import FilePagination from "@/components/FilePagination";
import { useTranslation } from "@/components/Layout";
import GlobeMap from "@/features/globe/GlobeMap";
import { apiGet } from "@/lib/api";
import { categoryDisplayName } from "@/lib/category-labels";
import { buildFileDetailPath, useRawSearchParams } from "@/lib/navigation";

type GlobeData = {
  years: number[];
  year: number | null;
  current_year: number;
  sources: { key: string; name_en: string | null; name_zh: string | null; location: string; count: number }[];
  files: {
    url: string; title: string; title_zh?: string | null; title_en?: string | null;
    source: string; category: string | null; intake_date: string;
  }[];
  total: number;
};

const PAGE_SIZE = 15;
const PERIODS = ["today", "last-7-days", "last-month"];
const FIELD = "min-h-10 w-full min-w-0 rounded-md border border-border bg-background px-3 text-sm text-foreground";
const CONTROL = "min-h-10 rounded-md border border-border px-3 text-sm font-medium transition-colors hover:bg-muted";

export default function Globe() {
  const { t, lang } = useTranslation();
  const [path, navigate] = useLocation();
  const params = useRawSearchParams();
  const [load, setLoad] = useState<{ key: string; data?: GlobeData }>();
  const [categories, setCategories] = useState<string[]>([]);
  const [retry, setRetry] = useState(0);

  const period = PERIODS.find((item) => item === params.get("period"));
  const rawYear = period ? "" : params.get("year") || "";
  const year = /^[1-9]\d{0,3}$/.test(rawYear) ? rawYear : "";
  const rawLocation = params.get("location") || "";
  const location = /^(?:[A-Z]{2}|GLOBAL|UNKNOWN)$/.test(rawLocation) ? rawLocation : "";
  const q = (params.get("q") || "").trim().slice(0, 200);
  const category = (params.get("category") || "").slice(0, 128);
  const rawOffset = Number(params.get("offset"));
  const offset = Number.isInteger(rawOffset) && rawOffset > 0 && rawOffset <= 1_000_000 ? rawOffset : 0;
  const filters = new URLSearchParams();
  if (period) filters.set("period", period);
  if (year) filters.set("year", year);
  if (location) filters.set("location", location);
  if (category) filters.set("category", category);
  if (q) filters.set("q", q);
  if (offset) filters.set("offset", String(offset));
  const search = filters.toString();
  const requestKey = `${retry}:${search}`;

  useEffect(() => {
    const controller = new AbortController();
    apiGet<{ categories: string[] }>("/api/categories?mode=used", { signal: controller.signal })
      .then((result) => { if (!controller.signal.aborted) setCategories(result?.categories ?? []); })
      .catch(() => {});
    return () => controller.abort();
  }, []);

  useEffect(() => {
    const controller = new AbortController();
    apiGet<GlobeData>(`/api/globe?${search}`, { signal: controller.signal })
      .then((data) => { if (!controller.signal.aborted) setLoad({ key: requestKey, data }); })
      .catch(() => { if (!controller.signal.aborted) setLoad({ key: requestKey }); });
    return () => controller.abort();
  }, [requestKey, search]);

  const data = load?.key === requestKey ? load.data : undefined;
  const loading = load?.key !== requestKey;
  const previous = load?.data;
  const activeYear = year || (previous?.year ? String(previous.year) : "");
  const years = [...new Set([...(previous?.years ?? []), previous?.current_year, Number(year)])]
    .filter((item): item is number => Boolean(item)).sort((a, b) => b - a);
  const counts = new Map<string, number>();
  const sources = new Map<string, string>();
  const names = new Intl.DisplayNames(lang === "zh" ? "zh-CN" : "en", { type: "region" });

  function locationName(code: string): string {
    if (code === "GLOBAL") return t("globe.global");
    if (code === "UNKNOWN") return t("globe.unknown");
    if (code === "TW") return lang === "zh" ? "中华台北" : "Chinese Taipei";
    return names.of(code) || code;
  }

  for (const source of previous?.sources ?? []) {
    counts.set(source.location, (counts.get(source.location) ?? 0) + source.count);
    sources.set(source.key, (lang === "zh" ? source.name_zh : source.name_en) || source.key);
  }
  const ranked = [...counts].sort(([a, countA], [b, countB]) => countB - countA || locationName(a).localeCompare(locationName(b), lang));
  const locationOptions = [...new Set([...counts.keys(), ...(location ? [location] : [])])]
    .sort((a, b) => locationName(a).localeCompare(locationName(b), lang));
  const categoryOptions = [...new Set([...categories, ...(category ? [category] : [])])]
    .sort((a, b) => categoryDisplayName(a, lang).localeCompare(categoryDisplayName(b, lang), lang));

  function update(field: string, value: string) {
    if (field === "time") {
      filters.delete("year");
      filters.delete("period");
      field = PERIODS.includes(value) ? "period" : "year";
    } else if (!period && activeYear) filters.set("year", activeYear);
    if (field !== "offset") filters.delete("offset");
    if (value) filters.set(field, value);
    else filters.delete(field);
    const next = filters.toString();
    navigate(next ? `${path}?${next}` : path);
  }

  const returnPath = search ? `${path}?${search}` : path;

  return (
    <div className="@container space-y-6">
      <header className="space-y-1.5">
        <h1 id="globe-title" className="font-serif text-2xl font-bold tracking-tight sm:text-3xl">{t("globe.heading")}</h1>
        <p className="text-sm text-muted-foreground">{t("globe.description")}</p>
      </header>

      <div aria-busy={loading} className="grid min-w-0 gap-4 @min-[40rem]:grid-cols-[12rem_minmax(0,1fr)] @min-[56rem]:grid-cols-[13rem_minmax(0,1fr)_13rem]">
        <section className="min-w-0 space-y-4 rounded-xl border border-border bg-card p-4" aria-labelledby="globe-filters">
          <h2 id="globe-filters" className="text-sm font-semibold">{t("globe.filters")}</h2>
          <div className="grid gap-1.5 text-xs font-medium">
            <label htmlFor="globe-time">{t("globe.time")}</label>
            <select id="globe-time" className={FIELD} value={period || activeYear} onChange={(event) => update("time", event.target.value)}>
              {!period && !activeYear && <option value="" disabled>—</option>}
              {PERIODS.map((item) => <option key={item} value={item}>{t(`globe.${item}`)}</option>)}
              {years.map((item) => <option key={item} value={item}>{item}</option>)}
            </select>
          </div>
          <div className="grid gap-1.5 text-xs font-medium">
            <label htmlFor="globe-location">{t("globe.location")}</label>
            <select id="globe-location" className={FIELD} value={location} onChange={(event) => update("location", event.target.value)}>
              <option value="">{t("globe.all_locations")}</option>
              {locationOptions.map((code) => <option key={code} value={code}>{locationName(code)}</option>)}
            </select>
          </div>
          <div className="grid gap-1.5 text-xs font-medium">
            <label htmlFor="globe-category">{t("globe.category")}</label>
            <select id="globe-category" className={FIELD} value={category} onChange={(event) => update("category", event.target.value)}>
              <option value="">{t("globe.all_topics")}</option>
              {categoryOptions.map((item) => <option key={item} value={item}>{categoryDisplayName(item, lang)}</option>)}
            </select>
          </div>
          <form className="grid gap-2" key={q} onSubmit={(event) => {
            event.preventDefault();
            update("q", String(new FormData(event.currentTarget).get("q") || "").trim());
          }}>
            <label className="grid gap-1.5 text-xs font-medium">
              {t("globe.search")}
              <input className={FIELD} type="search" name="q" defaultValue={q} maxLength={200} />
            </label>
            <button type="submit" className={CONTROL}>{t("globe.search_button")}</button>
          </form>
        </section>

        <div className="order-first min-w-0 rounded-xl border border-border bg-card @min-[40rem]:order-none">
          <GlobeMap counts={counts} selection={location} name={locationName} onSelect={(code) => update("location", location === code ? "" : code)} />
        </div>

        <section className="min-w-0 rounded-xl border border-border bg-card p-4 @min-[40rem]:col-span-2 @min-[56rem]:col-span-1" aria-labelledby="globe-locations">
          <h2 id="globe-locations" className="text-sm font-semibold">{t("globe.locations")}</h2>
          <ul className="mt-2 max-h-[23rem] space-y-0.5 overflow-y-auto">
            {ranked.map(([code, count]) => (
              <li key={code}>
                <button type="button" aria-pressed={location === code}
                  className="flex min-h-10 w-full items-center justify-between gap-2 rounded-md px-2 text-left text-sm hover:bg-muted aria-pressed:bg-primary/10 aria-pressed:text-primary"
                  onClick={() => update("location", location === code ? "" : code)}>
                  <span>{locationName(code)}</span><span className="shrink-0 tabular-nums">{count.toLocaleString(lang)}</span>
                </button>
              </li>
            ))}
          </ul>
        </section>
      </div>

      <section aria-labelledby="globe-updates" aria-busy={loading} className="rounded-xl border border-border bg-card">
        <div className="flex items-center justify-between gap-3 border-b border-border px-4 py-3">
          <h2 id="globe-updates" className="font-semibold">{t("globe.updates")}</h2>
          {data && <span className="text-sm tabular-nums text-muted-foreground">{data.total.toLocaleString(lang)}</span>}
        </div>
        {loading && <p role="status" className="p-4 text-sm text-muted-foreground">{t("globe.loading")}</p>}
        {!loading && !data && <div className="flex items-center gap-3 p-4 text-sm">
          <p role="alert">{t("globe.error")}</p>
          <button type="button" className={CONTROL} onClick={() => setRetry((value) => value + 1)}>{t("globe.retry")}</button>
        </div>}
        {data && (data.files.length === 0
          ? <p className="p-4 text-sm text-muted-foreground">{t("globe.empty")}</p>
          : <ul className="divide-y divide-border">
            {data.files.map((item) => (
              <li key={item.url} className="flex flex-col gap-1 px-4 py-3 sm:flex-row sm:items-start sm:justify-between sm:gap-4">
                <div className="min-w-0 space-y-1">
                  <Link href={buildFileDetailPath(item.url, returnPath)} className="break-words text-sm font-medium text-primary hover:underline">
                    {(lang === "zh" ? item.title_zh : item.title_en) || item.title}
                  </Link>
                  <p className="break-words text-xs text-muted-foreground">
                    {[sources.get(item.source), ...((item.category || "").split(";").map((value) => value.trim())
                      .filter((value) => value && !value.startsWith("(")).map((value) => categoryDisplayName(value, lang)))].filter(Boolean).join(" · ")}
                  </p>
                </div>
                <time dateTime={item.intake_date} className="shrink-0 text-xs tabular-nums text-muted-foreground">
                  {t("globe.collected")} {item.intake_date}
                </time>
              </li>
            ))}
          </ul>)}
        {data && <FilePagination total={data.total} limit={PAGE_SIZE} offset={offset} loading={loading}
          onOffset={(value) => update("offset", value ? String(value) : "")} testId="globe-pagination" />}
      </section>
    </div>
  );
}
