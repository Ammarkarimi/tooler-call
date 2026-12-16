import { useState, type KeyboardEvent } from "react";
import { columnPath, niceTicks, shortDate, useElementWidth } from "./scale";

export interface ColumnSeries {
  key: string;
  label: string;
  color: string;
}

export interface ColumnDatum {
  date: string;
  values: Record<string, number>;
}

interface DailyColumnsProps {
  data: ColumnDatum[];
  /** One series → plain columns; several → stacked in the given order (first at the baseline). */
  series: ColumnSeries[];
  format: (value: number) => string;
  axisFormat: (value: number) => string;
  height?: number;
  label: string;
  emptyText?: string;
}

const M = { top: 10, right: 6, bottom: 24, left: 48 };
const GAP = 2; // surface gap between stacked segments

/** Columns over days with hairline grid, hover/focus tooltip, stacked when several series. */
export function DailyColumns({ data, series, format, axisFormat, height = 220, label, emptyText = "No activity in this period." }: DailyColumnsProps) {
  const [ref, width] = useElementWidth<HTMLDivElement>();
  const [hover, setHover] = useState<number | null>(null);

  const totals = data.map((d) => series.reduce((sum, s) => sum + (d.values[s.key] ?? 0), 0));
  const max = Math.max(0, ...totals);
  const ticks = niceTicks(max || 1);
  const top = ticks[ticks.length - 1];
  const plotW = Math.max(0, width - M.left - M.right);
  const plotH = height - M.top - M.bottom;
  const n = data.length;
  const band = n > 0 ? plotW / n : 0;
  const barW = Math.max(1, Math.min(24, band * 0.64));
  const y = (v: number) => M.top + plotH - (v / top) * plotH;
  const maxLabels = Math.max(2, Math.floor(plotW / 64));
  const every = Math.max(1, Math.ceil(n / maxLabels));

  const onKey = (event: KeyboardEvent) => {
    if (n === 0) return;
    if (event.key === "ArrowRight") {
      event.preventDefault();
      setHover((h) => Math.min(n - 1, (h ?? -1) + 1));
    } else if (event.key === "ArrowLeft") {
      event.preventDefault();
      setHover((h) => Math.max(0, (h ?? n) - 1));
    } else if (event.key === "Home") {
      setHover(0);
    } else if (event.key === "End") {
      setHover(n - 1);
    } else if (event.key === "Escape") {
      setHover(null);
    }
  };

  const hovered = hover !== null ? data[hover] : null;
  const tipLeft = hover !== null ? M.left + band * hover + band / 2 : 0;
  const flip = tipLeft > width * 0.62;

  return (
    <div ref={ref} className="viz viz-columns" style={{ height }} onPointerLeave={() => setHover(null)}>
      {width > 0 && (
        <svg
          width={width}
          height={height}
          role="group"
          aria-label={`${label}. Use the left and right arrow keys to read each day.`}
          tabIndex={0}
          onKeyDown={onKey}
          onFocus={() => setHover((h) => h ?? n - 1)}
          onBlur={() => setHover(null)}
          className="viz-svg"
        >
          {/* grid + y ticks */}
          {ticks.map((t) => (
            <g key={t}>
              <line x1={M.left} x2={width - M.right} y1={y(t)} y2={y(t)} className={t === 0 ? "viz-baseline" : "viz-grid"} />
              <text x={M.left - 8} y={y(t)} dy="0.32em" textAnchor="end" className="viz-tick">
                {axisFormat(t)}
              </text>
            </g>
          ))}
          {/* hover band */}
          {hover !== null && (
            <rect x={M.left + band * hover} y={M.top} width={band} height={plotH} className="viz-hover-band" />
          )}
          {/* columns */}
          {data.map((d, i) => {
            const x = M.left + band * i + (band - barW) / 2;
            let base = 0;
            const segments = series.map((s, si) => {
              const v = d.values[s.key] ?? 0;
              const y0 = y(base);
              const y1 = y(base + v);
              base += v;
              const isTop = series.slice(si + 1).every((rest) => (d.values[rest.key] ?? 0) === 0);
              const gap = si > 0 && v > 0 && y0 - y1 > GAP + 1 ? GAP : 0;
              const h = y0 - y1 - gap;
              if (v <= 0 || h <= 0.25) return null;
              return isTop ? (
                <path key={s.key} d={columnPath(x, y1, barW, h, 4)} fill={s.color} />
              ) : (
                <rect key={s.key} x={x} y={y1} width={barW} height={h} fill={s.color} />
              );
            });
            return <g key={d.date}>{segments}</g>;
          })}
          {/* x labels */}
          {data.map((d, i) =>
            (n - 1 - i) % every === 0 ? (
              <text key={d.date} x={M.left + band * i + band / 2} y={height - 6} textAnchor="middle" className="viz-tick">
                {shortDate(d.date)}
              </text>
            ) : null,
          )}
          {/* hit targets: the whole day band */}
          {data.map((d, i) => (
            <rect
              key={d.date}
              x={M.left + band * i}
              y={M.top}
              width={band}
              height={plotH}
              fill="transparent"
              onPointerEnter={() => setHover(i)}
              onPointerMove={() => setHover(i)}
            />
          ))}
          {max === 0 && (
            <text x={M.left + plotW / 2} y={M.top + plotH / 2} textAnchor="middle" className="viz-empty">
              {emptyText}
            </text>
          )}
        </svg>
      )}
      {hovered && hover !== null && (
        <div
          className="viz-tooltip"
          role="status"
          style={{
            left: flip ? undefined : tipLeft + 12,
            right: flip ? width - tipLeft + 12 : undefined,
            top: M.top,
          }}
        >
          <div className="viz-tooltip-title">{shortDate(hovered.date)}</div>
          {[...series].reverse().map((s) => (
            <div key={s.key} className="viz-tooltip-row">
              <span className="viz-tooltip-key" style={{ background: s.color }} aria-hidden />
              <strong className="tabular">{format(hovered.values[s.key] ?? 0)}</strong>
              <span className="viz-tooltip-label">{s.label}</span>
            </div>
          ))}
          {series.length > 1 && (
            <div className="viz-tooltip-row viz-tooltip-total">
              <span className="viz-tooltip-key viz-tooltip-key-none" aria-hidden />
              <strong className="tabular">{format(totals[hover])}</strong>
              <span className="viz-tooltip-label">total</span>
            </div>
          )}
        </div>
      )}
    </div>
  );
}
