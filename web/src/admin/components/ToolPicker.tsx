import { useId, useMemo, useRef, useState, type KeyboardEvent } from "react";
import { Check, ChevronRight, Image as ImageIcon, Route, Search, Sparkles, X } from "lucide-react";
import type { ToolSummary } from "@shared/types";
import { TriStateCheckbox } from "@shared/TriStateCheckbox";
import {
  COLLAPSE_THRESHOLD,
  ROUTER_HINT,
  ROUTER_THRESHOLD,
  categoryIcon,
  categorySlug,
  groupToolsByCategory,
  toolMatchesQuery,
  useCategorySections,
} from "@shared/toolCategories";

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
  /** Show the note that the server's tool router shortlists tools when many are picked (for runs). */
  routerHint?: boolean;
}

/** Whether a tool can be picked: loaded on the server and, for runs, not turned off by the admin. */
export function toolUsable(tool: ToolSummary, allowAdminDisabled = false): boolean {
  return tool.available || (allowAdminDisabled && tool.disabled_by_admin);
}

export function ToolPicker({ tools, value, onChange, presets = [], disabled, allowAdminDisabled = false, routerHint = false }: ToolPickerProps) {
  const uid = useId();
  const [query, setQuery] = useState("");
  const sections = useCategorySections(tools.length <= COLLAPSE_THRESHOLD);
  const searchSections = useCategorySections(true);
  const listRef = useRef<HTMLDivElement>(null);
  const updateQuery = (q: string) => {
    setQuery(q);
    searchSections.setAll(true);
    // Show the first matches, not wherever the longer list was scrolled to.
    if (listRef.current) listRef.current.scrollTop = 0;
  };

  const selected = new Set(value);
  const available = tools.filter((t) => toolUsable(t, allowAdminDisabled));
  const availableNames = new Set(available.map((t) => t.name));
  const selectedCount = available.filter((t) => selected.has(t.name)).length;

  const groups = useMemo(() => groupToolsByCategory(tools), [tools]);
  const searching = query.trim().length > 0;
  const visibleGroups = useMemo(
    () => groups.map((g) => ({ ...g, visible: g.tools.filter((t) => toolMatchesQuery(t, query)) })).filter((g) => g.visible.length > 0),
    [groups, query],
  );
  const matchCount = visibleGroups.reduce((n, g) => n + g.visible.length, 0);
  const current = searching ? searchSections : sections;
  const allOpen = groups.every((g) => sections.isOpen(g.category));

  // Keep the order of the tool list.
  const commit = (next: Set<string>) => onChange(tools.map((t) => t.name).filter((n) => next.has(n)));
  const toggle = (name: string) => {
    const next = new Set(selected);
    if (next.has(name)) next.delete(name);
    else next.add(name);
    commit(next);
  };
  const setMany = (names: string[], on: boolean) => {
    const next = new Set(selected);
    for (const n of names) {
      if (on) next.add(n);
      else next.delete(n);
    }
    commit(next);
  };

  const onSearchKey = (event: KeyboardEvent<HTMLInputElement>) => {
    // The picker sits inside forms: Enter must not submit them.
    if (event.key === "Enter") event.preventDefault();
    if (event.key === "Escape" && query) {
      event.preventDefault();
      event.stopPropagation();
      updateQuery("");
    }
  };

  return (
    <div className="tool-picker">
      <div className="tool-picker-actions">
        <span className="muted small tabular" aria-live="polite">
          {selectedCount} of {available.length} selected
        </span>
        <span className="spacer" />
        {presets.map((p) => (
          <button
            key={p.label}
            type="button"
            className="btn btn-ghost btn-xs"
            disabled={disabled}
            onClick={() => onChange(p.tools.filter((n) => availableNames.has(n)))}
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

      <div className="tool-picker-searchrow">
        <div className="search-input">
          <Search size={15} className="faint" aria-hidden />
          <input
            className="input"
            type="search"
            value={query}
            onChange={(e) => updateQuery(e.target.value)}
            onKeyDown={onSearchKey}
            placeholder={`Search ${tools.length} tools…`}
            aria-label="Search tools"
            aria-controls={`${uid}-list`}
            autoComplete="off"
            spellCheck={false}
          />
          {query && (
            <button type="button" className="input-action" aria-label="Clear search" onClick={() => updateQuery("")}>
              <X size={14} aria-hidden />
            </button>
          )}
        </div>
        {!searching && groups.length > 1 && (
          <button type="button" className="btn btn-ghost btn-xs" onClick={() => sections.setAll(!allOpen)}>
            {allOpen ? "Collapse all" : "Expand all"}
          </button>
        )}
      </div>
      {searching && (
        <span className="sr-only" role="status">
          {matchCount === 0 ? "No tools match." : `${matchCount} tool${matchCount === 1 ? "" : "s"} match.`}
        </span>
      )}

      {routerHint && selectedCount > ROUTER_THRESHOLD && (
        <div className="tool-picker-router" role="note">
          <Route size={13} aria-hidden className="shrink-0" /> {ROUTER_HINT}
        </div>
      )}

      <div className="tool-picker-list" id={`${uid}-list`} ref={listRef}>
        {visibleGroups.length === 0 ? (
          <p className="tool-picker-empty muted small">No tools match “{query.trim()}”.</p>
        ) : (
          visibleGroups.map(({ category, tools: all, visible }) => {
            const slug = `${uid}-${categorySlug(category)}`;
            const open = current.isOpen(category);
            const usable = all.filter((t) => toolUsable(t, allowAdminDisabled));
            const picked = usable.filter((t) => selected.has(t.name)).length;
            const target = visible.filter((t) => toolUsable(t, allowAdminDisabled)).map((t) => t.name);
            const targetPicked = target.filter((n) => selected.has(n)).length;
            const state = targetPicked === 0 ? "none" : targetPicked === target.length ? "all" : "some";
            const unusable = visible.filter((t) => !toolUsable(t, allowAdminDisabled));
            const offInRuns = allowAdminDisabled ? visible.filter((t) => !t.available && t.disabled_by_admin) : [];
            const Icon = categoryIcon(category);
            return (
              <section key={category} className={open ? "tool-cat is-open" : "tool-cat"} aria-labelledby={`${slug}-name`}>
                <div className="tool-cat-head">
                  <TriStateCheckbox
                    className="tool-cat-check"
                    state={state}
                    onChange={(on) => setMany(target, on)}
                    disabled={disabled || target.length === 0}
                    label={`${state === "all" ? "Deselect" : "Select"} all ${searching ? "matching " : ""}${category} tools`}
                  />
                  <button
                    type="button"
                    className="tool-cat-toggle"
                    aria-expanded={open}
                    aria-controls={`${slug}-tools`}
                    onClick={() => current.toggle(category)}
                  >
                    <ChevronRight size={14} aria-hidden className="tool-cat-caret" />
                    <Icon size={14} aria-hidden className="faint" />
                    <span className="tool-cat-name" id={`${slug}-name`}>
                      {category}
                    </span>
                    <span className="tool-cat-count tabular">
                      {picked}/{usable.length}
                      <span className="sr-only"> selected</span>
                    </span>
                  </button>
                </div>
                {open && (
                  <div className="tool-cat-body" id={`${slug}-tools`}>
                    <div className="chips" role="group" aria-label={`${category} tools`}>
                      {visible.map((tool) => {
                        const on = selected.has(tool.name);
                        const ok = toolUsable(tool, allowAdminDisabled);
                        return (
                          <button
                            key={tool.name}
                            type="button"
                            className="chip tool-chip"
                            aria-pressed={on}
                            disabled={disabled || !ok}
                            onClick={() => toggle(tool.name)}
                            title={ok ? `${tool.name}\n${tool.description}` : `${tool.name} is unavailable: ${tool.unavailable_reason ?? "unknown reason"}`}
                          >
                            {on ? <Check size={13} aria-hidden /> : null}
                            {toolLabel(tool.name)}
                            {tool.accepts_image && <ImageIcon size={12} className="chip-meta" aria-label="accepts images" />}
                            {tool.requires_llm && <Sparkles size={12} className="chip-meta" aria-label="uses the LLM" />}
                          </button>
                        );
                      })}
                    </div>
                    {(unusable.length > 0 || offInRuns.length > 0) && (
                      <ul className="tool-picker-unavailable">
                        {unusable.map((t) => (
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
                )}
              </section>
            );
          })
        )}
      </div>
    </div>
  );
}
