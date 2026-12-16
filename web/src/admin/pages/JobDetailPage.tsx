import { useEffect, useRef, useState } from "react";
import { Link, useParams } from "react-router-dom";
import { ArrowLeft, Check, FileSearch, LoaderCircle, Minus, Square, X } from "lucide-react";
import { api } from "@shared/api";
import { formatCost, formatDateTime, formatDuration, formatTokens, prettyJson, secondsBetween } from "@shared/format";
import type { JobDetail } from "@shared/types";
import { toolLabel } from "../components/ToolPicker";
import { CopyButton, EmptyState, ErrorAlert, KeyValue, PageHeader, ProgressBar, Segmented, SkeletonCard, StatusBadge, isActiveStatus } from "../components/ui";
import { useConfirm } from "../lib/confirm";
import { isApiError } from "../lib/errors";
import { useApi, useDocumentTitle, useInterval } from "../lib/hooks";
import { jobSubtitle, jobTitle, methodLabel, taskTitle } from "../lib/jobs";
import { useToast } from "../lib/toast";

type ResultFilter = "all" | "correct" | "wrong" | "errors";

function ParamValue({ value }: { value: unknown }) {
  if (Array.isArray(value)) {
    return (
      <span className="chips chips-tight">
        {value.map((v) => (
          <span key={String(v)} className="badge" title={String(v)}>
            {typeof v === "string" && v.endsWith("_Tool") ? toolLabel(v) : String(v)}
          </span>
        ))}
      </span>
    );
  }
  if (value === null || value === undefined) return <span className="faint">—</span>;
  if (typeof value === "object") return <code className="small">{JSON.stringify(value)}</code>;
  return <span className="mono small">{String(value)}</span>;
}

function isPrimitive(v: unknown): v is string | number | boolean | null {
  return v === null || ["string", "number", "boolean"].includes(typeof v);
}

function fmt(v: unknown): string {
  if (typeof v === "number" && !Number.isInteger(v)) return String(+v.toFixed(3));
  return String(v);
}

/** A record whose values are flat objects, e.g. {tool: {accuracy, delta}} → a small table. */
const KEY_LABELS: Record<string, string> = {
  n: "Examples",
  max_steps: "Max steps",
  max_time: "Time budget (s)",
  base_tools: "Base tools",
  prompt_tokens: "Input",
  completion_tokens: "Output",
  cost_usd: "Cost",
  seconds: "Seconds",
};

function keyLabel(key: string): string {
  const label = KEY_LABELS[key] ?? key.replace(/_/g, " ");
  return label.charAt(0).toUpperCase() + label.slice(1);
}

function RecordTable({ name, record }: { name: string; record: Record<string, Record<string, unknown>> }) {
  const rows = Object.entries(record);
  const cols = Array.from(new Set(rows.flatMap(([, v]) => Object.keys(v))));
  return (
    <div>
      <div className="step-label">{keyLabel(name)}</div>
      <div className="table-wrap summary-table">
        <table className="table table-compact">
          <thead>
            <tr>
              <th />
              {cols.map((c) => (
                <th key={c} className="num">
                  {keyLabel(c)}
                </th>
              ))}
            </tr>
          </thead>
          <tbody>
            {rows.map(([k, v]) => (
              <tr key={k}>
                <td className="small" title={k}>
                  {k.endsWith("_Tool") ? toolLabel(k) : k}
                </td>
                {cols.map((c) => (
                  <td key={c} className="num tabular small">
                    {v[c] === undefined ? "—" : fmt(v[c])}
                  </td>
                ))}
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </div>
  );
}

/** Generic view of a job summary; skips values already shown under Parameters. */
function SummaryView({ summary, params }: { summary: Record<string, unknown>; params: Record<string, unknown> }) {
  const entries = Object.entries(summary).filter(
    ([k, v]) => !(k in params && JSON.stringify(params[k]) === JSON.stringify(v)),
  );
  const simple = entries.filter(([, v]) => isPrimitive(v) || (Array.isArray(v) && v.every(isPrimitive)));
  const tables = entries.filter(
    ([, v]) =>
      v && typeof v === "object" && !Array.isArray(v) && Object.values(v).length > 0 &&
      Object.values(v).every((x) => x && typeof x === "object" && !Array.isArray(x) && Object.values(x).every(isPrimitive)),
  ) as [string, Record<string, Record<string, unknown>>][];
  const text = prettyJson(summary);
  return (
    <div className="stack">
      {simple.length > 0 && (
        <KeyValue
          items={simple.map(([k, v]) => ({
            label: keyLabel(k),
            value: Array.isArray(v) ? (
              <ParamValue value={v} />
            ) : (
              <span className="mono small">{/accuracy/i.test(k) && typeof v === "number" ? `${fmt(v)}%` : fmt(v)}</span>
            ),
          }))}
        />
      )}
      {tables.map(([k, v]) => (
        <RecordTable key={k} name={k} record={v} />
      ))}
      <details className="json-details">
        <summary>
          Full summary JSON <span className="spacer" />
        </summary>
        <div className="row" style={{ justifyContent: "flex-end" }}>
          <CopyButton text={text} />
        </div>
        <pre className="code-block" style={{ maxHeight: 420 }}>
          {text}
        </pre>
      </details>
    </div>
  );
}

export function JobDetailPage() {
  const { id = "" } = useParams();
  const toast = useToast();
  const confirm = useConfirm();
  const job = useApi(() => api.admin.getJob(id), [id]);
  const [filter, setFilter] = useState<ResultFilter>("all");
  const [cancelling, setCancelling] = useState(false);
  const logRef = useRef<HTMLPreElement>(null);
  const data = job.data;
  useDocumentTitle(data ? jobTitle(data) : "Job");

  const active = data ? isActiveStatus(data.status) : false;
  useInterval(() => void job.reload(true), 2000, active);

  useEffect(() => {
    if (logRef.current) logRef.current.scrollTop = logRef.current.scrollHeight;
  }, [data?.log.length]);

  const cancel = async () => {
    if (!(await confirm({ title: "Cancel this job?", message: "It stops after the examples in flight finish. Results so far are kept.", confirmLabel: "Cancel job", cancelLabel: "Keep running", danger: true }))) return;
    setCancelling(true);
    try {
      const updated = await api.admin.cancelJob(id);
      job.setData((prev) => ({ ...(prev as JobDetail), ...updated }));
      toast.info("Cancelling job");
    } catch (err) {
      toast.error("Could not cancel the job", err);
    } finally {
      setCancelling(false);
    }
  };

  if (job.loading && !data) {
    return (
      <div className="page">
        <SkeletonCard height={160} />
        <div style={{ height: 16 }} />
        <SkeletonCard height={360} />
      </div>
    );
  }
  if (!data) {
    return (
      <div className="page">
        <Link to="/benchmarks" className="back-link">
          <ArrowLeft size={14} /> Benchmarks
        </Link>
        {isApiError(job.error, 404) ? (
          <div className="card">
            <EmptyState icon={<FileSearch size={20} />} title="Job not found" />
          </div>
        ) : (
          <ErrorAlert error={job.error} onRetry={() => job.reload()} title="Could not load the job" />
        )}
      </div>
    );
  }

  const p = data.params as Record<string, unknown>;
  const correct = data.results.filter((r) => r.correct === true).length;
  const wrong = data.results.filter((r) => r.correct === false).length;
  const errors = data.results.filter((r) => r.error).length;
  const results = data.results.filter((r) =>
    filter === "correct" ? r.correct === true : filter === "wrong" ? r.correct === false : filter === "errors" ? !!r.error : true,
  );
  const duration = secondsBetween(data.started_at, data.finished_at ?? undefined);

  return (
    <div className="page">
      <Link to="/benchmarks" className="back-link">
        <ArrowLeft size={14} /> Benchmarks
      </Link>
      <PageHeader
        title={jobTitle(data)}
        description={
          <span className="row-wrap">
            <StatusBadge status={data.status} />
            <span className="badge">{data.kind === "optimize" ? "Toolset optimization" : "Benchmark"}</span>
            <span className="muted">{jobSubtitle(data)}</span>
            <span className="mono small faint">{data.id}</span>
          </span>
        }
        actions={
          active ? (
            <button className="btn btn-danger" onClick={cancel} disabled={cancelling}>
              {cancelling ? <LoaderCircle size={14} className="spin" /> : <Square size={13} />} Cancel job
            </button>
          ) : undefined
        }
      />

      {data.error && (
        <div className="alert alert-danger" role="alert">
          <strong>The job failed.</strong>&nbsp;{data.error}
        </div>
      )}

      <div className="grid grid-kpi grid-kpi-4">
        <div className="card stat-tile">
          <div className="stat-label">Accuracy</div>
          <div className="stat-value">{data.accuracy === null ? "—" : `${data.accuracy.toFixed(1)}%`}</div>
          <div className="stat-sub">
            {correct} correct · {wrong} wrong{errors ? ` · ${errors} errors` : ""}
          </div>
        </div>
        <div className="card stat-tile">
          <div className="stat-label">Progress</div>
          <div className="stat-value tabular-lite">
            {data.progress.done}
            <span className="stat-value-unit">/ {data.progress.total}</span>
          </div>
          <ProgressBar done={data.progress.done} total={data.progress.total} status={data.status} />
        </div>
        <div className="card stat-tile">
          <div className="stat-label">Estimated cost</div>
          <div className="stat-value">{formatCost(data.usage.cost_usd)}</div>
          <div className="stat-sub">
            {data.usage.calls.toLocaleString()} calls · {formatTokens(data.usage.prompt_tokens + data.usage.completion_tokens)} tokens
          </div>
        </div>
        <div className="card stat-tile">
          <div className="stat-label">Duration</div>
          <div className="stat-value">{formatDuration(duration)}</div>
          <div className="stat-sub">started {formatDateTime(data.started_at)}</div>
        </div>
      </div>

      <div className="grid grid-detail">
        <section className="card">
          <div className="card-header">
            <h3>Per-example results</h3>
            <span className="faint small tabular">{data.results.length}</span>
            <span className="spacer" />
            <Segmented
              size="sm"
              label="Filter results"
              value={filter}
              onChange={setFilter}
              options={[
                { value: "all", label: "All" },
                { value: "correct", label: `Correct · ${correct}` },
                { value: "wrong", label: `Wrong · ${wrong}` },
                ...(errors ? [{ value: "errors" as const, label: `Errors · ${errors}` }] : []),
              ]}
            />
          </div>
          {data.results.length === 0 ? (
            <EmptyState compact title={active ? "Waiting for the first results…" : "No results"}>
              {active ? "Results appear as each example finishes." : undefined}
            </EmptyState>
          ) : (
            <div className="table-wrap results-wrap">
              <table className="table table-compact">
                <thead>
                  <tr>
                    <th>Example</th>
                    <th>Correct</th>
                    <th>Answer</th>
                  </tr>
                </thead>
                <tbody>
                  {results.map((r) => (
                    <tr key={r.pid}>
                      <td className="mono small nowrap">{r.pid}</td>
                      <td>
                        {r.correct === true ? (
                          <span className="result-mark result-ok" aria-label="correct">
                            <Check size={14} strokeWidth={3} />
                          </span>
                        ) : r.correct === false ? (
                          <span className="result-mark result-bad" aria-label="wrong">
                            <X size={14} strokeWidth={3} />
                          </span>
                        ) : (
                          <span className="result-mark" aria-label="not scored">
                            <Minus size={14} />
                          </span>
                        )}
                      </td>
                      <td className="cell-answer">
                        {r.error ? <span className="text-danger small">{r.error}</span> : <span className="small">{r.answer_preview ?? "—"}</span>}
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}
        </section>

        <aside className="stack-lg">
          <section className="card">
            <div className="card-header">
              <h3>Parameters</h3>
            </div>
            <div className="card-body">
              <KeyValue
                items={[
                  { label: "Task", value: taskTitle(p.task) },
                  ...(data.kind === "benchmark" ? [{ label: "Method", value: methodLabel(p.method) }] : []),
                  ...Object.entries(p)
                    .filter(([k]) => !["task", "method", "kind"].includes(k))
                    .map(([k, v]) => ({ label: keyLabel(k), value: <ParamValue value={v} /> })),
                  { label: "Created", value: formatDateTime(data.created_at) },
                  { label: "Finished", value: formatDateTime(data.finished_at) },
                ]}
              />
            </div>
          </section>
          {data.summary && (
            <section className="card">
              <div className="card-header">
                <h3>{data.kind === "optimize" ? "Optimizer report" : "Summary"}</h3>
              </div>
              <div className="card-body">
                <SummaryView summary={data.summary} params={p} />
              </div>
            </section>
          )}
          <section className="card">
            <div className="card-header">
              <h3>Log</h3>
              {active && <LoaderCircle size={13} className="spin faint" aria-label="updating" />}
              <span className="spacer" />
              <CopyButton text={data.log.join("\n")} />
            </div>
            <pre ref={logRef} className="job-log">
              {data.log.length ? data.log.join("\n") : "No log lines yet."}
            </pre>
          </section>
        </aside>
      </div>
    </div>
  );
}
