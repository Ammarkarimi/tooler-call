import { useState, type ReactNode } from "react";
import { ChartColumn, Table2 } from "lucide-react";

export interface TableView {
  columns: string[];
  rows: (string | number)[][];
  /** Column indexes that hold numbers (right-aligned, tabular). */
  numeric?: number[];
}

interface ChartCardProps {
  title: ReactNode;
  subtitle?: ReactNode;
  /** Controls in the header (e.g. a metric switch). */
  controls?: ReactNode;
  legend?: { label: string; color: string; shape?: "rect" | "line" }[];
  table?: TableView;
  children: ReactNode;
  className?: string;
  dimmed?: boolean;
}

/** A chart container with a title, optional legend, and a table-view twin. */
export function ChartCard({ title, subtitle, controls, legend, table, children, className = "", dimmed }: ChartCardProps) {
  const [showTable, setShowTable] = useState(false);
  return (
    <figure className={`card chart-card ${className}`}>
      <div className="chart-card-head">
        <div className="chart-card-titles">
          <figcaption className="chart-title">{title}</figcaption>
          {subtitle && <div className="chart-subtitle">{subtitle}</div>}
        </div>
        <div className="chart-card-controls">
          {controls}
          {table && (
            <button
              type="button"
              className="btn btn-ghost btn-icon btn-sm"
              onClick={() => setShowTable((s) => !s)}
              aria-pressed={showTable}
              aria-label={showTable ? "Show chart" : "Show as table"}
              title={showTable ? "Show chart" : "Show as table"}
            >
              {showTable ? <ChartColumn size={15} /> : <Table2 size={15} />}
            </button>
          )}
        </div>
      </div>
      {legend && legend.length > 1 && !showTable && (
        <ul className="chart-legend" aria-label="Legend">
          {legend.map((item) => (
            <li key={item.label}>
              <span
                className={item.shape === "line" ? "legend-key legend-line" : "legend-key"}
                style={{ background: item.color }}
                aria-hidden
              />
              {item.label}
            </li>
          ))}
        </ul>
      )}
      <div className={dimmed ? "chart-body chart-dimmed" : "chart-body"}>
        {showTable && table ? (
          <div className="chart-table-wrap">
            <table className="table table-compact">
              <thead>
                <tr>
                  {table.columns.map((c, i) => (
                    <th key={c} className={table.numeric?.includes(i) ? "num" : undefined}>
                      {c}
                    </th>
                  ))}
                </tr>
              </thead>
              <tbody>
                {table.rows.map((row, r) => (
                  <tr key={r}>
                    {row.map((cell, i) => (
                      <td key={i} className={table.numeric?.includes(i) ? "num" : undefined}>
                        {cell}
                      </td>
                    ))}
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        ) : (
          children
        )}
      </div>
    </figure>
  );
}
