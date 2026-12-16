import { useEffect } from "react";
import { useAppConfig } from "../context/AppContext";

export function useDocumentTitle(title: string | null | undefined): void {
  const { config } = useAppConfig();
  useEffect(() => {
    const app = config.app_name || "Tooler";
    document.title = title ? `${title} · ${app}` : app;
  }, [title, config.app_name]);
}
