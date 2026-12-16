import { createContext, useCallback, useContext, useEffect, useMemo, useRef, useState, type ReactNode } from "react";
import { api, ApiError, onUnauthorized, tokens } from "@shared/api";
import type { AdminStatus, AuthToken } from "@shared/types";

export type AuthPhase = "loading" | "offline" | "setup" | "anonymous" | "authed";

interface AuthContextValue {
  phase: AuthPhase;
  status: AdminStatus | null;
  expiresAt: string | null;
  /** A note for the login screen, e.g. "Your session expired". */
  notice: string | null;
  login: (password: string) => Promise<void>;
  setup: (code: string, password: string) => Promise<void>;
  logout: (notice?: string) => void;
  /** Store a new token (after a password change). */
  replaceToken: (token: AuthToken) => void;
  retry: () => void;
}

const AuthContext = createContext<AuthContextValue | null>(null);

const RETURN_KEY = "tooler.admin.returnTo";

/** Remember where to go after signing in (survives a reload of the login page). */
export function rememberReturnTo(path: string | null): void {
  try {
    if (path && !path.startsWith("/login") && !path.startsWith("/setup")) sessionStorage.setItem(RETURN_KEY, path);
    else sessionStorage.removeItem(RETURN_KEY);
  } catch {
    /* ignore */
  }
}

export function peekReturnTo(): string | null {
  try {
    return sessionStorage.getItem(RETURN_KEY);
  } catch {
    return null;
  }
}

export function takeReturnTo(): string | null {
  try {
    const value = sessionStorage.getItem(RETURN_KEY);
    sessionStorage.removeItem(RETURN_KEY);
    return value;
  } catch {
    return null;
  }
}

export function AuthProvider({ children }: { children: ReactNode }) {
  const [phase, setPhase] = useState<AuthPhase>("loading");
  const [status, setStatus] = useState<AdminStatus | null>(null);
  const [expiresAt, setExpiresAt] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [attempt, setAttempt] = useState(0);
  const phaseRef = useRef(phase);
  phaseRef.current = phase;

  useEffect(() => {
    let cancelled = false;
    (async () => {
      setPhase("loading");
      let st: AdminStatus;
      try {
        st = await api.admin.status();
      } catch {
        if (!cancelled) setPhase("offline");
        return;
      }
      if (cancelled) return;
      setStatus(st);
      if (st.setup_required) {
        tokens.setAdmin(null);
        setPhase("setup");
        return;
      }
      if (!tokens.getAdmin()) {
        setPhase("anonymous");
        return;
      }
      try {
        const me = await api.admin.me();
        if (cancelled) return;
        setExpiresAt(me.expires_at);
        setPhase("authed");
      } catch (err) {
        if (cancelled) return;
        if (err instanceof ApiError && (err.status === 401 || err.status === 403)) {
          tokens.setAdmin(null);
          setNotice("Your session has expired. Sign in again.");
          setPhase("anonymous");
        } else {
          setPhase("offline");
        }
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [attempt]);

  // Any 401 while signed in means the token is no longer valid.
  useEffect(() => {
    onUnauthorized((err) => {
      if (phaseRef.current !== "authed") return;
      if (err.code !== "unauthorized" && err.code !== "http_error") return;
      tokens.setAdmin(null);
      setExpiresAt(null);
      setNotice("Your session has expired. Sign in again.");
      setPhase("anonymous");
    });
    return () => onUnauthorized(null);
  }, []);

  const accept = useCallback((token: AuthToken) => {
    tokens.setAdmin(token.token);
    setExpiresAt(token.expires_at);
    setNotice(null);
    setPhase("authed");
  }, []);

  const login = useCallback(
    async (password: string) => {
      accept(await api.admin.login(password));
    },
    [accept],
  );

  const setup = useCallback(
    async (code: string, password: string) => {
      const token = await api.admin.setup(code, password);
      setStatus((prev) => (prev ? { ...prev, setup_required: false } : { setup_required: false, password_from_env: false }));
      accept(token);
    },
    [accept],
  );

  const logout = useCallback((message?: string) => {
    tokens.setAdmin(null);
    rememberReturnTo(null);
    setExpiresAt(null);
    setNotice(message ?? null);
    setPhase("anonymous");
  }, []);

  const value = useMemo<AuthContextValue>(
    () => ({
      phase,
      status,
      expiresAt,
      notice,
      login,
      setup,
      logout,
      replaceToken: accept,
      retry: () => setAttempt((n) => n + 1),
    }),
    [phase, status, expiresAt, notice, login, setup, logout, accept],
  );

  return <AuthContext.Provider value={value}>{children}</AuthContext.Provider>;
}

export function useAuth(): AuthContextValue {
  const ctx = useContext(AuthContext);
  if (!ctx) throw new Error("useAuth outside AuthProvider");
  return ctx;
}
