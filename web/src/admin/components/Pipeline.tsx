import { Check, RotateCcw } from "lucide-react";
import { PIPELINE, roleInfo, teamColorVar } from "@shared/roles";
import type { RunMessage, RunStatus } from "@shared/types";
import { roleIcon } from "./RoleIcon";

/** The role that is working right now: the recipient of the latest message. */
export function activeRole(messages: RunMessage[], status: RunStatus, currentRole: string | null): string | null {
  if (status !== "running") return null;
  const last = messages[messages.length - 1];
  if (!last) return "Query Analyzer";
  if (PIPELINE.includes(last.recipient)) return last.recipient;
  if (currentRole && PIPELINE.includes(currentRole)) return currentRole;
  return null;
}

interface PipelineProps {
  messages: RunMessage[];
  status: RunStatus;
  currentRole: string | null;
  step: number;
  maxSteps: number;
}

export function Pipeline({ messages, status, currentRole, step, maxSteps }: PipelineProps) {
  const active = activeRole(messages, status, currentRole);
  const spoken = new Set(messages.map((m) => m.sender));
  const loopRoles = new Set(["Action Predictor", "Command Generator", "Command Executor", "Context Verifier"]);
  return (
    <div className="pipeline" aria-label="Agent pipeline">
      <ol className="pipeline-track">
        {PIPELINE.map((role, i) => {
          const info = roleInfo(role);
          const Icon = roleIcon(role);
          const isActive = active === role;
          const done = spoken.has(role) && !isActive;
          const state = isActive ? "active" : done ? "done" : "idle";
          return (
            <li
              key={role}
              className={`pipeline-node pipeline-${state} ${loopRoles.has(role) ? "pipeline-loop" : ""}`}
              style={{ ["--node-color" as string]: teamColorVar(info.team) }}
              aria-current={isActive ? "step" : undefined}
            >
              {i > 0 && <span className="pipeline-connector" aria-hidden />}
              <span className="pipeline-dot" aria-hidden>
                {done ? <Check size={14} strokeWidth={2.5} /> : <Icon size={15} />}
              </span>
              <span className="pipeline-label">
                <span className="pipeline-name">{role}</span>
                <span className="pipeline-team">{isActive ? "working…" : info.team}</span>
              </span>
            </li>
          );
        })}
      </ol>
      <div className="pipeline-meta">
        <RotateCcw size={12} aria-hidden />
        <span className="tabular">
          Step {Math.max(step, 0)} of {maxSteps}
        </span>
        <span className="faint">· the Planner–Executor loop repeats until the Context Verifier says STOP</span>
      </div>
    </div>
  );
}
