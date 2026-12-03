import type { WeeklySnapshot } from "@/lib/weekly-dashboard";

interface CatalogRound {
  site_id: string;
  site_label?: Record<string, string>;
  catalog_rule_version?: string | null;
  date_local: string;
  run_id: string;
  status: "complete" | "pending";
  changes: number;
  history_remaining?: number | null;
  changed_remaining?: number;
  retry_remaining?: number;
  collection_progress?: { changed: { finished: number }; history: { finished: number } };
  change_details?: { change: string; url: string; title?: string; parent_url?: string }[];
  scope_details?: { scope_id: string; status: string; url: string; resume_url?: string }[];
  material_ledger?: { status: "pending" | "complete" | "unknown"; event_count: number | null; followup_count: number };
}

interface CatalogOriginal {
  event: string;
  report_event?: string;
  date_local?: string;
  material_id?: string | null;
  version_id?: string | null;
  raw_sha256?: string | null;
  lane?: "changed" | "history" | null;
  url: string;
  run_id: string;
  sources?: {
    parent_url?: string | null;
    parent_sha256?: string | null;
    attribution_url?: string | null;
    scope_id?: string | null;
    run_id?: string | null;
    evidence_kind?: "prior_discovery";
  }[];
  targets?: Record<string, {
    status: string;
    material_status: string;
    date_status?: string;
    timing?: "new" | "backfill" | "other";
    verified_publication_date?: string;
    first_seen_local_date?: string;
    confirmed_first_seen?: { first_seen_local_date?: string };
    ready_pending?: boolean;
    readback_status?: string;
  }>;
}

interface CatalogWeek {
  rounds?: CatalogRound[];
  material_events?: CatalogOriginal[];
}

function sourceLink(url: string, label = url) {
  return /^https?:\/\/\S+$/i.test(url)
    ? <a href={url} className="text-primary hover:underline [overflow-wrap:anywhere]">{label}</a>
    : <span className="[overflow-wrap:anywhere]">{label}</span>;
}

export function WeeklyCatalogReceipts({
  snapshot, lang, t,
}: {
  snapshot: WeeklySnapshot;
  lang: string;
  t: (key: string) => string;
}) {
  const week = snapshot.metadata?.collection_catalog_week_v1 as CatalogWeek | undefined;
  const rounds = Array.isArray(week?.rounds) ? week.rounds : [];
  const originals = Array.isArray(week?.material_events) ? week.material_events : [];
  if (!rounds.length && !originals.length) return null;

  const materialGroups = new Map<string, CatalogOriginal[]>();
  for (const entry of originals) {
    const key = entry.material_id
      ? `material:${entry.material_id}`
      : `original:${entry.version_id ?? entry.url}:${entry.raw_sha256 ?? ""}`;
    const group = materialGroups.get(key);
    if (group) group.push(entry);
    else materialGroups.set(key, [entry]);
  }

  return (
    <details className="min-w-0 rounded-xl border border-border bg-card">
      <summary className="cursor-pointer px-4 py-3 text-sm font-semibold" data-testid="weekly-catalog-toggle">
        {t("weekly.catalog_receipts")}
      </summary>
      <div className="space-y-4 border-t border-border px-4 py-3 text-sm" data-testid="weekly-catalog-receipts">
        {rounds.length ? (
          <ul className="divide-y divide-border">
            {rounds.map((round) => (
              <li key={round.run_id} className="space-y-1.5 py-3 first:pt-0" data-testid="weekly-catalog-round">
                <p className="font-medium">
                  {round.site_label?.[lang] || round.site_id} · {round.date_local} · {t(`weekly.catalog_${round.status === "complete" && !round.catalog_rule_version ? "legacy" : round.status}`)}
                </p>
                <p className="text-xs text-muted-foreground">
                  {t("weekly.catalog_changes").replace("{count}", String(round.changes))}
                  {" · "}
                  {t("weekly.catalog_history").replace("{count}", String(round.history_remaining ?? t("weekly.catalog_unknown")))}
                </p>
                {round.collection_progress ? (
                  <p className="text-xs text-muted-foreground">
                    {t("weekly.catalog_progress")
                      .replace("{priority}", String(round.collection_progress.changed.finished))
                      .replace("{history}", String(round.collection_progress.history.finished))
                      .replace("{waiting}", String(round.changed_remaining))
                      .replace("{retry}", String(round.retry_remaining))}
                  </p>
                ) : null}
                <p className="text-xs [overflow-wrap:anywhere]">{t("weekly.catalog_run")} <code>{round.run_id}</code></p>
                {round.material_ledger?.status === "pending" ? (
                  <p className="text-xs text-muted-foreground">
                    {t("weekly.catalog_material_ledger_pending")}
                    {round.material_ledger.followup_count > 0
                      ? <>{" · "}{t("weekly.catalog_material_ledger_followups").replace("{count}", String(round.material_ledger.followup_count))}</>
                      : null}
                  </p>
                ) : round.material_ledger?.status === "complete" && round.material_ledger.event_count === 0 ? (
                  <p className="text-xs text-muted-foreground">{t("weekly.catalog_material_ledger_empty")}</p>
                ) : null}
                <ul className="space-y-1 text-xs">
                  {round.scope_details?.map((scope) => (
                    <li key={scope.scope_id}>
                      {t(scope.status === "pending" ? "weekly.catalog_stop" : "weekly.catalog_scope")}
                      {" · "}{sourceLink(scope.resume_url || scope.url)}
                    </li>
                  ))}
                  {round.change_details?.map((change, index) => (
                    <li key={`${change.url}:${change.change}:${index}`}>
                      {t(`weekly.catalog_change_${change.change}`)}{" · "}{sourceLink(change.url, change.title)}
                      {change.parent_url ? <>{" · "}{sourceLink(change.parent_url, t("weekly.catalog_scope"))}</> : null}
                    </li>
                  ))}
                </ul>
              </li>
            ))}
          </ul>
        ) : null}
        {materialGroups.size ? (
          <ul className="divide-y divide-border">
            {[...materialGroups].map(([key, items]) => {
              const material = items[0].material_id;
              const events = items.map((entry) => {
                const event = entry.report_event || entry.event;
                return event === "intake" && entry.lane === "history" ? "history_intake" : event;
              });
              const main = ["intake", "history_intake", "supplement", "revision", "late_confirmation", "confirmation_pending"]
                .find((kind) => events.includes(kind)) || events[0];
              return (
                <li key={key} className="space-y-1 py-3">
                  <p className="font-medium">{t(`weekly.catalog_event_${main}`)}{material ? ` · #${material}` : ""}</p>
                  <ul className="space-y-2 text-xs">
                    {items.map((entry, index) => (
                      <li key={`${entry.run_id}:${entry.url}:${entry.raw_sha256 ?? ""}`}>
                        {events[index] !== main ? <>{t(`weekly.catalog_event_${events[index]}`)}{" · "}</> : null}
                        {entry.lane === "changed" || entry.lane === "history" ? <>{t(`weekly.catalog_lane_${entry.lane}`)}{" · "}</> : null}
                        {entry.date_local ? <>{entry.date_local}{" · "}</> : null}
                        {sourceLink(entry.url)}{" · "}<code className="[overflow-wrap:anywhere]">{entry.run_id}</code>
                        <ul className="space-y-0.5 text-muted-foreground">
                          {entry.sources?.map((source) => source.parent_url && (
                            <li key={`${source.evidence_kind}:${source.scope_id}:${source.run_id}:${source.parent_url}`} className="[overflow-wrap:anywhere]">
                              {t(source.evidence_kind === "prior_discovery" ? "weekly.catalog_prior_discovery" : "weekly.catalog_verified_version_source")}
                              {" · "}{sourceLink(source.parent_url)}
                              {source.run_id ? <>{" · "}<code>{source.run_id}</code></> : null}
                              {source.parent_sha256 ? <>{" · "}<code>{source.parent_sha256}</code></> : null}
                              {source.attribution_url
                                ? <>{" · "}{sourceLink(source.attribution_url, t("weekly.catalog_attribution"))}</>
                                : null}
                            </li>
                          ))}
                          {Object.entries(entry.targets || {}).map(([site, target]) => {
                            const timing = target.material_status === "confirmed" && target.date_status === "verified"
                              && target.verified_publication_date && (target.timing === "new" || target.timing === "backfill")
                              ? target.timing : "other";
                            return (
                              <li key={site}>
                                {[t(`weekly.catalog_${site}`),
                                  t(`weekly.catalog_${target.status === "unconfigured" ? "unconfigured" : target.material_status === "confirmed" ? "confirmed" : "pending"}`),
                                  target.first_seen_local_date ? `${t("weekly.catalog_first_seen")} ${target.first_seen_local_date}` : null,
                                  target.confirmed_first_seen?.first_seen_local_date
                                    ? `${t("weekly.catalog_confirmed_first_seen")} ${target.confirmed_first_seen.first_seen_local_date}` : null,
                                  target.verified_publication_date ? `${t("weekly.catalog_published")} ${target.verified_publication_date}` : null,
                                  target.status === "acknowledged" ? t(`weekly.catalog_timing_${timing}`) : null,
                                  target.ready_pending === true ? t("weekly.catalog_ready_pending")
                                    : target.ready_pending === false ? t("weekly.catalog_ready") : null,
                                  target.readback_status === "retry" ? t("weekly.catalog_readback_retry") : null,
                                ].filter(Boolean).join(" · ")}
                              </li>
                            );
                          })}
                        </ul>
                      </li>
                    ))}
                  </ul>
                </li>
              );
            })}
          </ul>
        ) : null}
      </div>
    </details>
  );
}
