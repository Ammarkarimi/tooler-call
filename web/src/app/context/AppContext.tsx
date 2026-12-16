// Loads the public config once and gates the app: a friendly retry screen while the
// server cannot be reached, and the access-code screen when the server asks for one
// (user_access "code" without a token, or any 401 from the API).

import { createContext, useCallback, useContext, useEffect, useRef, useState, type ReactNode } from "react";
import { ApiError, api, onUnauthorized, tokens } from "@shared/api";
import type { PublicConfig } from "@shared/types";
import { AccessCodeScreen } from "../components/AccessCodeScreen";
import { FullPageError, FullPageLoading } from "../components/FullPageState";

interface AppContextValue {
  config: PublicConfig;
  refreshConfig: () => Promise<void>;
  /** Call when a request outside api.* (e.g. the event stream) is rejected with 401. */
  handleUnauthorized: () => void;
  /** Incremented after signing in again, so pages can refetch. */
  authEpoch: number;
}

const AppContext = createContext<AppContextValue | null>(null);

export function useAppConfig(): AppContextValue {
  const value = useContext(AppContext);
  if (!value) throw new Error("useAppConfig must be used inside <AppProvider>");
  return value;
}

export function AppProvider({ children }: { children: ReactNode }) {
  const [config, setConfig] = useState<PublicConfig | null>(null);
  const [error, setError] = useState<ApiError | null>(null);
  const [needsLogin, setNeedsLogin] = useState(false);
  const [authEpoch, setAuthEpoch] = useState(0);
  const loadingRef = useRef(false);

  const loadConfig = useCallback(async () => {
    if (loadingRef.current) return;
    loadingRef.current = true;
    try {
      const next = await api.config();
      setConfig(next);
      setError(null);
    } catch (err) {
      setError(err instanceof ApiError ? err : new ApiError(0, "network_error", String(err)));
    } finally {
      loadingRef.current = false;
    }
  }, []);

  useEffect(() => {
    void loadConfig();
  }, [loadConfig]);

  // Retry quietly while the server is unreachable at startup.
  useEffect(() => {
    if (config || !error) return;
    const timer = window.setTimeout(() => void loadConfig(), 5000);
    return () => window.clearTimeout(timer);
  }, [config, error, loadConfig]);

  const configRef = useRef<PublicConfig | null>(null);
  configRef.current = config;

  const handleUnauthorized = useCallback(() => {
    // A stored token was rejected (expired, or the access code changed): forget it.
    let cleared = false;
    if (tokens.getUser()) {
      tokens.setUser(null);
      cleared = true;
    } else if (tokens.getAdmin()) {
      tokens.setAdmin(null); // an expired admin token is useless everywhere
      cleared = true;
    }
    // Without a token to forget, only re-check the config (access may have switched to "code").
    if (cleared || configRef.current?.user_access === "code") setNeedsLogin(true);
    void loadConfig();
  }, [loadConfig]);

  useEffect(() => {
    onUnauthorized((err) => {
      if (err.code === "invalid_access_code") return; // shown by the access-code form itself
      handleUnauthorized();
    });
    return () => onUnauthorized(null);
  }, [handleUnauthorized]);

  // In open mode a 401 only means a stale token was sent; it is gone now, so remount the pages.
  useEffect(() => {
    if (needsLogin && config?.user_access === "open") {
      setNeedsLogin(false);
      setAuthEpoch((n) => n + 1);
    }
  }, [needsLogin, config]);

  if (!config) {
    if (error) return <FullPageError error={error} onRetry={loadConfig} />;
    return <FullPageLoading />;
  }

  if (config.user_access === "code" && (needsLogin || !tokens.current())) {
    return (
      <AccessCodeScreen
        appName={config.app_name}
        onSuccess={() => {
          setNeedsLogin(false);
          setAuthEpoch((n) => n + 1);
        }}
      />
    );
  }

  return (
    <AppContext.Provider value={{ config, refreshConfig: loadConfig, handleUnauthorized, authEpoch }}>
      {children}
    </AppContext.Provider>
  );
}
