import { useNavigate } from "react-router-dom";
import { Square } from "lucide-react";
import { formatCost, formatDateTime, timeAgo } from "@shared/format";
import type { Job } from "@shared/types";
import { jobSubtitle, jobTitle } from "../lib/jobs";
import { ProgressBar, StatusBadge, isActiveStatus } from "./ui";

interface JobsTableProps {
  jobs: Job[];
  onCancel?: (job: Job) => void;
  compact?: boolean;
}

export function JobsTable({ jobs, onCancel, compact }: JobsTableProps) {
  const navigate = useNavigate();
  const open = (id: string) => navigate(`/benchmarks/jobs/${encodeURIComponent(id)}`);
  return (
    <div className="table-wrap">
      <table className={compact ? "table table-compact table-click" : "table table-click"}>
        <thead>
          <tr>
            <th>Job</th>
            <th>Status</th>
            <th className="th-progress">Progress</th>
            <th className="num">Accuracy</th>
            {!compact && <th className="num">Cost</th>}
            {!compact && <th className="num">Created</th>}
            {onCancel && <th aria-label="Actions" />}
          </tr>
        </thead>
        <tbody>
          {jobs.map((job) => (
            <tr
              key={job.id}
              tabIndex={0}
              onClick={() => open(job.id)}
              onKeyDown={(e) => {
                if (e.key === "Enter") open(job.id);
              }}
              aria-label={`Open job ${jobTitle(job)}`}
            >
              <td>
                <div className="cell-title">{jobTitle(job)}</div>
                <div className="cell-sub">{jobSubtitle(job)}</div>
              </td>
              <td>
                <StatusBadge status={job.status} />
              </td>
              <td>
                <div className="progress-cell">
                  <ProgressBar done={job.progress.done} total={job.progress.total} status={job.status} />
                  <span className="tabular small muted nowrap">
                    {job.progress.done}/{job.progress.total}
                  </span>
                </div>
              </td>
              <td className="num tabular">{job.accuracy === null ? <span className="faint">—</span> : `${job.accuracy.toFixed(1)}%`}</td>
              {!compact && <td className="num tabular">{formatCost(job.usage.cost_usd)}</td>}
              {!compact && (
                <td className="num nowrap muted" title={formatDateTime(job.created_at)}>
                  {timeAgo(job.created_at)}
                </td>
              )}
              {onCancel && (
                <td className="num">
                  {isActiveStatus(job.status) && (
                    <button
                      className="btn btn-sm btn-danger"
                      onClick={(e) => {
                        e.stopPropagation();
                        onCancel(job);
                      }}
                    >
                      <Square size={11} /> Cancel
                    </button>
                  )}
                </td>
              )}
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}
