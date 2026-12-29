import { ApiError } from "@/lib/api";

export function contentLimitError(error: unknown, t: (key: string) => string): string | undefined {
  if (!error || !(error instanceof ApiError) || error.status !== 429 || !error.payload || typeof error.payload !== "object") return;
  const payload = error.payload as { error?: string; retry_after?: number };
  if (!Number.isSafeInteger(payload.retry_after) || Number(payload.retry_after) < 1) return;
  switch (payload.error) {
    case "read_limit_exceeded":
      return t("access.read_limit").replace("{seconds}", String(payload.retry_after));
    case "download_limit_exceeded":
      return t("access.download_limit").replace("{seconds}", String(payload.retry_after));
    case "register_limit_exceeded":
      return t("auth.error.register_limit").replace("{seconds}", String(payload.retry_after));
  }
}

export function accessError(error: unknown, t: (key: string) => string): string | undefined {
  if (!(error instanceof ApiError)) return;
  if (error.status === 401) return t("access.sign_in");
  if (error.status === 403) return t("access.forbidden");
  if (error.status === 429) return contentLimitError(error, t) || t("access.quota");
}
