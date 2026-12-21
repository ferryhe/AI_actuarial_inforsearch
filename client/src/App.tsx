import { Component, lazy, Suspense, useEffect, type ReactNode } from "react";
import { Switch, Route, useLocation } from "wouter";
import Layout from "@/components/Layout";
import Globe from "@/pages/Globe";
import { AuthProvider, useAuth } from "@/context/AuthContext";
import { regProdDefaultLang, useI18n } from "@/hooks/use-i18n";

const Categories = lazy(() => import("@/pages/Categories"));
const Chat = lazy(() => import("@/pages/Chat"));
const Database = lazy(() => import("@/pages/Database"));
const FileDetail = lazy(() => import("@/pages/FileDetail"));
const FilePreview = lazy(() => import("@/pages/FilePreview"));
const Dashboard = lazy(() => import("@/pages/Dashboard"));
const KBDetail = lazy(() => import("@/pages/KBDetail"));
const Knowledge = lazy(() => import("@/pages/Knowledge"));
const Login = lazy(() => import("@/pages/Login"));
const LogsPage = lazy(() => import("@/pages/Logs"));
const Profile = lazy(() => import("@/pages/Profile"));
const Register = lazy(() => import("@/pages/Register"));
declare const __REG_PROD__: boolean;
const RegProd = lazy(() => import("@/pages/RegProd"));
const SettingsPage = lazy(() => import("@/pages/Settings"));
const SourcePortals = lazy(() => import("@/pages/SourcePortals"));
const SourcePortalDetail = lazy(() => import("@/pages/SourcePortals").then((page) => ({
  default: page.SourcePortalDetail,
})));
const Tasks = lazy(() => import("@/pages/Tasks"));
const Users = lazy(() => import("@/pages/Users"));
const Weekly = lazy(() => import("@/pages/Weekly"));

function RouteStatus({ failed = false }: { failed?: boolean }) {
  const { t } = useI18n(/^\/reg_prod\/?$/.test(window.location.pathname) ? regProdDefaultLang() : undefined);
  return (
    <div className="flex min-h-[50vh] flex-col items-center justify-center gap-3 text-sm text-muted-foreground">
      {failed ? (
        <>
          <p role="alert">{t("route.load_failed")}</p>
          <button className="text-primary underline" onClick={() => window.location.reload()}>
            {t("common.refresh")}
          </button>
        </>
      ) : <p role="status">{t("route.loading")}</p>}
    </div>
  );
}

class RouteErrorBoundary extends Component<{ children: ReactNode }, { failed: boolean }> {
  state = { failed: false };

  static getDerivedStateFromError() {
    return { failed: true };
  }

  render() {
    return this.state.failed ? <RouteStatus failed /> : this.props.children;
  }
}

function RouteContent({ children }: { children: ReactNode }) {
  const [location] = useLocation();
  return (
    <RouteErrorBoundary key={location}>
      <Suspense fallback={<RouteStatus />}>{children}</Suspense>
    </RouteErrorBoundary>
  );
}

/** Redirects to /login when require_auth is enabled and the user is not signed in. */
function RequireAuth({ children }: { children: React.ReactNode }) {
  const { isLoading, isLoggedIn, requireAuth } = useAuth();
  const [, navigate] = useLocation();

  useEffect(() => {
    if (!isLoading && requireAuth && !isLoggedIn) {
      navigate("/login");
    }
  }, [isLoading, requireAuth, isLoggedIn, navigate]);

  if (isLoading) return null;
  if (requireAuth && !isLoggedIn) {
    return null;
  }
  return <>{children}</>;
}

function RequirePermission({ permission, children }: { permission: string; children: React.ReactNode }) {
  const { isLoading, permissions, requireAuth, isLoggedIn } = useAuth();
  const [, navigate] = useLocation();
  const hasPermission = permissions.includes(permission);

  useEffect(() => {
    if (!isLoading && requireAuth && !isLoggedIn && !hasPermission) {
      navigate("/login");
    }
  }, [isLoading, requireAuth, isLoggedIn, hasPermission, navigate]);

  if (isLoading) return null;
  if (requireAuth && !isLoggedIn && !hasPermission) return null;
  if (!hasPermission) {
    return (
      <div className="flex min-h-[50vh] items-center justify-center text-sm text-muted-foreground" data-testid="text-forbidden">
        403 — insufficient permissions
      </div>
    );
  }
  return <>{children}</>;
}

function Router() {
  return (
    <Switch>
      <Route path="/login"><RouteContent><Login /></RouteContent></Route>
      <Route path="/register"><RouteContent><Register /></RouteContent></Route>
      <Route>
        <Layout>
          <RouteContent>
            <Switch>
              <Route path="/dashboard">
                <RequirePermission permission="stats.read">
                  <Dashboard />
                </RequirePermission>
              </Route>
              <Route path="/database" component={Database} />
              <Route path="/source-portals/:portalKey" component={SourcePortalDetail} />
              <Route path="/source-portals" component={SourcePortals} />
              {__REG_PROD__ && <Route path={/^\/reg_prod\/?$/} component={RegProd} />}
              <Route path={/^\/(?:globe\/?)?$/}>
                <RequirePermission permission="files.read">
                  <Globe />
                </RequirePermission>
              </Route>
              <Route path="/weekly">
                <RequirePermission permission="files.read">
                  <Weekly />
                </RequirePermission>
              </Route>
              <Route path="/categories">
                <RequirePermission permission="files.read">
                  <Categories />
                </RequirePermission>
              </Route>
              <Route path="/file-detail" component={FileDetail} />
              <Route path="/file-preview" component={FilePreview} />
              <Route path="/chat" component={Chat} />
              <Route path="/tasks">
                <RequirePermission permission="tasks.view">
                  <Tasks />
                </RequirePermission>
              </Route>
              <Route path="/logs">
                <RequirePermission permission="logs.task.read">
                  <LogsPage />
                </RequirePermission>
              </Route>
              <Route path="/knowledge/:kbId">
                <RequirePermission permission="catalog.read">
                  <KBDetail />
                </RequirePermission>
              </Route>
              <Route path="/knowledge">
                <RequirePermission permission="catalog.read">
                  <Knowledge />
                </RequirePermission>
              </Route>
              <Route path="/settings">
                <RequirePermission permission="config.write">
                  <SettingsPage />
                </RequirePermission>
              </Route>
              <Route path="/users">
                <RequirePermission permission="users.manage">
                  <Users />
                </RequirePermission>
              </Route>
              <Route path="/profile">
                <RequireAuth>
                  <Profile />
                </RequireAuth>
              </Route>
              <Route>
                <div className="flex items-center justify-center py-32 text-muted-foreground" data-testid="text-not-found">
                  404
                </div>
              </Route>
            </Switch>
          </RouteContent>
        </Layout>
      </Route>
    </Switch>
  );
}

export default function App() {
  return (
    <AuthProvider>
      <Router />
    </AuthProvider>
  );
}
