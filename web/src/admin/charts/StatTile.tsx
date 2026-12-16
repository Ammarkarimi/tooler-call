import { useState, type ReactNode } from "react";
import { shortDate } from "./scale";

interface SparkPoint {
  date: string;
  value: number;
}

/** Small trend line in the de-emphasis ink, latest point in the accent, with a hover readout. */
export function Sparkline({ points, format, label }: { points: SparkPoint[]; format: (v: number) => string; label: string }) {
  const [hover, setHover] = useState<number | null>(null);
  const W = 120;
  const H = 32;
  const pad = 4;
  if (points.length < 2) return null;
  const max = Math.max(...points.map((p) => p.value), 0);
  const x = (i: number) => pad + (i / (points.length - 1)) * (W - pad * 2);
  const y = (v: number) => (max > 0 ? H - pad - (v / max) * (H - pad * 2) : H - pad);
  const d = points.map((p, i) => `${i === 0 ? "M" : "L"}${x(i).toFixed(1)},${y(p.value).toFixed(1)}`).join(" ");
  const last = points.length - 1;
  const shown = hover ?? last;
  return (
    <div className="sparkline" onPointerLeave={() => setHover(null)}>
      <svg
        viewBox={`0 0 ${W} ${H}`}
        width={W}
        height={H}
        role="img"
        aria-label={`${label} trend: ${points.map((p) => `${shortDate(p.date)} ${format(p.value)}`).join(", ")}`}
        onPointerMove={(e) => {
          const rect = e.currentTarget.getBoundingClientRect();
          const rel = ((e.clientX - rect.left) / rect.width) * W;
          const i = Math.round(((rel - pad) / (W - pad * 2)) * (points.length - 1));
          setHover(Math.max(0, Math.min(last, i)));
        }}
      >
        <path d={d} className="sparkline-line" />
        {hover !== null && <line x1={x(hover)} x2={x(hover)} y1={0} y2={H} className="sparkline-cross" />}
        <circle cx={x(shown)} cy={y(points[shown].value)} r={3.5} className="sparkline-dot" />
      </svg>
      {hover !== null && (
        <div className="sparkline-tip" role="status">
          <strong className="tabular">{format(points[hover].value)}</strong>
          <span>{shortDate(points[hover].date)}</span>
        </div>
      )}
    </div>
  );
}

interface StatTileProps {
  label: string;
  value: ReactNode;
  sub?: ReactNode;
  icon?: ReactNode;
  trend?: SparkPoint[];
  trendFormat?: (v: number) => string;
  loading?: boolean;
}

/** label · value · context line · optional sparkline. */
export function StatTile({ label, value, sub, icon, trend, trendFormat = (v) => v.toLocaleString(), loading }: StatTileProps) {
  return (
    <div className="card stat-tile">
      <div className="stat-label">
        {icon && <span className="stat-icon" aria-hidden>{icon}</span>}
        {label}
      </div>
      <div className="stat-main">
        {loading ? (
          <span className="skeleton skeleton-block" style={{ width: "60%", height: 28, marginTop: 6 }} />
        ) : (
          <div className="stat-value">{value}</div>
        )}
        {!loading && trend && <Sparkline points={trend} format={trendFormat} label={label} />}
      </div>
      {sub && <div className="stat-sub">{sub}</div>}
    </div>
  );
}
