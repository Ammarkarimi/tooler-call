import { ArrowLeft, Clock, Cpu, Footprints, RotateCcw, SearchX, TriangleAlert, X } from "lucide-react";
import { useState } from "react";
import { Link, useNavigate, useParams } from "react-router-dom";
import { formatDuration, timeAgo, truncate } from "@shared/format";
import type { RunSummary } from "@shared/types";
import { useLightbox } from "../components/Lightbox";
import { AnswerCard } from "../components/run/AnswerCard";
import { PipelineIndicator } from "../components/run/PipelineIndicator";
import { CancelButton, RunSidePanel } from "../components/run/RunSidePanel";
import { TeamChat } from "../components/run/TeamChat";
import { Clamp, EmptyState, ErrorState, Skeleton, StatusBadge } from "../components/ui";
import { useDocumentTitle } from "../hooks/useDocumentTitle";
import { useNow } from "../hooks/useNow";
import { useRun } from "../hooks/useRun";
import { draftFromRun } from "../lib/draft";
import { elapsedSeconds, isActive } from "../lib/run";

function RunSkeleton() {
  return (
    <div className="container page run-page" aria-busy="true">
      <div className="run-header">
        <Skeleton width={120} height={14} />
        <Skeleton width="70%" height={28} className="mt-12" />
        <Skeleton width={260} height={18} className="mt-12" />
      </div>
      <div className="run-layout">
        <div className="run-main">
          <div className="pipeline">
            <Skeleton width="100%" height={70} />
          </div>
          {Array.from({ length: 4 }, (_, i) => (
            <div key={i} className="msg skeleton-msg">
              <Skeleton width={34} height={34} className="round" />
              <div className="msg-main">
                <Skeleton width={220} height={14} />
                <Skeleton width="100%" height={72} className="mt-8" />
              </div>
            </div>
          ))}
        </div>
        <div className="run-side">
          <div className="side-card">
            <Skeleton width="100%" height={160} />
          </div>
        </div>
      </div>
    </div>
  );
}

export function RunPage() {
  const { id = "" } = useParams();
  const navigate = useNavigate();
  const { run, error, stream, initialLastIndex, reload, applySummary } = useRun(id);
  const [actionError, setActionError] = useState<string | null>(null);
  const lightbox = useLightbox();
  const active = !!run && isActive(run.status);
  const now = useNow(1000, active);

  useDocumentTitle(run ? truncate(run.question, 60) : "Run");

  if (error) {
    if (error.status === 404) {
      return (
        <div className="container page">
          <EmptyState
            icon={SearchX}
            title="Run not found"
            action={
              <Link to="/history" className="btn">
                <ArrowLeft size={15} aria-hidden="true" /> Back to history
              </Link>
            }
          >
            There is no run with the id <code>{id}</code>. It may have been deleted by an admin.
          </EmptyState>
        </div>
      );
    }
    return (
      <div className="container page">
        <ErrorState error={error} onRetry={reload} title="Couldn’t load this run" />
      </div>
    );
  }
  if (!run) return <RunSkeleton />;

  const elapsed = elapsedSeconds(run, now);
  const askAgain = () => navigate("/", { state: { draft: draftFromRun(run) } });
  const onCancelled = ({ summary, error: err }: { summary?: RunSummary; error?: string }) => {
    setActionError(err ?? null);
    // The stream delivers the "cancelled" message and the final status; the summary updates the badge right away.
    if (summary) applySummary(summary);
  };

  return (
    <div className="container page run-page">
      <header className="run-header">
        <Link to="/history" className="back-link">
          <ArrowLeft size={14} aria-hidden="true" /> History
        </Link>
        <div className="run-head-grid">
          <h1 className="run-question">
            <Clamp maxHeight={130} moreLabel="Show the full question" lessLabel="Show less" watch={run.question}>
              <span className="prewrap">{run.question}</span>
            </Clamp>
          </h1>
          <div className="run-meta">
            <StatusBadge status={run.status} size="lg" />
            <span className="meta-item" title="Model">
              <Cpu size={14} aria-hidden="true" /> {run.model}
            </span>
            <span className="meta-item" title="Elapsed time">
              <Clock size={14} aria-hidden="true" />
              <span className="tabular">{elapsed === null ? "not started" : formatDuration(elapsed)}</span>
            </span>
            <span className="meta-item" title="Steps">
              <Footprints size={14} aria-hidden="true" />
              {run.step_count} / {run.max_steps} steps
            </span>
            <span className="meta-item faint" title={run.created_at}>
              {timeAgo(run.created_at)}
            </span>
          </div>
          <div className="run-title-actions">
            <CancelButton run={run} onCancelled={onCancelled} className="btn btn-danger btn-sm" />
            {!active && (
              <button type="button" className="btn btn-sm" onClick={askAgain}>
                <RotateCcw size={14} aria-hidden="true" /> Ask again
              </button>
            )}
          </div>
        </div>
      </header>

      {actionError && (
        <div className="alert alert-danger run-alert" role="alert">
          <TriangleAlert size={16} aria-hidden="true" className="alert-icon" />
          <div className="spacer">{actionError}</div>
          <button type="button" className="btn btn-ghost btn-icon btn-sm" aria-label="Dismiss" onClick={() => setActionError(null)}>
            <X size={14} aria-hidden="true" />
          </button>
        </div>
      )}

      <div className="run-layout">
        <div className="run-main">
          <PipelineIndicator run={run} stream={stream} />
          <AnswerCard run={run} onAskAgain={askAgain} />
          <TeamChat run={run} initialLastIndex={initialLastIndex} openImages={lightbox.open} />
        </div>
        <RunSidePanel run={run} elapsed={elapsed} onAskAgain={askAgain} onCancelled={onCancelled} openImages={lightbox.open} />
      </div>
      {lightbox.element}
    </div>
  );
}
