import { useEffect, useState } from "react";
import { Link, useSearchParams } from "react-router-dom";
import { Play, RefreshCw, Search, SearchX, Sparkles, X } from "lucide-react";
import { api } from "@shared/api";
import type { RunStatus } from "@shared/types";
import { RunsTable } from "../components/RunsTable";
import { EmptyState, ErrorAlert, PageHeader, Pagination, SkeletonRows, isActiveStatus } from "../components/ui";
import { useApi, useDebounced, useDocumentTitle, useInterval } from "../lib/hooks";

const LIMIT = 20;
const STATUSES: { value: RunStatus | ""; label: string }[] = [
  { value: "", label: "All statuses" },
  { value: "running", label: "Running" },
  { value: "queued", label: "Queued" },
  { value: "completed", label: "Completed" },
  { value: "failed", label: "Failed" },
  { value: "cancelled", label: "Cancelled" },
];

export function RunsPage() {
  useDocumentTitle("Runs");
  const [params, setParams] = useSearchParams();
  const status = (params.get("status") ?? "") as RunStatus | "";
  const offset = Math.max(0, Number(params.get("offset")) || 0);
  const [q, setQ] = useState(params.get("q") ?? "");
  const debouncedQ = useDebounced(q.trim(), 300);

  const update = (next: Record<string, string>) => {
    const merged = new URLSearchParams(params);
    for (const [k, v] of Object.entries(next)) {
      if (v) merged.set(k, v);
      else merged.delete(k);
    }
    setParams(merged, { replace: true });
  };

  useEffect(() => {
    if ((params.get("q") ?? "") !== debouncedQ) update({ q: debouncedQ, offset: "" });
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [debouncedQ]);

  const runs = useApi(() => api.listRuns({ limit: LIMIT, offset, status, q: params.get("q") ?? "" }), [offset, status, params.get("q")]);
  const anyActive = (runs.data?.items ?? []).some((r) => isActiveStatus(r.status));
  useInterval(() => void runs.reload(true), 4000, anyActive);

  const filtered = !!status || !!params.get("q");

  return (
    <div className="page">
      <PageHeader
        title="Runs"
        description="Every agent run on this server, from the user app and from the admin console."
        actions={
          <>
            <button className="btn btn-ghost btn-icon" onClick={() => runs.reload(true)} aria-label="Refresh" title="Refresh">
              <RefreshCw size={15} className={runs.loading ? "spin" : undefined} />
            </button>
            <Link to="/run" className="btn btn-primary">
              <Play size={15} /> Run workflow
            </Link>
          </>
        }
      />

      <div className="filter-bar">
        <div className="search-input">
          <Search size={15} className="faint" aria-hidden />
          <input
            className="input"
            type="search"
            placeholder="Search questions…"
            value={q}
            onChange={(e) => setQ(e.target.value)}
            aria-label="Search questions"
          />
          {q && (
            <button className="input-action" onClick={() => setQ("")} aria-label="Clear search">
              <X size={14} />
            </button>
          )}
        </div>
        <select
          className="select filter-select"
          value={status}
          onChange={(e) => update({ status: e.target.value, offset: "" })}
          aria-label="Filter by status"
        >
          {STATUSES.map((s) => (
            <option key={s.value} value={s.value}>
              {s.label}
            </option>
          ))}
        </select>
        {runs.data && (
          <span className="muted small tabular">
            {runs.data.total.toLocaleString()} run{runs.data.total === 1 ? "" : "s"}
          </span>
        )}
      </div>

      <ErrorAlert error={runs.error} onRetry={() => runs.reload()} title="Could not load runs" />

      <section className={runs.loading && runs.data ? "card refetching" : "card"}>
        {runs.loading && !runs.data ? (
          <div className="card-body">
            <SkeletonRows rows={8} cols={6} />
          </div>
        ) : runs.data && runs.data.items.length > 0 ? (
          <>
            <RunsTable runs={runs.data.items} />
            <div className="card-foot">
              <Pagination total={runs.data.total} limit={LIMIT} offset={offset} onChange={(o) => update({ offset: o ? String(o) : "" })} />
            </div>
          </>
        ) : filtered ? (
          <EmptyState icon={<SearchX size={20} />} title="No runs match" action={<button className="btn btn-sm" onClick={() => { setQ(""); update({ q: "", status: "", offset: "" }); }}>Clear filters</button>}>
            Try a different search or status.
          </EmptyState>
        ) : (
          <EmptyState
            icon={<Sparkles size={20} />}
            title="No runs yet"
            action={
              <Link to="/run" className="btn btn-primary btn-sm">
                <Play size={13} /> Start your first workflow
              </Link>
            }
          >
            Runs from the user app and from this console appear here.
          </EmptyState>
        )}
      </section>
    </div>
  );
}
