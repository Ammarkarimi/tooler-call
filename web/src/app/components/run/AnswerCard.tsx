import { Ban, ChevronDown, CircleCheck, RotateCcw, Sparkles, TriangleAlert } from "lucide-react";
import { RichText as Markdown } from "../RichText";
import type { RunDetail } from "@shared/types";
import { answerText, detailedAnswer } from "../../lib/run";
import { Clamp, CopyButton } from "../ui";

export function AnswerCard({ run, onAskAgain }: { run: RunDetail; onAskAgain: () => void }) {
  const answer = answerText(run);
  const detailed = detailedAnswer(run);

  if (run.status === "failed") {
    return (
      <section className="answer-card answer-failed" aria-labelledby="answer-title">
        <div className="answer-head">
          <span className="answer-icon answer-icon-danger">
            <TriangleAlert size={18} aria-hidden="true" />
          </span>
          <h2 id="answer-title" className="answer-title">
            The run failed
          </h2>
          <button type="button" className="btn btn-sm" onClick={onAskAgain}>
            <RotateCcw size={14} aria-hidden="true" /> Try again
          </button>
        </div>
        <p className="answer-error prewrap">{run.error || "The agents stopped because of an error. See the conversation below for details."}</p>
        {answer && <Markdown className="answer-body">{answer}</Markdown>}
      </section>
    );
  }

  if (run.status === "cancelled" && !answer) {
    return (
      <section className="answer-card answer-cancelled" aria-labelledby="answer-title">
        <div className="answer-head">
          <span className="answer-icon">
            <Ban size={18} aria-hidden="true" />
          </span>
          <h2 id="answer-title" className="answer-title">
            Cancelled
          </h2>
          <button type="button" className="btn btn-sm" onClick={onAskAgain}>
            <RotateCcw size={14} aria-hidden="true" /> Ask again
          </button>
        </div>
        <p className="muted">The run was stopped before the agents reached an answer. The conversation so far is below.</p>
      </section>
    );
  }

  if (!answer) return null;

  const done = run.status === "completed";
  return (
    <section className={`answer-card ${done ? "answer-done" : "answer-pending"}`} aria-labelledby="answer-title" aria-live="polite">
      <div className="answer-head">
        <span className="answer-icon answer-icon-success">
          {done ? <CircleCheck size={18} aria-hidden="true" /> : <Sparkles size={18} aria-hidden="true" />}
        </span>
        <h2 id="answer-title" className="answer-title">
          Answer
        </h2>
        <CopyButton text={answer} label="Copy answer" />
      </div>
      <Clamp maxHeight={460} watch={answer} moreLabel="Show the whole answer">
        <Markdown className="answer-body">{answer}</Markdown>
      </Clamp>
      {detailed && detailed !== answer && (
        <details className="answer-details">
          <summary>
            <ChevronDown size={16} aria-hidden="true" className="answer-details-caret" />
            Detailed answer
            <span className="faint">— the Solution Summarizer’s full write-up</span>
          </summary>
          <div className="answer-details-body">
            <div className="answer-details-actions">
              <CopyButton text={detailed} label="Copy" className="btn btn-ghost btn-sm" />
            </div>
            <Markdown>{detailed}</Markdown>
          </div>
        </details>
      )}
    </section>
  );
}
