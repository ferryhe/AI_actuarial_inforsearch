import { ApiError } from "@/lib/api";

export function accessError(error: unknown, t: (key: string) => string): string | undefined {
  if (!(error instanceof ApiError)) return;
  if (error.status === 401) return t("access.sign_in");
  if (error.status === 403) return t("access.forbidden");
  if (error.status === 429) return t("access.quota");
}
