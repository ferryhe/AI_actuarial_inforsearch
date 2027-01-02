import { useEffect, useState } from "react";
import { Link } from "wouter";
import { getCanonicalDisplayName } from "@/pages/chat/displayName";
import { buildFileDetailPath } from "@/lib/navigation";
import {
  buildWeeklyDatabasePath,
  loadWeeklyIntake,
  localizedWeeklyFileMetadata,
  weeklyMaterialByUrl,
  weeklyMaterialIntake,
  type IntakeTiming,
  type WeeklySnapshot,
  type WeeklySnapshotFile,
} from "@/lib/weekly-dashboard";

interface WeeklyIntakeListProps {
  snapshot: WeeklySnapshot;
  lang: string;
  t: (key: string) => string;
}

const timings: IntakeTiming[] = ["new", "backfill", "other"];

export function WeeklyIntakeList({ snapshot, lang, t }: WeeklyIntakeListProps) {
  const [files, setFiles] = useState<WeeklySnapshotFile[]>([]);
  const [loading, setLoading] = useState(snapshot.file_count > 0);
  const [failed, setFailed] = useState(false);
  useEffect(() => {
    if (!snapshot.file_count) return;
    let cancelled = false;
    loadWeeklyIntake(snapshot.id)
      .then((items) => { if (!cancelled) setFiles(items); })
      .catch(() => { if (!cancelled) setFailed(true); })
      .finally(() => { if (!cancelled) setLoading(false); });
    return () => { cancelled = true; };
  }, [snapshot.id, snapshot.file_count]);

  if (loading) return <p className="text-sm text-muted-foreground" role="status">{t("weekly.loading_intake")}</p>;
  if (failed || files.length < snapshot.file_count) {
    return (
      <p className="text-sm text-muted-foreground" role="status">
        {t("weekly.intake_load_error")}{" "}
        <Link className="text-primary underline" href={buildWeeklyDatabasePath(snapshot)}>{t("weekly.view_collected")}</Link>
      </p>
    );
  }

  const materialByUrl = weeklyMaterialByUrl(snapshot);
  const receipts = new Map((weeklyMaterialIntake(snapshot)?.materials ?? []).map((row) => [row.material_id, row]));
  const groups = new Map<string, WeeklySnapshotFile[]>();
  for (const file of files) {
    const key = materialByUrl.get(file.url) ?? file.url;
    const members = groups.get(key) ?? [];
    members.push(file);
    groups.set(key, members);
  }
  const entries = [...groups].map(([key, members]) => {
    const receipt = receipts.get(key);
    const readable = members.filter((member) => member.file_available !== false);
    const file = readable.find((item) => item.url === receipt?.url) ?? readable[0] ?? members[0];
    const timing = file.publication_reference && file.intake_timing === "new" && receipt?.timing === "other"
      ? "new" : receipt?.timing ?? file.intake_timing ?? "other";
    return { file, timing, original: !materialByUrl.has(file.url) };
  });
  const end = Date.parse(snapshot.period_end);
  const lastDay = Number.isFinite(end) ? new Date(end - 1) : null;
  const month = lastDay?.toISOString().slice(0, 7);
  const noMonthlyPublication = month && !files.some((file) => file.published_time?.startsWith(month));
  const monthLabel = lastDay && new Intl.DateTimeFormat(lang === "zh" ? "zh-CN" : "en-US", {
    year: "numeric", month: "long", timeZone: "UTC",
  }).format(lastDay);

  return (
    <section className="space-y-3" aria-label={t("weekly.reader_intake")}>
      {noMonthlyPublication && monthLabel && (
        <p className="text-sm text-muted-foreground" data-testid="weekly-no-monthly-publications">
          {t("weekly.no_monthly_publications").replace("{month}", monthLabel)}
        </p>
      )}
      {entries.some((entry) => entry.original) && (
        <p className="text-xs text-muted-foreground">{t("weekly.reader_original_count")}</p>
      )}
      {timings.map((timing) => {
        const items = entries.filter((entry) => entry.timing === timing);
        if (timing === "new" && items.some(({ file }) => file.publication_reference)) {
          const date = (file: WeeklySnapshotFile) => file.published_time || file.publication_reference?.value || "";
          items.sort((a, b) => date(b.file).localeCompare(date(a.file)));
        }
        if (!items.length) return null;
        return (
          <details key={timing} open={timing === "new"} className="min-w-0 rounded-xl border border-border bg-card">
            <summary className="cursor-pointer px-4 py-3 text-sm font-semibold focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-primary"
              data-testid={`weekly-intake-${timing}`}>
              {t(`weekly.reader_${timing}`).replace("{count}", String(items.length))}
            </summary>
            <ul className="divide-y divide-border border-t border-border">
              {items.map(({ file, original }) => {
                const title = getCanonicalDisplayName(
                  { ...file, title: localizedWeeklyFileMetadata(file, lang).title },
                  t("dashboard.untitled_material"),
                );
                return (
                  <li key={file.url} className="px-4 py-2 text-sm [overflow-wrap:anywhere]" data-testid="weekly-intake-row">
                    {file.file_available === false ? title : (
                      <Link className="text-primary underline underline-offset-2" href={buildFileDetailPath(file.url, "/weekly")}>{title}</Link>
                    )}
                    {(file.published_time || file.publication_reference) && (
                      <span className="ml-2 text-xs text-muted-foreground">
                        {file.published_time || file.publication_reference?.value}
                        {!file.published_time && <> <span className="ml-1 rounded border px-1">{t("db.publication_estimated")}</span></>}
                      </span>
                    )}
                    {original && <span className="ml-2 text-xs text-muted-foreground">{t("weekly.reader_original")}</span>}
                  </li>
                );
              })}
            </ul>
          </details>
        );
      })}
    </section>
  );
}
