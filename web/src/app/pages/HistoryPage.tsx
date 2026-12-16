import { ChevronLeft, ChevronRight, Coins, Cpu, Footprints, History, ImageIcon, Plus, Search, SearchX, X } from "lucide-react";
import { useEffect, useState } from "react";
import { Link, useSearchParams } from "react-router-dom";
import { ApiError, api } from "@shared/api";
import { formatCost, timeAgo, truncate } from "@shared/format";
import type { RunList, RunStatus } from "@shared/types";
import { EmptyState, ErrorState, Skeleton, StatusBadge } from "../components/ui";
import { useDebounced } from "../hooks/useDebounced";
import { useDocumentTitle } from "../hooks/useDocumentTitle";
import { isActive } from "../lib/run";

const PAGE_SIZE = 20;

/** Markdown answer preview → one line of plain text (keeps intra-word underscores like Tool_Names). */
function plainText(markdown: string): string {
  return markdown
    .replace(/^#{1,6}\s+/gm, "")
    .replace(/\*\*|__|`+/g, "")
    .replace(/^>\s?/gm, "")
    .replace(/\s+/g, " ")
    .trim();
}
const FILTERS: { value: RunStatus | ""; label: string }[] = [
  { value: "", label: "All" },
  { value: "running", label: "Running" },
  { value: "queued", label: "Queued" },
  { value: "completed", label: "Completed" },
  { value: "failed", label: "Failed" },
  { value: "cancelled", label: "Cancelled" },
];

function RowSkeleton() {
  return (
    <li className="run-row run-row-skeleton" aria-hidden="true">
      <div className="run-row-main">
        <Skeleton width="65%" height={16} />
        <Skeleton width="90%" height={12} className="mt-8" />
        <Skeleton width={280} height={12} className="mt-12" />
      </div>
      <Skeleton width={84} height={22} />
    </li>
  );
}

export function HistoryPage() {
  useDocumentTitle("History");
  const [params, setParams] = useSearchParams();
  const status = (params.get("status") ?? "") as RunStatus | "";
  const page = Math.max(1, Number(params.get("page") ?? "1") || 1);
  const [query, setQuery] = useState(params.get("q") ?? "");
  const debouncedQuery = useDebounced(query.trim(), 300);
  const [data, setData] = useState<RunList | null>(null);
  const [error, setError] = useState<ApiError | null>(null);
  const [loading, setLoading] = useState(true);
  const [attempt, setAttempt] = useState(0);

  const update = (next: { q?: string; status?: string; page?: number }) => {
    const p = new URLSearchParams(params);
    const set = (key: string, value: string | undefined) => (value ? p.set(key, value) : p.delete(key));
    if (next.q !== undefined) set("q", next.q);
    if (next.status !== undefined) set("status", next.status);
    if (next.page !== undefined) set("page", next.page > 1 ? String(next.page) : undefined);
    setParams(p, { replace: true });
  };

  // Keep the debounced search in the URL (and reset to page 1 when it changes).
  useEffect(() => {
    if ((params.get("q") ?? "") !== debouncedQuery) update({ q: debouncedQuery, page: 1 });
  }, [debouncedQuery]);

  useEffect(() => {
    let cancelled = false;
    let timer: number | undefined;
    const load = async (quiet: boolean) => {
      if (!quiet) setLoading(true);
      try {
        const result = await api.listRuns({ limit: PAGE_SIZE, offset: (page - 1) * PAGE_SIZE, status, q: debouncedQuery });
        if (cancelled) return;
        setData(result);
        setError(null);
        if (result.items.some((r) => isActive(r.status))) timer = window.setTimeout(() => void load(true), 4000);
      } catch (err) {
        if (!cancelled && !quiet) setError(err as ApiError);
        else if (!cancelled) timer = window.setTimeout(() => void load(true), 8000);
      } finally {
        if (!cancelled) setLoading(false);
      }
    };
    void load(false);
    return () => {
      cancelled = true;
      window.clearTimeout(timer);
    };
  }, [page, status, debouncedQuery, attempt]);

  const total = data?.total ?? 0;
  const pages = Math.max(1, Math.ceil(total / PAGE_SIZE));
  const from = total === 0 ? 0 : (page - 1) * PAGE_SIZE + 1;
  const to = Math.min(total, page * PAGE_SIZE);
  const filtered = !!debouncedQuery || !!status;

  return (
    <div className="container page">
      <div className="page-head">
        <div>
          <h1>History</h1>
          <p className="muted">Every task the agents have worked on, newest first.</p>
        </div>
        <Link to="/" className="btn btn-primary">
          <Plus size={16} aria-hidden="true" /> New task
        </Link>
      </div>

      <div className="history-toolbar">
        <div className="search-box">
          <Search size={16} className="search-icon" aria-hidden="true" />
          <label htmlFor="history-search" className="sr-only">
            Search questions
          </label>
          <input
            id="history-search"
            className="input search-input"
            type="search"
            placeholder="Search questions…"
            value={query}
            onChange={(e) => setQuery(e.target.value)}
          />
          {query && (
            <button type="button" className="btn btn-ghost btn-icon btn-sm search-clear" aria-label="Clear search" onClick={() => setQuery("")}>
              <X size={14} aria-hidden="true" />
            </button>
          )}
        </div>
        <div className="filter-chips" role="group" aria-label="Filter by status">
          {FILTERS.map((f) => (
            <button
              key={f.value || "all"}
              type="button"
              className={`chip chip-sm ${status === f.value ? "active" : ""}`}
              aria-pressed={status === f.value}
              onClick={() => update({ status: f.value, page: 1 })}
            >
              {f.label}
            </button>
          ))}
        </div>
      </div>

      {error ? (
        <ErrorState error={error} onRetry={() => setAttempt((n) => n + 1)} title="Couldn’t load the history" />
      ) : !data && loading ? (
        <ul className="run-list" role="list">
          {Array.from({ length: 6 }, (_, i) => (
            <RowSkeleton key={i} />
          ))}
        </ul>
      ) : data && data.items.length === 0 ? (
        filtered ? (
          <EmptyState
            icon={SearchX}
            title="No runs match"
            action={
              <button
                type="button"
                className="btn"
                onClick={() => {
                  setQuery("");
                  update({ q: "", status: "", page: 1 });
                }}
              >
                Clear filters
              </button>
            }
          >
            Try a different search or status filter.
          </EmptyState>
        ) : (
          <EmptyState
            icon={History}
            title="No runs yet"
            action={
              <Link to="/" className="btn btn-primary">
                <Plus size={16} aria-hidden="true" /> Start your first task
              </Link>
            }
          >
            When you ask the agents something, the run shows up here.
          </EmptyState>
        )
      ) : (
        data && (
          <>
            <ul className={`run-list ${loading ? "is-loading" : ""}`} role="list" aria-busy={loading}>
              {data.items.map((run) => (
                <li key={run.id}>
                  <Link to={`/runs/${run.id}`} className="run-row">
                    <div className="run-row-main">
                      <div className="run-row-q">{truncate(run.question, 200)}</div>
                      {run.answer_preview ? (
                        <div className="run-row-answer">{truncate(plainText(run.answer_preview), 220)}</div>
                      ) : run.error ? (
                        <div className="run-row-answer text-danger">{truncate(run.error, 200)}</div>
                      ) : run.status === "cancelled" ? (
                        <div className="run-row-answer faint">Cancelled before the agents reached an answer.</div>
                      ) : isActive(run.status) ? (
                        <div className="run-row-answer faint">
                          {run.status === "queued" ? "Waiting for a worker…" : `${run.current_role ?? "The agents"} · step ${run.current_step}`}
                        </div>
                      ) : null}
                      <div className="run-row-meta">
                        <span className="meta-item">
                          <Cpu size={13} aria-hidden="true" /> {run.model}
                        </span>
                        <span className="meta-item">
                          <Footprints size={13} aria-hidden="true" /> {run.step_count} step{run.step_count === 1 ? "" : "s"}
                        </span>
                        <span className="meta-item">
                          <Coins size={13} aria-hidden="true" /> {formatCost(run.usage.cost_usd)}
                        </span>
                        {run.image_url && (
                          <span className="meta-item">
                            <ImageIcon size={13} aria-hidden="true" /> image
                          </span>
                        )}
                        <span className="meta-item faint" title={run.created_at}>
                          {timeAgo(run.created_at)}
                        </span>
                      </div>
                    </div>
                    <div className="run-row-side">
                      <StatusBadge status={run.status} />
                    </div>
                  </Link>
                </li>
              ))}
            </ul>
            <nav className="pager" aria-label="Pagination">
              <span className="faint">
                {from}–{to} of {total}
              </span>
              <div className="pager-btns">
                <button type="button" className="btn btn-sm" disabled={page <= 1} onClick={() => update({ page: page - 1 })}>
                  <ChevronLeft size={15} aria-hidden="true" /> Previous
                </button>
                <span className="pager-page">
                  Page {page} of {pages}
                </span>
                <button type="button" className="btn btn-sm" disabled={page >= pages} onClick={() => update({ page: page + 1 })}>
                  Next <ChevronRight size={15} aria-hidden="true" />
                </button>
              </div>
            </nav>
          </>
        )
      )}
    </div>
  );
}
