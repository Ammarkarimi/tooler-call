import { useEffect, useRef, useState } from "react";
import { Ban, Clock, Coins, ExternalLink, Hash, LoaderCircle, Square, Wifi, WifiOff } from "lucide-react";
import { api, withToken } from "@shared/api";
import { formatCost, formatDuration, formatTokens, secondsBetween } from "@shared/format";
import { Markdown } from "@shared/Markdown";
import { streamRunEvents } from "@shared/sse";
import type { RunDetail, RunMessage, RunSummary } from "@shared/types";
import { useNow } from "../lib/hooks";
import { useToast } from "../lib/toast";
import { useConfirm } from "../lib/confirm";
import { errorMessage } from "../lib/errors";
import { MessageLog } from "./MessageLog";
import { Pipeline } from "./Pipeline";
import { ErrorAlert, Segmented, Skeleton, StatusBadge, isActiveStatus } from "./ui";

interface LiveConsoleProps {
  runId: string;
  /** Summary we already have (e.g. the createRun response) to render instantly. */
  initial?: RunSummary | null;
  onUpdate?: (summary: RunSummary) => void;
  showQuestion?: boolean;
}

function totalTokens(s: RunSummary): number {
  return s.usage.prompt_tokens + s.usage.completion_tokens;
}

export function LiveConsole({ runId, initial, onUpdate, showQuestion = true }: LiveConsoleProps) {
  const toast = useToast();
  const confirm = useConfirm();
  const [summary, setSummary] = useState<RunSummary | null>(initial ?? null);
  const [messages, setMessages] = useState<RunMessage[]>([]);
  const [detail, setDetail] = useState<RunDetail | null>(null);
  const [error, setError] = useState<unknown>(null);
  const [connected, setConnected] = useState<boolean | null>(null);
  const [cancelling, setCancelling] = useState(false);
  const [answerTab, setAnswerTab] = useState<"direct" | "final">("direct");
  const onUpdateRef = useRef(onUpdate);
  onUpdateRef.current = onUpdate;

  useEffect(() => {
    let stop: (() => void) | null = null;
    let cancelled = false;
    setMessages([]);
    setDetail(null);
    setError(null);
    setSummary(initial ?? null);

    const loadDetail = async () => {
      try {
        const full = await api.getRun(runId);
        if (cancelled) return;
        setDetail(full);
        setSummary(full);
        setMessages(full.messages);
        onUpdateRef.current?.(full);
      } catch (err) {
        if (!cancelled) setError(err);
      }
    };

    (async () => {
      let first: RunDetail;
      try {
        first = await api.getRun(runId);
      } catch (err) {
        if (!cancelled) setError(err);
        return;
      }
      if (cancelled) return;
      setSummary(first);
      setMessages(first.messages);
      onUpdateRef.current?.(first);
      if (!isActiveStatus(first.status)) {
        setDetail(first);
        return;
      }
      const after = first.messages.length ? first.messages[first.messages.length - 1].index : -1;
      stop = streamRunEvents(
        runId,
        {
          onMessage: (m) =>
            setMessages((prev) => (prev.some((x) => x.index === m.index) ? prev : [...prev, m].sort((a, b) => a.index - b.index))),
          onStatus: (s) => {
            setSummary(s);
            onUpdateRef.current?.(s);
          },
          onDone: (s) => {
            setSummary(s);
            onUpdateRef.current?.(s);
            void loadDetail();
          },
          onConnectionChange: setConnected,
        },
        { after },
      );
    })();

    return () => {
      cancelled = true;
      stop?.();
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [runId]);

  const active = summary ? isActiveStatus(summary.status) : true;
  const now = useNow(1000, active);
  const elapsed = summary
    ? summary.started_at
      ? secondsBetween(summary.started_at, summary.finished_at ?? new Date(now).toISOString())
      : 0
    : null;

  const cancel = async () => {
    const ok = await confirm({
      title: "Cancel this run?",
      message: "The agents stop before their next turn. Messages so far are kept.",
      confirmLabel: "Cancel run",
      cancelLabel: "Keep running",
      danger: true,
    });
    if (!ok) return;
    setCancelling(true);
    try {
      const s = await api.cancelRun(runId);
      setSummary(s);
      toast.info("Cancelling run", "The agents stop before their next turn.");
    } catch (err) {
      toast.error("Could not cancel the run", errorMessage(err));
    } finally {
      setCancelling(false);
    }
  };

  if (error && !summary) return <ErrorAlert error={error} title="Could not load the run" />;

  return (
    <section className="card live-console" aria-label="Live run">
      <div className="live-head">
        <div className="live-head-main">
          {summary ? <StatusBadge status={summary.status} /> : <Skeleton width={80} height={22} />}
          <span className="mono small muted" title="Run id">
            {runId}
          </span>
          {summary && <span className="badge">{summary.model}</span>}
          {active && connected === false && (
            <span className="badge badge-warning" title="Reconnecting to the event stream">
              <WifiOff size={12} /> reconnecting
            </span>
          )}
          {active && connected && (
            <span className="live-dot" title="Live">
              <Wifi size={12} aria-hidden /> live
            </span>
          )}
        </div>
        <div className="live-head-actions">
          {summary && active && (
            <button className="btn btn-sm btn-danger" onClick={cancel} disabled={cancelling}>
              {cancelling ? <LoaderCircle size={13} className="spin" /> : <Square size={12} />} Cancel
            </button>
          )}
          <a className="btn btn-sm" href={`/runs/${encodeURIComponent(runId)}`} target="_blank" rel="noreferrer">
            Open full view in app <ExternalLink size={13} />
          </a>
        </div>
      </div>

      {summary && (
        <div className="live-metrics">
          <span className="metric">
            <Clock size={13} aria-hidden /> <span className="tabular">{formatDuration(elapsed)}</span>
            <span className="faint">elapsed</span>
          </span>
          <span className="metric">
            <Hash size={13} aria-hidden />
            <span className="tabular">
              {summary.step_count}/{summary.max_steps}
            </span>
            <span className="faint">steps</span>
          </span>
          <span className="metric">
            <span className="tabular">{formatTokens(totalTokens(summary))}</span>
            <span className="faint">tokens · {summary.usage.calls} calls</span>
          </span>
          <span className="metric">
            <Coins size={13} aria-hidden /> <span className="tabular">{formatCost(summary.usage.cost_usd)}</span>
            <span className="faint">est.</span>
          </span>
        </div>
      )}

      {showQuestion && summary && (
        <div className="live-question">
          {summary.image_url && <img src={withToken(summary.image_url)} alt="Run input" className="live-question-img" />}
          <div>
            <div className="eyebrow">Question</div>
            <div className="live-question-text">{summary.question}</div>
          </div>
        </div>
      )}

      {summary && (
        <Pipeline
          messages={messages}
          status={summary.status}
          currentRole={summary.current_role}
          step={summary.current_step}
          maxSteps={summary.max_steps}
        />
      )}

      <div className="live-log-wrap">
        <div className="live-section-title">
          <span>Agent messages</span>
          <span className="faint small tabular">{messages.length}</span>
          {active && summary?.status === "queued" && <span className="badge">waiting for a free worker…</span>}
        </div>
        <MessageLog
          messages={messages}
          follow={active}
          maxHeight={440}
          emptyText={summary?.status === "queued" ? "Queued: the run starts when a worker is free." : "Waiting for the first message…"}
        />
        {active && summary?.status === "running" && (
          <div className="live-typing">
            <LoaderCircle size={13} className="spin" aria-hidden /> the agents are working…
          </div>
        )}
      </div>

      {summary && summary.status === "failed" && (
        <div className="live-answer">
          <div className="alert alert-danger" role="alert">
            <strong>The run failed.</strong>&nbsp;{summary.error ?? "See the messages above."}
          </div>
        </div>
      )}
      {summary && summary.status === "cancelled" && (
        <div className="live-answer">
          <div className="alert alert-warning">
            <Ban size={16} aria-hidden /> The run was cancelled.
          </div>
        </div>
      )}

      {detail && (detail.direct_output || detail.final_output) && (
        <div className="live-answer">
          <div className="live-section-title">
            <span>Answer</span>
            <span className="spacer" />
            {detail.final_output && detail.direct_output && (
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
          <div className="answer-box">
            <Markdown>{answerTab === "final" ? detail.final_output ?? detail.direct_output : detail.direct_output ?? detail.final_output}</Markdown>
          </div>
        </div>
      )}
    </section>
  );
}
