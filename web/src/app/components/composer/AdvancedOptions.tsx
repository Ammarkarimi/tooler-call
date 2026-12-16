import { useEffect, useState } from "react";
import type { Limits } from "@shared/types";
import { formatDuration } from "@shared/format";
import { Switch } from "../ui";

/** Number box that lets you type freely and clamps when you leave it (or press Enter). */
function NumberInput({
  id,
  value,
  min,
  max,
  onCommit,
}: {
  id: string;
  value: number;
  min: number;
  max: number;
  onCommit: (value: number) => void;
}) {
  const [text, setText] = useState(String(value));
  useEffect(() => setText(String(value)), [value]);
  const commit = () => {
    const parsed = Number(text);
    const next = Number.isFinite(parsed) && text.trim() !== "" ? Math.min(max, Math.max(min, Math.round(parsed))) : value;
    setText(String(next));
    if (next !== value) onCommit(next);
  };
  return (
    <input
      id={id}
      className="input input-num"
      type="number"
      inputMode="numeric"
      min={min}
      max={max}
      value={text}
      onChange={(e) => setText(e.target.value)}
      onBlur={commit}
      onKeyDown={(e) => {
        if (e.key === "Enter") {
          e.preventDefault();
          commit();
        }
      }}
    />
  );
}

export function AdvancedOptions({
  limits,
  maxSteps,
  maxTime,
  shareFeedback,
  onChange,
}: {
  limits: Limits;
  maxSteps: number;
  maxTime: number;
  shareFeedback: boolean;
  onChange: (patch: { maxSteps?: number; maxTime?: number; shareFeedback?: boolean }) => void;
}) {
  const clampSteps = (n: number) => Math.min(limits.max_steps_cap, Math.max(1, Math.round(n || 1)));
  const clampTime = (n: number) => Math.min(limits.max_time_cap, Math.max(10, Math.round(n || 10)));

  return (
    <div className="advanced">
      <div className="advanced-grid">
        <div className="field">
          <label className="label" htmlFor="opt-steps">
            Max steps
          </label>
          <div className="range-row">
            <input
              type="range"
              min={1}
              max={limits.max_steps_cap}
              value={maxSteps}
              onChange={(e) => onChange({ maxSteps: clampSteps(Number(e.target.value)) })}
              aria-label="Max steps slider"
            />
            <NumberInput id="opt-steps" value={maxSteps} min={1} max={limits.max_steps_cap} onCommit={(v) => onChange({ maxSteps: v })} />
          </div>
          <p className="hint">
            Tool calls before the summarizer must answer. Paper: 10 · this server allows up to {limits.max_steps_cap}.
          </p>
        </div>
        <div className="field">
          <label className="label" htmlFor="opt-time">
            Max time (seconds)
          </label>
          <div className="range-row">
            <input
              type="range"
              min={10}
              max={limits.max_time_cap}
              step={10}
              value={maxTime}
              onChange={(e) => onChange({ maxTime: clampTime(Number(e.target.value)) })}
              aria-label="Max time slider"
            />
            <NumberInput id="opt-time" value={maxTime} min={10} max={limits.max_time_cap} onCommit={(v) => onChange({ maxTime: v })} />
          </div>
          <p className="hint">
            ≈ {formatDuration(maxTime)}. Paper: 300 s · up to {formatDuration(limits.max_time_cap)} here.
          </p>
        </div>
      </div>
      <div className="switch-row">
        <Switch checked={shareFeedback} onChange={(v) => onChange({ shareFeedback: v })} labelledBy="opt-feedback-label" describedBy="opt-feedback-hint" />
        <div>
          <div id="opt-feedback-label" className="switch-label">
            Share verifier feedback <span className="badge badge-accent">Extension</span>
          </div>
          <p id="opt-feedback-hint" className="hint">
            Passes the Context Verifier’s last explanation to the Action Predictor so it knows what is still missing. This
            is not part of the paper, where it is off.
          </p>
        </div>
      </div>
    </div>
  );
}
