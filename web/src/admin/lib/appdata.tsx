import { createContext, useCallback, useContext, useEffect, useMemo, useState, type ReactNode } from "react";
import { api } from "@shared/api";
import type { PublicConfig } from "@shared/types";

interface AppDataValue {
  config: PublicConfig | null;
  configError: unknown;
  /** Reload the public config (after changing keys or settings). */
  refreshConfig: () => Promise<PublicConfig | null>;
}

const AppDataContext = createContext<AppDataValue | null>(null);

/** Data many pages need: the public config (models, tools, limits, key status). */
export function AppDataProvider({ children }: { children: ReactNode }) {
  const [config, setConfig] = useState<PublicConfig | null>(null);
  const [configError, setConfigError] = useState<unknown>(null);

  const refreshConfig = useCallback(async () => {
    try {
      const next = await api.config();
      setConfig(next);
      setConfigError(null);
      return next;
    } catch (err) {
      setConfigError(err);
      return null;
    }
  }, []);

  useEffect(() => {
    void refreshConfig();
  }, [refreshConfig]);

  const value = useMemo(() => ({ config, configError, refreshConfig }), [config, configError, refreshConfig]);
  return <AppDataContext.Provider value={value}>{children}</AppDataContext.Provider>;
}

export function useAppData(): AppDataValue {
  const ctx = useContext(AppDataContext);
  if (!ctx) throw new Error("useAppData outside AppDataProvider");
  return ctx;
}
