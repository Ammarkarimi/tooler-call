// Toolbox categories: grouping, ordering and search for the tool pickers and Tools pages of both apps.

import { useCallback, useState } from "react";
import {
  Calculator,
  CloudSun,
  Code,
  Database,
  Eye,
  FileText,
  Globe,
  Landmark,
  Library,
  Microscope,
  Package,
  Shield,
  Wrench,
  type LucideIcon,
} from "lucide-react";

/** The server's categories, in display order. A tool without one is "General". */
export const TOOL_CATEGORIES = [
  "Software engineering",
  "Packages",
  "Security",
  "Web",
  "Research",
  "Knowledge",
  "Data",
  "Math",
  "Text",
  "Geo & weather",
  "Finance",
  "Vision",
  "General",
] as const;

export const DEFAULT_CATEGORY = "General";

/** With more tools than this picked, the server's tool router shortlists the ones that fit each question. */
export const ROUTER_THRESHOLD = 16;
export const ROUTER_HINT = "With many tools picked, Tooler shortlists the ones that fit each question.";

/** Above this many tools, category sections start collapsed. */
export const COLLAPSE_THRESHOLD = 24;

const CATEGORY_ICONS: Record<string, LucideIcon> = {
  "Software engineering": Code,
  Packages: Package,
  Security: Shield,
  Web: Globe,
  Research: Microscope,
  Knowledge: Library,
  Data: Database,
  Math: Calculator,
  Text: FileText,
  "Geo & weather": CloudSun,
  Finance: Landmark,
  Vision: Eye,
  General: Wrench,
};

export function categoryIcon(category: string): LucideIcon {
  return CATEGORY_ICONS[category] ?? Wrench;
}

export function toolCategory(tool: { category?: string | null }): string {
  const c = tool.category?.trim();
  return c ? c : DEFAULT_CATEGORY;
}

const KNOWN: readonly string[] = TOOL_CATEGORIES;

function categoryRank(category: string): number {
  const i = KNOWN.indexOf(category);
  if (i >= 0) return i;
  // Unknown categories go after the known ones but before "General".
  return KNOWN.length - 1.5;
}

export function compareCategories(a: string, b: string): number {
  return categoryRank(a) - categoryRank(b) || a.localeCompare(b);
}

export interface ToolGroup<T> {
  category: string;
  tools: T[];
}

/** Group tools by category (in TOOL_CATEGORIES order), keeping the given order inside each group. */
export function groupToolsByCategory<T extends { category?: string | null }>(tools: T[]): ToolGroup<T>[] {
  const map = new Map<string, T[]>();
  for (const tool of tools) {
    const c = toolCategory(tool);
    const list = map.get(c);
    if (list) list.push(tool);
    else map.set(c, [tool]);
  }
  return [...map.entries()].sort(([a], [b]) => compareCategories(a, b)).map(([category, list]) => ({ category, tools: list }));
}

/** Categories present in a tool list, in display order, with their sizes. */
export function categoryCounts(tools: { category?: string | null }[]): { category: string; count: number }[] {
  return groupToolsByCategory(tools).map((g) => ({ category: g.category, count: g.tools.length }));
}

/** Case-insensitive match on the tool's name (with or without underscores) and description. */
export function toolMatchesQuery(tool: { name: string; description?: string | null }, query: string): boolean {
  const q = query.trim().toLowerCase();
  if (!q) return true;
  const name = tool.name.toLowerCase();
  return name.includes(q) || name.replace(/_/g, " ").includes(q) || (tool.description ?? "").toLowerCase().includes(q);
}

/** A stable id fragment for a category ("Geo & weather" → "geo-weather"). */
export function categorySlug(category: string): string {
  return category.toLowerCase().replace(/[^a-z0-9]+/g, "-").replace(/^-|-$/g, "") || "general";
}

/**
 * Open/closed state of category sections. `defaultOpen` applies to sections the user has not toggled;
 * "Expand all" / "Collapse all" reset every section.
 */
export function useCategorySections(defaultOpen: boolean) {
  const [overrides, setOverrides] = useState<Record<string, boolean>>({});
  const [base, setBase] = useState<boolean | null>(null);
  const fallback = base ?? defaultOpen;
  const isOpen = useCallback((category: string) => overrides[category] ?? fallback, [overrides, fallback]);
  const toggle = useCallback(
    (category: string) => setOverrides((prev) => ({ ...prev, [category]: !(prev[category] ?? fallback) })),
    [fallback],
  );
  const setAll = useCallback((open: boolean) => {
    setBase(open);
    setOverrides({});
  }, []);
  return { isOpen, toggle, setAll };
}
