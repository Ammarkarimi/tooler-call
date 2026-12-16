import { Check, Image as ImageIcon, Sparkles } from "lucide-react";
import type { ToolSummary } from "@shared/types";

/** "Object_Detector_Tool" → "Object Detector". */
export function toolLabel(name: string): string {
  return name.replace(/_Tool$/, "").replace(/_/g, " ");
}

interface ToolPickerProps {
  tools: ToolSummary[];
  value: string[];
  onChange: (value: string[]) => void;
  /** Tool names to offer as a one-click preset (e.g. the server defaults or a task's official tools). */
  presets?: { label: string; tools: string[] }[];
  disabled?: boolean;
  /** Benchmark jobs (and Try it) may use tools the admin turned off for runs. */
  allowAdminDisabled?: boolean;
}

/** Whether a tool can be picked: loaded on the server and, for runs, not turned off by the admin. */
export function toolUsable(tool: ToolSummary, allowAdminDisabled = false): boolean {
  return tool.available || (allowAdminDisabled && tool.disabled_by_admin);
}

export function ToolPicker({ tools, value, onChange, presets = [], disabled, allowAdminDisabled = false }: ToolPickerProps) {
  const selected = new Set(value);
  const available = tools.filter((t) => toolUsable(t, allowAdminDisabled));
  const unavailable = tools.filter((t) => !toolUsable(t, allowAdminDisabled));
  const offInRuns = allowAdminDisabled ? tools.filter((t) => !t.available && t.disabled_by_admin) : [];

  const toggle = (name: string) => {
    const next = new Set(selected);
    if (next.has(name)) next.delete(name);
    else next.add(name);
    // keep the order of the tool list
    onChange(tools.map((t) => t.name).filter((n) => next.has(n)));
  };

  return (
    <div className="tool-picker">
      <div className="tool-picker-actions">
        <span className="muted small tabular">
          {value.length} of {available.length} selected
        </span>
        <span className="spacer" />
        {presets.map((p) => (
          <button
            key={p.label}
            type="button"
            className="btn btn-ghost btn-xs"
            disabled={disabled}
            onClick={() => onChange(p.tools.filter((n) => available.some((t) => t.name === n)))}
          >
            {p.label}
          </button>
        ))}
        <button type="button" className="btn btn-ghost btn-xs" disabled={disabled} onClick={() => onChange(available.map((t) => t.name))}>
          All
        </button>
        <button type="button" className="btn btn-ghost btn-xs" disabled={disabled} onClick={() => onChange([])}>
          None
        </button>
      </div>
      <div className="chips" role="group" aria-label="Tools">
        {tools.map((tool) => {
          const on = selected.has(tool.name);
          const usable = toolUsable(tool, allowAdminDisabled);
          return (
            <button
              key={tool.name}
              type="button"
              className="chip tool-chip"
              aria-pressed={on}
              disabled={disabled || !usable}
              onClick={() => toggle(tool.name)}
              title={usable ? `${tool.name}\n${tool.description}` : `${tool.name} is unavailable: ${tool.unavailable_reason ?? "unknown reason"}`}
            >
              {on ? <Check size={13} aria-hidden /> : null}
              {toolLabel(tool.name)}
              {tool.accepts_image && <ImageIcon size={12} className="chip-meta" aria-label="accepts images" />}
              {tool.requires_llm && <Sparkles size={12} className="chip-meta" aria-label="uses the LLM" />}
            </button>
          );
        })}
      </div>
      {(unavailable.length > 0 || offInRuns.length > 0) && (
        <ul className="tool-picker-unavailable">
          {unavailable.map((t) => (
            <li key={t.name}>
              <strong>{toolLabel(t.name)}</strong> unavailable: {t.unavailable_reason ?? "unknown reason"}
            </li>
          ))}
          {offInRuns.map((t) => (
            <li key={t.name}>
              <strong>{toolLabel(t.name)}</strong> is turned off for runs, but jobs started here may still use it.
            </li>
          ))}
        </ul>
      )}
    </div>
  );
}
