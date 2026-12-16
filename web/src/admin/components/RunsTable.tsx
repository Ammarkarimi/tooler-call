import { useNavigate } from "react-router-dom";
import { Image as ImageIcon } from "lucide-react";
import { formatCost, formatDuration, formatTokens, secondsBetween, timeAgo, formatDateTime } from "@shared/format";
import type { RunSummary } from "@shared/types";
import { StatusBadge } from "./ui";

export function runDuration(run: RunSummary): number | null {
  if (!run.started_at) return null;
  return secondsBetween(run.started_at, run.finished_at ?? undefined);
}

interface RunsTableProps {
  runs: RunSummary[];
  compact?: boolean;
}

/** Dense runs table; a row opens the run's detail page. */
export function RunsTable({ runs, compact }: RunsTableProps) {
  const navigate = useNavigate();
  const open = (id: string) => navigate(`/runs/${encodeURIComponent(id)}`);
  return (
    <div className="table-wrap">
      <table className={compact ? "table table-compact table-click" : "table table-click"}>
        <thead>
          <tr>
            <th>Question</th>
            <th>Status</th>
            {!compact && <th>Source</th>}
            <th>Model</th>
            {!compact && <th className="num">Steps</th>}
            <th className="num">Duration</th>
            {!compact && <th className="num">Tokens</th>}
            <th className="num">Cost</th>
            <th className="num">Created</th>
          </tr>
        </thead>
        <tbody>
          {runs.map((run) => (
            <tr
              key={run.id}
              onClick={() => open(run.id)}
              onKeyDown={(e) => {
                if (e.key === "Enter" || e.key === " ") {
                  e.preventDefault();
                  open(run.id);
                }
              }}
              tabIndex={0}
              aria-label={`Open run: ${run.question}`}
            >
              <td className="cell-question">
                <div className="cell-question-inner">
                  {run.image_url && <ImageIcon size={13} className="faint shrink-0" aria-label="with image" />}
                  <span className="truncate" title={run.question}>
                    {run.question}
                  </span>
                </div>
                {!compact && run.error && <div className="cell-sub text-danger truncate">{run.error}</div>}
              </td>
              <td>
                <StatusBadge status={run.status} />
              </td>
              {!compact && (
                <td>
                  <span className={run.source === "admin" ? "badge badge-accent" : "badge"}>{run.source}</span>
                </td>
              )}
              <td className="mono small nowrap">{run.model}</td>
              {!compact && (
                <td className="num tabular">
                  {run.step_count}
                  <span className="faint">/{run.max_steps}</span>
                </td>
              )}
              <td className="num tabular nowrap">{formatDuration(runDuration(run))}</td>
              {!compact && <td className="num tabular">{formatTokens(run.usage.prompt_tokens + run.usage.completion_tokens)}</td>}
              <td className="num tabular">{formatCost(run.usage.cost_usd)}</td>
              <td className="num nowrap muted" title={formatDateTime(run.created_at)}>
                {timeAgo(run.created_at)}
              </td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}
