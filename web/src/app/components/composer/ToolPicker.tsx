import { Check, Image as ImageIcon } from "lucide-react";
import type { ToolSummary } from "@shared/types";
import { prettyToolName, ToolIcon } from "../../lib/tools";

export function ToolPicker({
  tools,
  selected,
  defaults,
  onChange,
  hasImage,
}: {
  tools: ToolSummary[];
  selected: string[];
  defaults: string[];
  onChange: (tools: string[]) => void;
  hasImage: boolean;
}) {
  const selectedSet = new Set(selected);
  const available = tools.filter((t) => t.available);
  const availableNames = available.map((t) => t.name);
  // Keep the server's order but list unavailable tools last.
  const ordered = [...available, ...tools.filter((t) => !t.available)];

  const toggle = (name: string) => {
    if (selectedSet.has(name)) onChange(selected.filter((n) => n !== name));
    else onChange(availableNames.filter((n) => selectedSet.has(n) || n === name));
  };

  const imageToolSelected = tools.some((t) => t.accepts_image && selectedSet.has(t.name));
  const sameAs = (list: string[]) => list.length === selected.length && list.every((n) => selectedSet.has(n));
  const defaultsAvailable = defaults.filter((n) => availableNames.includes(n));

  return (
    <div className="tool-picker">
      <div className="tool-picker-head">
        <span className="tool-picker-count">
          <strong>{selected.length}</strong> of {available.length} tools
        </span>
        <div className="seg" role="group" aria-label="Quick select">
          <button type="button" className="seg-btn" onClick={() => onChange(availableNames)} disabled={sameAs(availableNames)}>
            All
          </button>
          <button type="button" className="seg-btn" onClick={() => onChange([])} disabled={selected.length === 0}>
            None
          </button>
          <button type="button" className="seg-btn" onClick={() => onChange(defaultsAvailable)} disabled={sameAs(defaultsAvailable)}>
            Defaults
          </button>
        </div>
      </div>
      <div className="tool-chips" role="group" aria-label="Tools the agents may use">
        {ordered.map((tool) => {
          const on = selectedSet.has(tool.name);
          const title = tool.available
            ? `${prettyToolName(tool.name)} — ${tool.description}${tool.accepts_image ? " (works with images)" : ""}`
            : `Unavailable: ${tool.unavailable_reason ?? "not available on this server"}`;
          return (
            <button
              key={tool.name}
              type="button"
              className={`chip tool-toggle ${on ? "active" : ""} ${tool.available ? "" : "unavailable"}`}
              aria-pressed={on}
              disabled={!tool.available}
              title={title}
              onClick={() => toggle(tool.name)}
            >
              <span className="tool-toggle-icon">{on ? <Check size={13} aria-hidden="true" /> : <ToolIcon name={tool.name} size={13} />}</span>
              {prettyToolName(tool.name)}
              {tool.accepts_image && (
                <span className="tool-toggle-img" aria-label="works with images" title="Works with images">
                  <ImageIcon size={11} aria-hidden="true" />
                </span>
              )}
            </button>
          );
        })}
      </div>
      <p className="hint tool-picker-hint">
        <ImageIcon size={12} aria-hidden="true" /> marks tools that look at the attached image. Hover a tool for details; greyed-out
        tools aren’t available on this server.
      </p>
      {hasImage && !imageToolSelected && (
        <p className="inline-note inline-note-warning" role="status">
          You attached an image, but none of the selected tools can look at it.
        </p>
      )}
      {selected.length === 0 && (
        <p className="inline-note inline-note-warning" role="status">
          No tools selected — the agents will have to answer from the model’s own knowledge.
        </p>
      )}
    </div>
  );
}
