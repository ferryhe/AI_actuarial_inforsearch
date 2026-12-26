import { useEffect, useRef, useState } from "react";
import { ArrowRight } from "lucide-react";
import { z } from "zod";
import { useTranslation } from "@/components/Layout";
import GlobeMap, { type GlobeCamera } from "@/features/globe/GlobeMap";
import { apiGet } from "@/lib/api";
import { useAuth } from "@/context/AuthContext";
import { regProdAuthPath } from "@/lib/navigation";

const REGIONS = z.enum(["US", "HK"]);
const count = z.number().int().nonnegative();
const counts = z.object({
  regulations: count,
  products: count,
  product_documents: count,
  carriers: count,
  product_lines: count,
});
const market = z.discriminatedUnion("status", [
  z.object({ region_id: REGIONS, status: z.literal("open"), counts, release_id: z.string().min(1),
    snapshot_id: z.string().min(1), published_at: z.string().refine((value) => Number.isFinite(Date.parse(value))) }),
  z.object({ region_id: REGIONS, status: z.literal("preparing") }),
  z.object({ region_id: REGIONS, status: z.literal("suspended") }),
]);
const summary = z.object({ markets: z.array(market).min(1), preview: z.boolean() });
const view = z.object({
  selection: REGIONS,
  camera: z.object({ lon: z.number().finite(), lat: z.number().min(-90).max(90), zoom: z.number().min(0.8).max(2.2) }).optional(),
});
type Market = z.infer<typeof market>;
type View = z.infer<typeof view>;

const VIEW_KEY = "reg-prod:globe-view";
const RETURN_KEY = "reg-prod:globe-return";
const PANEL = "min-w-0 rounded-xl border border-border bg-card";
const METRICS = ["regulations", "products", "product_documents", "carriers", "product_lines"] as const;

function readView(): View {
  try { return view.parse(JSON.parse(sessionStorage.getItem(VIEW_KEY) ?? "{}")); }
  catch { return { selection: "US" }; }
}

export default function RegProd() {
  const { t, lang } = useTranslation();
  const { user, readerScope } = useAuth();
  const [saved, setSaved] = useState(readView);
  const [hover, setHover] = useState("");
  const [retry, setRetry] = useState(0);
  const [load, setLoad] = useState<{ attempt: number; data?: z.infer<typeof summary> }>();
  const list = useRef<HTMLUListElement>(null);

  useEffect(() => {
    const controller = new AbortController();
    apiGet("/api/v1/reg-prod/markets", { signal: controller.signal })
      .then((body) => summary.parse(body))
      .then((data) => { if (!controller.signal.aborted) setLoad({ attempt: retry, data }); })
      .catch(() => { if (!controller.signal.aborted) setLoad({ attempt: retry }); });
    return () => controller.abort();
  }, [retry]);

  const loading = load?.attempt !== retry;
  const data = loading ? undefined : load.data;
  const markets = data?.markets ?? [];
  const selected = markets.find(({ region_id }) => region_id === saved.selection) ?? markets[0];
  const detail = markets.find(({ region_id }) => region_id === hover) ?? selected;
  const open = markets.filter((item) => item.status === "open");
  const statuses = new Map(markets.map((item) => [item.region_id, item.status]));
  const openRegion = selected?.status === "open" ? selected.region_id : undefined;
  const explore = openRegion ? `/reg_prod/${openRegion.toLowerCase()}` : undefined;
  const signInRequired = readerScope !== null && !(user?.id && user.email && user.is_active);
  const numbers = new Intl.NumberFormat(lang);
  const dates = new Intl.DateTimeFormat(lang, { dateStyle: "medium", timeZone: "UTC" });

  useEffect(() => {
    function restoreFocus() {
      const button = list.current?.querySelector<HTMLButtonElement>("button[aria-pressed=true]");
      if (!button || !sessionStorage.getItem(RETURN_KEY)) return;
      sessionStorage.removeItem(RETURN_KEY);
      button.focus();
    }
    restoreFocus();
    window.addEventListener("pageshow", restoreFocus);
    return () => window.removeEventListener("pageshow", restoreFocus);
  }, [data]);

  function save(next: View) {
    try { sessionStorage.setItem(VIEW_KEY, JSON.stringify(next)); } catch { /* Keep the current view in memory. */ }
    setSaved(next);
  }

  function select(item: Market) {
    setHover("");
    if (item.region_id !== saved.selection) save({ selection: item.region_id });
  }

  function move(camera: GlobeCamera) {
    save({ selection: selected?.region_id ?? saved.selection, camera });
  }

  return (
    <div className="space-y-5 pb-4 sm:space-y-6">
      <header className="flex flex-col gap-4 lg:flex-row lg:items-end lg:justify-between">
        <div className="space-y-2">
          {data?.preview && <p className="text-xs font-semibold uppercase tracking-wide text-primary">{t("reg_prod.preview")}</p>}
          <h1 className="font-serif text-3xl font-bold tracking-tight sm:text-4xl lg:text-5xl">{t("nav.reg_prod")}</h1>
          <p className="text-sm text-muted-foreground">{t("reg_prod.description")}</p>
        </div>
        {data && <dl className="grid shrink-0 grid-cols-[auto_1fr_1fr] divide-x divide-border sm:inline-grid">
          <div className="pr-3 sm:pr-5">
            <dt className="mt-0.5 text-xs text-muted-foreground">{t("reg_prod.open_markets")}</dt>
            <dd className="text-2xl font-semibold tabular-nums">{numbers.format(open.length)}</dd>
          </div>
          {open.length > 0 && (["regulations", "products"] as const).map((key) => (
            <div className="px-3 sm:px-5 last:pr-0" key={key}>
              <dt className="mt-0.5 text-xs text-muted-foreground">{t(`reg_prod.${key}`)}</dt>
              <dd className="text-2xl font-semibold tabular-nums">{numbers.format(open.reduce((total, item) => total + item.counts[key], 0))}</dd>
            </div>
          ))}
        </dl>}
      </header>

      <div className="grid items-stretch gap-4 lg:grid-cols-[minmax(0,1.8fr)_minmax(0,1fr)]">
        <div className={PANEL}>
          <GlobeMap selection={selected?.region_id ?? saved.selection} name={(code) => t(`reg_prod.${code}`)}
            markets={{ statuses, camera: selected?.region_id === saved.selection ? saved.camera : undefined, onMove: move,
              onPreview: setHover }}
            onSelect={(code) => {
              const item = markets.find(({ region_id }) => region_id === code);
              if (item) select(item);
            }} />
        </div>
        <section aria-labelledby="reg-prod-markets" className={`${PANEL} flex flex-col gap-4 p-4 sm:p-6`}>
          <h2 id="reg-prod-markets" className="text-lg font-bold tracking-tight">{t("reg_prod.select")}</h2>
          {loading && <p role="status" className="text-sm text-muted-foreground">{t("reg_prod.loading")}</p>}
          {!loading && !data && <div className="space-y-3 text-sm">
            <p role="alert">{t("reg_prod.error")}</p>
            <button type="button" className="min-h-11 rounded-md border border-border px-3 hover:bg-muted"
              onClick={() => setRetry((value) => value + 1)}>{t("globe.retry")}</button>
          </div>}
          <ul ref={list} className="space-y-1">
            {markets.map((item) => {
              const { region_id: code, status } = item;
              const active = selected?.region_id === code;
              return <li key={code}>
                <button type="button" aria-pressed={active}
                  className="flex min-h-14 w-full items-center gap-3 rounded-lg px-2 text-left hover:bg-muted aria-pressed:bg-primary/10"
                  onPointerEnter={(event) => { if (status === "open" && event.pointerType === "mouse") setHover(code); }}
                  onPointerLeave={() => setHover("")}
                  onFocus={() => { if (status === "open") setHover(code); }} onBlur={() => setHover("")}
                  onClick={() => select(item)}>
                  <span aria-hidden="true" className="rounded-md border border-border bg-background p-2 text-xs font-semibold">{code}</span>
                  <span className="grow">
                    <span className="block font-semibold">{t(`reg_prod.${code}`)}</span>
                    <span className="block text-xs text-muted-foreground">{t(`reg_prod.${status}`)}</span>
                  </span>
                  {active && <span aria-hidden="true" className="size-2 rounded-full bg-primary" />}
                </button>
              </li>;
            })}
          </ul>

          {detail && <div aria-live="polite" className="space-y-3 border-t border-border pt-4">
            <h3 className="font-semibold">{t(`reg_prod.${detail.region_id}`)}</h3>
            {detail.status === "open" ? <dl className="space-y-3 text-sm">
              {METRICS.map((key) => (
                <div className="flex items-baseline justify-between gap-2" key={key}>
                  <dt className="text-muted-foreground">{t(`reg_prod.${key}`)}</dt>
                  <dd className="font-semibold tabular-nums">{numbers.format(detail.counts[key])}</dd>
                </div>
              ))}
              <div className="flex items-baseline justify-between gap-2">
                <dt className="text-muted-foreground">{t("reg_prod.published_at")}</dt>
                <dd><time dateTime={detail.published_at}>{dates.format(new Date(detail.published_at))}</time></dd>
              </div>
            </dl> : <p className="text-sm text-muted-foreground">{t(`reg_prod.${detail.status}`)}</p>}
          </div>}

          {openRegion && explore && <a href={signInRequired ? regProdAuthPath("login", explore) : explore}
            className="mt-auto flex min-h-11 items-center justify-between gap-2 rounded-lg bg-primary px-4 py-2 text-sm font-semibold text-primary-foreground hover:bg-primary/90"
            onClick={(event) => {
              if (event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
              try { sessionStorage.setItem(RETURN_KEY, "1"); } catch { /* Navigation still works. */ }
            }}>
            {t(signInRequired ? `reg_prod.sign_in_${openRegion}` : `reg_prod.explore_${openRegion}`)} <ArrowRight aria-hidden="true" className="size-4 shrink-0" />
          </a>}
        </section>
      </div>
    </div>
  );
}
