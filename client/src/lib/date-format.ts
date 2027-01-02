export interface PublicationReference {
  value: string;
  kind: "observed_public" | "public_by";
  scope: "exact_version" | "related_copy" | "prior_page";
  source_url: string;
  observed_version: string;
  version_id: number;
}

function parseDateTime(value: string | null | undefined, assumeUtcForNaive = false): Date | null {
  if (!value) return null;
  const normalized = assumeUtcForNaive && !/(?:Z|[+-]\d{2}:?\d{2})$/i.test(value) ? `${value}Z` : value;
  const date = new Date(normalized);
  return Number.isNaN(date.getTime()) ? null : date;
}

export function formatUtcIso(value: string | null | undefined, assumeUtcForNaive = false): string | null {
  return parseDateTime(value, assumeUtcForNaive)?.toISOString() ?? null;
}

export function formatPublicationDate(value: string, lang: string): string {
  const isoDate = value.length === 4 ? value + "-01-01" : value.length === 7 ? value + "-01" : value;
  return formatDateTime(isoDate + "T00:00:00Z", lang, {
    year: "numeric",
    month: value.length >= 7 ? "short" : undefined,
    day: value.length === 10 ? "numeric" : undefined,
    timeZone: "UTC",
  });
}

export function formatDateTime(
  value: string | null | undefined,
  lang: string,
  options: Intl.DateTimeFormatOptions = { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit" },
  assumeUtcForNaive = false,
): string {
  const date = parseDateTime(value, assumeUtcForNaive);
  if (!date) return "—";
  try {
    return new Intl.DateTimeFormat(lang === "zh" ? "zh-CN" : "en-US", options).format(date);
  } catch {
    return "—";
  }
}
