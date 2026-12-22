import { Link } from "wouter";
import { useTranslation } from "@/components/Layout";
import { regProdAuthPath } from "@/lib/navigation";
import { useAuth } from "@/context/AuthContext";

export function ReaderAccess() {
  const { t } = useTranslation();
  const { isLoggedIn } = useAuth();
  const next = window.location.pathname + window.location.search;
  return (
    <div className="flex flex-wrap items-center gap-x-3 text-sm" data-testid="reader-access">
      {isLoggedIn ? t("access.forbidden") : <>
        <span className="text-muted-foreground">{t("access.reader")}</span>
        <Link className="inline-flex min-h-11 items-center text-primary underline" href={regProdAuthPath("login", next)}>{t("auth.signIn")}</Link>
        <Link className="inline-flex min-h-11 items-center text-primary underline" href={regProdAuthPath("register", next)}>{t("auth.register")}</Link>
      </>}
    </div>
  );
}
