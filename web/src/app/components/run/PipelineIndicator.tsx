import { Repeat, WifiOff } from "lucide-react";
import { PIPELINE, roleInfo } from "@shared/roles";
import type { RunDetail } from "@shared/types";
import type { StreamState } from "../../hooks/useRun";
import { currentTool, nextRole } from "../../lib/run";
import { teamClass } from "../../lib/roles";
import { prettyToolName } from "../../lib/tools";
import { RoleAvatar } from "../ui";

type NodeState = "idle" | "done" | "active";

function activity(run: RunDetail, active: string | null): string {
  const tool = currentTool(run.messages);
  const toolName = tool ? prettyToolName(tool) : "the tool";
  switch (run.status) {
    case "queued":
      return "Waiting in the queue for a free worker…";
    case "completed":
      return run.step_count >= run.max_steps
        ? `Finished after ${run.step_count} steps — the step budget ran out, so the summarizer answered with what it had.`
        : `Finished after ${run.step_count} step${run.step_count === 1 ? "" : "s"}.`;
    case "failed":
      return run.current_step > 0 ? `Stopped with an error during step ${run.current_step}.` : "Stopped with an error.";
    case "cancelled":
      return "Cancelled — the agents stopped before their next turn.";
  }
  switch (active) {
    case "Query Analyzer":
      return "Query Analyzer is reading the question and drafting a plan…";
    case "Action Predictor":
      return "Action Predictor is choosing the next sub-goal and tool…";
    case "Command Generator":
      return `Command Generator is writing the call for ${toolName}…`;
    case "Command Executor":
      return `Command Executor is running ${toolName}…`;
    case "Context Verifier":
      return "Context Verifier is checking whether the evidence is enough…";
    case "Solution Summarizer":
      return run.current_step >= run.max_steps
        ? "Step budget reached — Solution Summarizer is writing the answer…"
        : "Solution Summarizer is writing the answer…";
    default:
      return "Working…";
  }
}

export function PipelineIndicator({ run, stream }: { run: RunDetail; stream: StreamState }) {
  const running = run.status === "running";
  // The role working right now is the recipient of the latest message (current_role spoke last).
  const working = nextRole(run.status, run.messages, run.max_steps) ?? (running && !run.messages.length ? "Query Analyzer" : null);

  // Which roles have spoken in the current step.
  const step = run.current_step;
  const spokeThisStep = new Set(run.messages.filter((m) => m.step === step).map((m) => m.sender));
  const everSpoke = new Set(run.messages.map((m) => m.sender));
  const finished = run.status === "completed";

  const stateOf = (role: string): NodeState => {
    if (working === role) return "active";
    if (finished) return everSpoke.has(role) ? "done" : "idle";
    if (role === "Query Analyzer") return everSpoke.has(role) ? "done" : "idle";
    if (role === "Solution Summarizer") return everSpoke.has(role) ? "done" : "idle";
    return spokeThisStep.has(role) ? "done" : "idle";
  };

  const terminal = run.status === "completed" || run.status === "failed" || run.status === "cancelled";
  const stepText =
    run.status === "queued"
      ? "Queued"
      : terminal
        ? `${run.step_count} of ${run.max_steps} steps`
        : step <= 0
          ? "Planning"
          : `Step ${Math.min(step, run.max_steps)} of ${run.max_steps}`;

  return (
    <section className={`pipeline ${running ? "pipeline-live" : ""}`} aria-label="Agent pipeline">
      <div className="pipeline-top">
        <div className="pipeline-step">
          {running && <span className="live-dot" aria-hidden="true" />}
          <span className="pipeline-step-text">{stepText}</span>
        </div>
        <p className="pipeline-activity" aria-live="polite">
          {activity(run, working)}
        </p>
        {stream === "reconnecting" && (
          <span className="badge badge-warning pipeline-conn" role="status">
            <WifiOff size={12} aria-hidden="true" /> Reconnecting…
          </span>
        )}
        {stream === "live" && running && <span className="badge badge-success pipeline-conn">Live</span>}
      </div>
      <ol className="pipeline-track">
        {PIPELINE.map((role, i) => {
          const state = stateOf(role);
          const info = roleInfo(role);
          const inLoop = i >= 1 && i <= 4;
          return (
            <li
              key={role}
              className={`pipeline-node pipeline-${state} ${teamClass(info.team)} ${inLoop ? "pipeline-loop" : ""}`}
              aria-current={state === "active" ? "step" : undefined}
              title={`${role} (${info.team}) — ${info.short}`}
            >
              <span className="pipeline-avatar">
                <RoleAvatar role={role} size={30} pulse={state === "active"} />
              </span>
              <span className="pipeline-label">{role}</span>
              <span className="sr-only">{state === "active" ? " — working now" : state === "done" ? " — done" : ""}</span>
            </li>
          );
        })}
      </ol>
      <div className="pipeline-loop-note" aria-hidden="true">
        <Repeat size={12} /> repeats until the verifier says STOP
      </div>
    </section>
  );
}
