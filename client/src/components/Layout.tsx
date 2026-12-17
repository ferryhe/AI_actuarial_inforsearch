import { Link, useLocation } from "wouter";
import { motion } from "framer-motion";
import {
  LayoutDashboard,
  Database,
  Compass,
  Globe2,
  BookOpen,
  Tags,
  MessageSquare,
  Sun,
  Moon,
  Menu,
  X,
  ListTodo,
  ScrollText,
  Settings,
  Users,
  LogOut,
  UserCircle2,
} from "lucide-react";
import { cn } from "@/lib/utils";
import SiteFooter from "@/components/SiteFooter";
import { useTheme } from "@/hooks/use-theme";
import { useI18n } from "@/hooks/use-i18n";
import { useState, createContext, useContext, useRef } from "react";
import { useAuth } from "@/context/AuthContext";
import { IconButton } from "@/components/a11y/IconButton";
import SupportWidget, { type OpenSupportPanel } from "@/components/support-widget/SupportWidget";

const I18nContext = createContext<ReturnType<typeof useI18n>>({
  lang: "en",
  t: (k: string) => k,
  toggleLang: () => {},
});

export function useTranslation() {
  return useContext(I18nContext);
}

const baseNavItems = [
  { path: "/", icon: Globe2, labelKey: "nav.globe", permission: "files.read" },
  { path: "/dashboard", icon: LayoutDashboard, labelKey: "nav.dashboard", permission: "stats.read" },
  { path: "/database", icon: Database, labelKey: "nav.database", permission: "files.read" },
  { path: "/source-portals", icon: Compass, labelKey: "nav.source_portals", permission: "files.read" },
  { path: "/categories", icon: Tags, labelKey: "nav.categories", permission: "files.read" },
  { path: "/chat", icon: MessageSquare, labelKey: "nav.chat", permission: "chat.view" },
  { path: "/tasks", icon: ListTodo, labelKey: "nav.tasks", permission: "tasks.view" },
  { path: "/knowledge", icon: BookOpen, labelKey: "nav.knowledge", permission: "catalog.read" },
  { path: "/logs", icon: ScrollText, labelKey: "nav.logs", permission: "logs.task.read" },
  { path: "/settings", icon: Settings, labelKey: "nav.settings", permission: "config.write" },
];

function Sidebar({ collapsed, onClose, showClose = false, testIdPrefix = "" }: { collapsed: boolean; onClose: () => void; showClose?: boolean; testIdPrefix?: string }) {
  const [location] = useLocation();
  const { t } = useTranslation();
  const { isLoggedIn, permissions } = useAuth();
  const can = (permission: string) => permissions.includes(permission);
  const navItems = [
    ...baseNavItems.filter((item) => can(item.permission)),
    ...(isLoggedIn ? [{ path: "/profile", icon: UserCircle2, labelKey: "nav.profile" }] : []),
    ...(can("users.manage") ? [{ path: "/users", icon: Users, labelKey: "nav.users" }] : []),
  ];

  return (
    <aside
      className={cn(
        "fixed inset-y-0 left-0 flex flex-col bg-card border-r border-border transition-all duration-300",
        showClose ? "z-[100] lg:z-40" : "z-40",
        collapsed ? "w-16" : "w-60",
        "lg:relative"
      )}
    >
      <div className="flex items-center gap-3 px-4 h-16 border-b border-border shrink-0">
        <div className="w-8 h-8 rounded-lg bg-primary flex items-center justify-center shrink-0">
          <BookOpen className="w-4 h-4 text-primary-foreground" />
        </div>
        {!collapsed && (
          <motion.span
            initial={{ opacity: 0 }}
            animate={{ opacity: 1 }}
            className="font-serif font-bold text-sm tracking-tight truncate"
          >
            {t("nav.brand")}
          </motion.span>
        )}
        {showClose && <IconButton onClick={onClose} label={t("a11y.close_navigation")} className="ml-auto hover:bg-muted" data-testid="close-sidebar">
          <X className="w-4 h-4" />
        </IconButton>}
      </div>

      <nav className="flex-1 py-3 px-2 space-y-0.5 overflow-y-auto">
        {navItems.map(({ path, icon: Icon, labelKey }) => {
          const active = path === "/" ? ["/", "/globe", "/globe/"].includes(location) : location.startsWith(path);
          return (
            <Link key={path} href={path}>
              <div
                className={cn(
                  "flex items-center gap-3 px-3 py-2.5 rounded-lg text-sm font-medium transition-all cursor-pointer",
                  active
                    ? "bg-primary/10 text-primary"
                    : "text-muted-foreground hover:text-foreground hover:bg-muted"
                )}
                data-testid={`${testIdPrefix}nav-${labelKey.split(".")[1]}`}
              >
                <Icon className={cn("w-[18px] h-[18px] shrink-0", active && "text-primary")} strokeWidth={active ? 2.2 : 1.8} />
                {!collapsed && <span className="truncate">{t(labelKey)}</span>}
              </div>
            </Link>
          );
        })}
      </nav>
    </aside>
  );
}

export default function Layout({ children }: { children: React.ReactNode }) {
  const i18n = useI18n();
  const { theme, toggleTheme } = useTheme();
  const { user, isLoggedIn, logout, permissions } = useAuth();
  const [sidebarOpen, setSidebarOpen] = useState(false);
  const [openSupportPanel, setOpenSupportPanel] = useState<OpenSupportPanel>(null);
  const openSidebarRef = useRef<HTMLButtonElement>(null);
  const closeSidebar = () => {
    setSidebarOpen(false);
    requestAnimationFrame(() => openSidebarRef.current?.focus());
  };

  return (
    <I18nContext.Provider value={i18n}>
      <>
      <div className="flex h-screen overflow-hidden">
        {sidebarOpen && (
          <div
            className="fixed inset-0 z-[90] bg-black/30 lg:hidden"
            onClick={closeSidebar}
          />
        )}

        <div className={cn("hidden lg:flex")}>
          <Sidebar collapsed={false} onClose={closeSidebar} />
        </div>

        {sidebarOpen && (
          <div className="lg:hidden">
            <Sidebar collapsed={false} onClose={closeSidebar} showClose testIdPrefix="mobile-" />
          </div>
        )}

        <div className={cn(
          "flex-1 flex flex-col min-w-0",
          openSupportPanel === "assistant" && "lg:mr-[var(--assistant-panel-width)]",
          openSupportPanel === "feedback" && "xl:mr-96",
        )}>
          <header className="h-14 border-b border-border flex items-center justify-between px-4 bg-card/80 backdrop-blur-sm shrink-0">
            <IconButton
              ref={openSidebarRef}
              onClick={() => setSidebarOpen(true)}
              label={i18n.t("a11y.open_navigation")}
              className="lg:hidden -ml-2 hover:bg-muted"
              data-testid="open-sidebar"
            >
              <Menu className="w-5 h-5" />
            </IconButton>
            <div className="flex-1" />
            <div className="flex items-center gap-1.5">
              {isLoggedIn ? (
                <>
                  <Link href="/profile" className="hidden sm:flex">
                    <div className="flex items-center gap-2 rounded-lg border border-border px-3 py-1.5 text-sm hover:bg-muted cursor-pointer">
                      <UserCircle2 className="w-4 h-4 text-muted-foreground" />
                      <span className="max-w-32 truncate">{user?.display_name || user?.email || "User"}</span>
                    </div>
                  </Link>
                  {permissions.includes("users.manage") && (
                    <Link href="/users" className="hidden sm:flex">
                      <div className="flex items-center gap-2 rounded-lg border border-border px-3 py-1.5 text-sm hover:bg-muted cursor-pointer">
                        <Users className="w-4 h-4 text-muted-foreground" />
                        <span>{i18n.t("nav.users")}</span>
                      </div>
                    </Link>
                  )}
                  <IconButton
                    onClick={logout}
                    label={i18n.t("a11y.sign_out")}
                    className="hover:bg-muted text-muted-foreground hover:text-foreground"
                    data-testid="button-logout"
                  >
                    <LogOut className="w-4 h-4" />
                  </IconButton>
                </>
              ) : (
                <>
                  <Link href="/login">
                    <div className="flex items-center rounded-md border border-border px-2 py-1 text-xs sm:px-3 sm:py-1.5 sm:text-sm hover:bg-muted cursor-pointer" data-testid="button-login">
                      {i18n.t("auth.signIn")}
                    </div>
                  </Link>
                  <Link href="/register" className="hidden sm:flex">
                    <div className="flex items-center rounded-lg bg-primary px-3 py-1.5 text-sm font-medium text-primary-foreground hover:bg-primary/90 cursor-pointer">
                      {i18n.t("auth.register")}
                    </div>
                  </Link>
                </>
              )}
              <button
                onClick={i18n.toggleLang}
                className="min-h-[44px] min-w-[44px] p-2 rounded-lg hover:bg-muted text-muted-foreground hover:text-foreground text-xs font-semibold transition-colors"
                data-testid="toggle-lang"
                title="Switch language"
              >
                {i18n.t("lang.toggle")}
              </button>
              <button
                onClick={toggleTheme}
                className="min-h-[44px] min-w-[44px] p-2 rounded-lg hover:bg-muted text-muted-foreground hover:text-foreground transition-colors"
                data-testid="toggle-theme"
                title={i18n.t("theme.toggle")}
              >
                {theme === "dark" ? <Sun className="w-4 h-4" /> : <Moon className="w-4 h-4" />}
              </button>
            </div>
          </header>

          <main className="group/support-widget flex-1 overflow-y-auto" data-feedback-open={openSupportPanel === "feedback"}>
            <div className="max-w-6xl mx-auto px-4 sm:px-6 py-6">
              {children}
            </div>
          </main>
          <SiteFooter />
        </div>
      </div>
      <SupportWidget onOpenChange={setOpenSupportPanel} />
      </>
    </I18nContext.Provider>
  );
}
