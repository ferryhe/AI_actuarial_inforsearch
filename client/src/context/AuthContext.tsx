import { createContext, useContext, useEffect, useState, useCallback, useRef } from "react";
import { useLocation } from "wouter";
import { apiGet, apiPost, ApiError, setStoredAuthToken } from "@/lib/api";

export interface AuthUser {
  id: number | null;
  email: string | null;
  display_name: string;
  role: string;
  is_active: boolean;
}

interface AuthMeResponse {
  success?: boolean;
  data?: {
    require_auth?: boolean;
    authenticated?: boolean;
    user?: AuthUser | null;
    permissions?: string[];
  };
}

interface AuthContextValue {
  user: AuthUser | null;
  permissions: string[];
  isLoading: boolean;
  isLoggedIn: boolean;
  requireAuth: boolean;
  readerScope: number | null;
  refresh: () => Promise<void>;
  logout: () => Promise<void>;
}

let nextReaderScope = 0;

const AuthContext = createContext<AuthContextValue>({
  user: null,
  permissions: [],
  isLoading: true,
  isLoggedIn: false,
  requireAuth: false,
  readerScope: null,
  refresh: async () => {},
  logout: async () => {},
});

export function AuthProvider({ children }: { children: React.ReactNode }) {
  const [user, setUser] = useState<AuthUser | null>(null);
  const [permissions, setPermissions] = useState<string[]>([]);
  const [isLoading, setIsLoading] = useState(true);
  const [requireAuth, setRequireAuth] = useState(false);
  const [readerScope, setReaderScope] = useState<number | null>(null);
  const refreshSequence = useRef(0);
  const [, navigate] = useLocation();

  const refresh = useCallback(async () => {
    const request = ++refreshSequence.current;
    setReaderScope(null);
    try {
      const result = await apiGet<AuthMeResponse>("/api/auth/me");
      if (request !== refreshSequence.current) return;
      const auth = result.data;
      setUser(auth?.user || null);
      setPermissions(auth?.permissions || []);
      setRequireAuth(!!auth?.require_auth);
    } catch (reason: unknown) {
      if (request !== refreshSequence.current) return;
      setUser(null);
      setPermissions([]);
      setRequireAuth(reason instanceof ApiError && reason.status === 401);
    } finally {
      if (request === refreshSequence.current) {
        setReaderScope(++nextReaderScope);
        setIsLoading(false);
      }
    }
  }, []);

  const logout = useCallback(async () => {
    ++refreshSequence.current;
    setReaderScope(null);
    try {
      await apiPost("/api/auth/logout");
    } catch {}
    setStoredAuthToken("", true);
    setUser(null);
    setPermissions([]);
    setRequireAuth(false);
    await refresh();
    navigate("/");
  }, [navigate, refresh]);

  useEffect(() => {
    refresh();
  }, [refresh]);

  return (
    <AuthContext.Provider value={{ user, permissions, isLoading, isLoggedIn: !!user, requireAuth, readerScope, refresh, logout }}>
      {children}
    </AuthContext.Provider>
  );
}

export function useAuth() {
  return useContext(AuthContext);
}
