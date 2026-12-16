import type { ReactNode } from "react";
import { Ban, CircleCheck, CircleX, Clock, LoaderCircle } from "lucide-react";

export interface StatusCounts {
  completed: number;
  failed: number;
  cancelled: number;
  running: number;
  queued: number;
}

const ORDER: { key: keyof StatusCounts; label: string; color: string; icon: ReactNode }[] = [
  { key: "completed", label: "Completed", color: "var(--success)", icon: <CircleCheck size={14} /> },
  { key: "failed", label: "Failed", color: "var(--danger)", icon: <CircleX size={14} /> },
  { key: "cancelled", label: "Cancelled", color: "var(--warning)", icon: <Ban size={14} /> },
  { key: "running", label: "Running", color: "var(--info)", icon: <LoaderCircle size={14} /> },
  { key: "queued", label: "Queued", color: "var(--text-faint)", icon: <Clock size={14} /> },
];

/** Thin segmented bar of run outcomes with a list of the figures (status = icon + label + colour). */
export function StatusBreakdown({ counts }: { counts: StatusCounts }) {
  const total = ORDER.reduce((sum, s) => sum + (counts[s.key] ?? 0), 0);
  const parts = ORDER.filter((s) => (counts[s.key] ?? 0) > 0);
  const pct = (v: number) => (total > 0 ? (v / total) * 100 : 0);
  return (
    <div className="status-breakdown">
      <div
        className="segbar"
        role="img"
        aria-label={total === 0 ? "No runs" : parts.map((p) => `${p.label} ${counts[p.key]}`).join(", ")}
      >
        {total === 0 ? (
          <span className="segbar-empty" />
        ) : (
          parts.map((p) => (
            <span
              key={p.key}
              className="segbar-part"
              style={{ flexGrow: counts[p.key], background: p.color }}
              title={`${p.label}: ${counts[p.key]} (${Math.round(pct(counts[p.key]))}%)`}
            />
          ))
        )}
      </div>
      <ul className="status-list">
        {ORDER.map((s) => (
          <li key={s.key} className={(counts[s.key] ?? 0) === 0 ? "status-list-zero" : undefined}>
            <span className="status-swatch" style={{ background: s.color }} aria-hidden />
            <span className="status-list-icon" style={{ color: s.color }} aria-hidden>
              {s.icon}
            </span>
            <span className="status-list-label">{s.label}</span>
            <span className="spacer" />
            <span className="tabular status-list-count">{(counts[s.key] ?? 0).toLocaleString()}</span>
            <span className="tabular faint status-list-pct">{total > 0 ? `${Math.round(pct(counts[s.key] ?? 0))}%` : "–"}</span>
          </li>
        ))}
      </ul>
    </div>
  );
}
