import { useState } from "react";
import { Link, useNavigate, useParams } from "react-router-dom";
import { ArrowLeft, ChevronDown, Download, ExternalLink, FileSearch, LoaderCircle, Square, Trash2 } from "lucide-react";
import { api, withToken } from "@shared/api";
import { formatCost, formatDateTime, formatDuration, formatTokens, prettyJson } from "@shared/format";
import { Markdown } from "@shared/Markdown";
import type { MemoryAction, RunDetail, RunMessage, RunSummary } from "@shared/types";
import { LiveConsole } from "../components/LiveConsole";
import { MessageLog } from "../components/MessageLog";
import { runDuration } from "../components/RunsTable";
import { toolLabel } from "../components/ToolPicker";
import { CopyButton, EmptyState, ErrorAlert, KeyValue, PageHeader, Segmented, SkeletonCard, StatusBadge, isActiveStatus } from "../components/ui";
import { useConfirm } from "../lib/confirm";
import { isApiError } from "../lib/errors";
import { useApi, useDocumentTitle } from "../lib/hooks";
import { useToast } from "../lib/toast";

function Collapsible({ title, children, defaultOpen = false, meta }: { title: string; children: React.ReactNode; defaultOpen?: boolean; meta?: React.ReactNode }) {
  const [open, setOpen] = useState(defaultOpen);
  return (
    <section className="card">
      <button className="card-header collapsible-head" onClick={() => setOpen((o) => !o)} aria-expanded={open}>
        <h3>{title}</h3>
        {meta}
        <span className="spacer" />
        <ChevronDown size={16} className={open ? "rot-180 faint" : "faint"} aria-hidden />
      </button>
      {open && <div className="card-body">{children}</div>}
    </section>
  );
}

function StepCard({ index, action, files }: { index: number; action: MemoryAction; files: string[] }) {
  const [showResult, setShowResult] = useState(false);
  const result = prettyJson(action.result);
  const long = result.split("\n").length > 14 || result.length > 1200;
  return (
    <li className="step-card">
      <div className="step-num" aria-hidden>
        {index}
      </div>
      <div className="step-body">
        <div className="step-head">
          <span className="tool-tag">{action.tool_name}</span>
          <span className="faint small">Step {index}</span>
        </div>
        <div className="step-goal">{action.sub_goal}</div>
        <div className="step-label">Command</div>
        <pre className="code-block step-code">{prettyJson(action.command)}</pre>
        <div className="step-label row">
          Result
          <span className="spacer" />
          <CopyButton text={result} />
        </div>
        <pre className={long && !showResult ? "code-block step-code step-code-clamped" : "code-block step-code"}>{result}</pre>
        {long && (
          <button className="btn btn-ghost btn-xs" onClick={() => setShowResult((s) => !s)}>
            {showResult ? "Show less" : "Show the full result"}
          </button>
        )}
        {files.length > 0 && (
          <div className="log-files">
            {files.map((url) => (
              <a key={url} href={withToken(url)} target="_blank" rel="noreferrer" className="log-file">
                <img src={withToken(url)} alt={`Output of ${action.tool_name}`} loading="lazy" />
              </a>
            ))}
          </div>
        )}
      </div>
    </li>
  );
}

/** The analyzer's plain-text sections ("Required Skills:\n...") as Markdown with bold headings. */
function analysisMarkdown(text: string): string {
  return text
    .replace(/^(Concise Summary|Required Skills|Relevant Tools|Additional Considerations):/gm, "**$1:**")
    // Models often run a numbered list together on one line ("…accurately. 2. Object…").
    .replace(/([.!?)])[ \t]+(\d{1,2})\.[ \t]+(?=[A-Z_*])/g, "$1\n$2. ")
    .replace(/([^\n])\n(?!\n)/g, "$1  \n");
}

function filesForStep(messages: RunMessage[], step: number): string[] {
  return messages.filter((m) => m.step === step && m.files?.length).flatMap((m) => m.files);
}

export function RunDetailPage() {
  const { id = "" } = useParams();
  const navigate = useNavigate();
  const toast = useToast();
  const confirm = useConfirm();
  const run = useApi(() => api.getRun(id), [id]);
  const [answerTab, setAnswerTab] = useState<"direct" | "final">("direct");
  const [busy, setBusy] = useState<"cancel" | "delete" | null>(null);
  const detail = run.data;
  useDocumentTitle(detail ? `Run: ${detail.question.slice(0, 40)}` : "Run");

  const onLiveUpdate = (s: RunSummary) => {
    if (!isActiveStatus(s.status) && detail && isActiveStatus(detail.status)) void run.reload(true);
  };

  const cancel = async () => {
    if (!(await confirm({ title: "Cancel this run?", message: "The agents stop before their next turn.", confirmLabel: "Cancel run", cancelLabel: "Keep running", danger: true }))) return;
    setBusy("cancel");
    try {
      const s = await api.cancelRun(id);
      run.setData((prev) => (prev ? { ...prev, ...s } : (prev as unknown as RunDetail)));
      toast.info("Cancelling run");
    } catch (err) {
      toast.error("Could not cancel the run", err);
    } finally {
      setBusy(null);
    }
  };

  const remove = async () => {
    if (
      !(await confirm({
        title: "Delete this run?",
        message: "The run, its conversation and the files its tools produced are deleted. This cannot be undone.",
        confirmLabel: "Delete run",
        danger: true,
      }))
    )
      return;
    setBusy("delete");
    try {
      await api.deleteRun(id);
      toast.success("Run deleted");
      navigate("/runs");
    } catch (err) {
      if (isApiError(err, 409)) toast.error("The run is still running", "Cancel it first, then delete it.");
      else toast.error("Could not delete the run", err);
      setBusy(null);
    }
  };

  if (run.loading && !detail) {
    return (
      <div className="page">
        <div className="skeleton skeleton-block" style={{ width: 280, height: 26, marginBottom: 20 }} />
        <div className="grid grid-detail">
          <SkeletonCard height={360} />
          <SkeletonCard height={360} />
        </div>
      </div>
    );
  }

  if (!detail) {
    return (
      <div className="page">
        <Link to="/runs" className="back-link">
          <ArrowLeft size={14} /> Runs
        </Link>
        {isApiError(run.error, 404) ? (
          <div className="card">
            <EmptyState icon={<FileSearch size={20} />} title="Run not found" action={<Link to="/runs" className="btn btn-sm">Back to runs</Link>}>
              It may have been deleted.
            </EmptyState>
          </div>
        ) : (
          <ErrorAlert error={run.error} onRetry={() => run.reload()} title="Could not load the run" />
        )}
      </div>
    );
  }

  const active = isActiveStatus(detail.status);
  const steps = Object.entries(detail.memory ?? {});
  const totalTokens = detail.usage.prompt_tokens + detail.usage.completion_tokens;
  const usageRows = Object.entries(detail.usage_by_model ?? {});

  return (
    <div className="page">
      <Link to="/runs" className="back-link">
        <ArrowLeft size={14} /> Runs
      </Link>
      <PageHeader
        title={<span className="run-title">{detail.question}</span>}
        description={
          <span className="row-wrap">
            <StatusBadge status={detail.status} />
            <span className={detail.source === "admin" ? "badge badge-accent" : "badge"}>{detail.source}</span>
            <span className="mono small faint">{detail.id}</span>
          </span>
        }
        actions={
          <>
            {active && (
              <button className="btn btn-danger" onClick={cancel} disabled={busy !== null}>
                {busy === "cancel" ? <LoaderCircle size={14} className="spin" /> : <Square size={13} />} Cancel
              </button>
            )}
            <a className="btn" href={api.transcriptUrl(detail.id)} download>
              <Download size={14} /> Transcript
            </a>
            <a className="btn" href={`/runs/${encodeURIComponent(detail.id)}`} target="_blank" rel="noreferrer">
              Open in app <ExternalLink size={13} />
            </a>
            <button className="btn btn-danger btn-icon" onClick={remove} disabled={busy !== null} aria-label="Delete run" title="Delete run">
              {busy === "delete" ? <LoaderCircle size={14} className="spin" /> : <Trash2 size={15} />}
            </button>
          </>
        }
      />

      <div className="grid grid-detail">
        <div className="stack-lg">
          {active ? (
            <LiveConsole runId={detail.id} initial={detail} onUpdate={onLiveUpdate} showQuestion={false} />
          ) : (
            <>
              {detail.status === "failed" && (
                <div className="alert alert-danger" role="alert">
                  <strong>The run failed.</strong>&nbsp;{detail.error ?? "See the transcript below."}
                </div>
              )}
              {detail.status === "cancelled" && <div className="alert alert-warning">The run was cancelled before it finished.</div>}
              {(detail.direct_output || detail.final_output) && (
                <section className="card">
                  <div className="card-header">
                    <h3>Answer</h3>
                    <span className="spacer" />
                    {detail.direct_output && detail.final_output && (
                      <Segmented
                        size="sm"
                        label="Answer format"
                        value={answerTab}
                        onChange={setAnswerTab}
                        options={[
                          { value: "direct", label: "Concise" },
                          { value: "final", label: "Detailed" },
                        ]}
                      />
                    )}
                  </div>
                  <div className="card-body answer-body">
                    <Markdown>{answerTab === "final" ? detail.final_output ?? detail.direct_output : detail.direct_output ?? detail.final_output}</Markdown>
                  </div>
                </section>
              )}
            </>
          )}

          {detail.query_analysis && (
            <Collapsible title="Query analysis" meta={<span className="badge badge-planner">Query Analyzer</span>} defaultOpen={!active}>
              <Markdown className="small-markdown">{analysisMarkdown(detail.query_analysis)}</Markdown>
            </Collapsible>
          )}

          {!active && (
            <section className="card">
              <div className="card-header">
                <h3>Steps</h3>
                <span className="faint small tabular">{steps.length}</span>
              </div>
              {steps.length === 0 ? (
                <EmptyState compact title="No tool steps">The agents answered without calling a tool.</EmptyState>
              ) : (
                <ol className="steps">
                  {steps.map(([key, action], i) => {
                    const n = Number(key.match(/\d+/)?.[0] ?? i + 1);
                    return <StepCard key={key} index={n} action={action} files={filesForStep(detail.messages, n)} />;
                  })}
                </ol>
              )}
            </section>
          )}

          {!active && (
            <Collapsible title="Transcript" meta={<span className="faint small tabular">{detail.messages.length} messages</span>}>
              <MessageLog messages={detail.messages} />
            </Collapsible>
          )}
        </div>

        <aside className="stack-lg">
          <section className="card">
            <div className="card-header">
              <h3>Summary</h3>
            </div>
            <div className="card-body">
              {detail.image_url && (
                <a href={withToken(detail.image_url)} target="_blank" rel="noreferrer" className="detail-image">
                  <img src={withToken(detail.image_url)} alt="Run input" />
                </a>
              )}
              <KeyValue
                items={[
                  { label: "Model", value: <span className="mono">{detail.model}</span> },
                  { label: "Steps", value: <span className="tabular">{detail.step_count} of max {detail.max_steps}</span> },
                  {
                    label: "Duration",
                    value: <span className="tabular">{formatDuration(detail.execution_time ?? runDuration(detail))}</span>,
                  },
                  { label: "Time budget", value: <span className="tabular">{detail.max_time} s</span> },
                  { label: "Messages", value: <span className="tabular">{detail.message_count}</span> },
                  { label: "Created", value: formatDateTime(detail.created_at) },
                  { label: "Started", value: formatDateTime(detail.started_at) },
                  { label: "Finished", value: formatDateTime(detail.finished_at) },
                ]}
              />
              {(detail.routed_tools?.length ?? 0) > 0 && (
                <div className="detail-tools">
                  <div className="step-label">
                    Shortlisted by the Tool Router ({detail.routed_tools!.length} of {detail.tools.length})
                  </div>
                  <div className="chips chips-tight">
                    {detail.routed_tools!.map((t) => (
                      <span key={t} className="badge badge-planner" title={t}>
                        {toolLabel(t)}
                      </span>
                    ))}
                  </div>
                </div>
              )}
              <div className="detail-tools">
                {detail.tools.length > 24 ? (
                  <details>
                    <summary className="step-label">Tools picked ({detail.tools.length})</summary>
                    <div className="chips chips-tight">
                      {detail.tools.map((t) => (
                        <span key={t} className="badge" title={t}>
                          {toolLabel(t)}
                        </span>
                      ))}
                    </div>
                  </details>
                ) : (
                  <>
                    <div className="step-label">Tools ({detail.tools.length})</div>
                    <div className="chips chips-tight">
                      {detail.tools.map((t) => (
                        <span key={t} className="badge" title={t}>
                          {toolLabel(t)}
                        </span>
                      ))}
                    </div>
                  </>
                )}
              </div>
            </div>
          </section>

          <section className="card">
            <div className="card-header">
              <h3>Usage</h3>
              <span className="spacer" />
              <span className="tabular">{formatCost(detail.usage.cost_usd)}</span>
            </div>
            <div className="card-body">
              <KeyValue
                items={[
                  { label: "LLM calls", value: <span className="tabular">{detail.usage.calls}</span> },
                  { label: "Input tokens", value: <span className="tabular">{detail.usage.prompt_tokens.toLocaleString()}</span> },
                  { label: "Output tokens", value: <span className="tabular">{detail.usage.completion_tokens.toLocaleString()}</span> },
                  { label: "Total", value: <span className="tabular">{formatTokens(totalTokens)}</span> },
                ]}
              />
            </div>
            {usageRows.length > 0 && (
              <table className="table table-compact">
                <thead>
                  <tr>
                    <th>Model</th>
                    <th className="num">Calls</th>
                    <th className="num">Tokens</th>
                    <th className="num">Cost</th>
                  </tr>
                </thead>
                <tbody>
                  {usageRows.map(([model, u]) => (
                    <tr key={model}>
                      <td className="mono small">{model}</td>
                      <td className="num tabular">{u.calls}</td>
                      <td className="num tabular">{formatTokens(u.prompt_tokens + u.completion_tokens)}</td>
                      <td className="num tabular">{formatCost(u.cost_usd)}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            )}
          </section>
        </aside>
      </div>
    </div>
  );
}
