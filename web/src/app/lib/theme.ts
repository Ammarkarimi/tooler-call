// Light/dark theme: an explicit choice is stored in localStorage, otherwise the OS
// preference is followed (and tracked live). The effective theme is always written
// to <html data-theme>, which theme.css reads.

import { useSyncExternalStore } from "react";

export type Theme = "light" | "dark";

const KEY = "tooler.theme";
const listeners = new Set<() => void>();
const media: MediaQueryList | null =
  typeof window !== "undefined" && typeof window.matchMedia === "function"
    ? window.matchMedia("(prefers-color-scheme: dark)")
    : null;

function storedTheme(): Theme | null {
  try {
    const value = localStorage.getItem(KEY);
    return value === "light" || value === "dark" ? value : null;
  } catch {
    return null;
  }
}

export function resolveTheme(): Theme {
  return storedTheme() ?? (media?.matches ? "dark" : "light");
}

let current: Theme = resolveTheme();

export function applyTheme(theme: Theme): void {
  current = theme;
  document.documentElement.dataset.theme = theme;
  listeners.forEach((listener) => listener());
}

media?.addEventListener("change", () => {
  if (!storedTheme()) applyTheme(resolveTheme());
});

export function setTheme(theme: Theme): void {
  try {
    localStorage.setItem(KEY, theme);
  } catch {
    /* storage unavailable */
  }
  applyTheme(theme);
}

function subscribe(listener: () => void): () => void {
  listeners.add(listener);
  return () => listeners.delete(listener);
}

export function useTheme(): { theme: Theme; toggle: () => void } {
  const theme = useSyncExternalStore(subscribe, () => current);
  return { theme, toggle: () => setTheme(theme === "dark" ? "light" : "dark") };
}
