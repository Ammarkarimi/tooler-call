import type { ReactNode } from "react";

export interface RankedItem {
  key: string;
  label: ReactNode;
  value: number;
  /** Text for the bar's tooltip / accessible name. */
  title?: string;
}

interface RankedBarsProps {
  items: RankedItem[];
  format?: (value: number) => string;
  /** Show at most this many rows; the rest fold into "Other". */
  limit?: number;
  label: string;
  emptyText?: string;
}

/** Horizontal bars, largest first, one hue, value at the tip of every bar. */
export function RankedBars({ items, format = (v) => v.toLocaleString(), limit = 8, label, emptyText = "Nothing yet." }: RankedBarsProps) {
  const sorted = [...items].sort((a, b) => b.value - a.value);
  let rows = sorted;
  if (sorted.length > limit) {
    const rest = sorted.slice(limit - 1);
    rows = [
      ...sorted.slice(0, limit - 1),
      { key: "__other", label: `Other (${rest.length})`, value: rest.reduce((s, r) => s + r.value, 0) },
    ];
  }
  const max = Math.max(0, ...rows.map((r) => r.value));
  const total = rows.reduce((s, r) => s + r.value, 0);
  if (rows.length === 0 || max === 0) return <div className="viz-empty-box muted">{emptyText}</div>;
  return (
    <ul className="ranked" aria-label={label}>
      {rows.map((row) => {
        const pct = (row.value / max) * 100;
        const share = total > 0 ? Math.round((row.value / total) * 100) : 0;
        return (
          <li
            key={row.key}
            className="ranked-row"
            tabIndex={0}
            title={`${row.title ?? (typeof row.label === "string" ? row.label : row.key)}: ${format(row.value)} (${share}%)`}
          >
            <span className="ranked-label">{row.label}</span>
            <span className="ranked-track">
              <span className="ranked-bar" style={{ width: `max(3px, calc((100% - 64px) * ${pct / 100}))` }} />
              <span className="ranked-value tabular">{format(row.value)}</span>
            </span>
          </li>
        );
      })}
    </ul>
  );
}
