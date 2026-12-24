import { Check, ChevronRight, Image as ImageIcon, Route, Search, X } from "lucide-react";
import { useId, useMemo, useRef, useState, type KeyboardEvent } from "react";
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
  const uid = useId();
  const [query, setQuery] = useState("");
  const sections = useCategorySections(tools.length <= COLLAPSE_THRESHOLD);
  // While searching, every section with a match starts open (and can still be collapsed).
  const searchSections = useCategorySections(true);
  const listRef = useRef<HTMLDivElement>(null);
  const updateQuery = (q: string) => {
    setQuery(q);
    searchSections.setAll(true);
    // Show the first matches, not wherever the longer list was scrolled to.
    if (listRef.current) listRef.current.scrollTop = 0;
  };

  const selectedSet = new Set(selected);
  const available = tools.filter((t) => t.available);
  const availableNames = available.map((t) => t.name);
  const selectedCount = availableNames.filter((n) => selectedSet.has(n)).length;

  const groups = useMemo(() => groupToolsByCategory(tools), [tools]);
  const searching = query.trim().length > 0;
  const visibleGroups = useMemo(
    () =>
      groups
        .map((g) => ({ ...g, visible: g.tools.filter((t) => toolMatchesQuery(t, query)) }))
        .filter((g) => g.visible.length > 0),
    [groups, query],
  );
  const matchCount = visibleGroups.reduce((n, g) => n + g.visible.length, 0);

  // Keep the server's order; drop anything that is no longer available.
  const commit = (next: Set<string>) => onChange(availableNames.filter((n) => next.has(n)));
  const toggle = (name: string) => {
    const next = new Set(selectedSet);
    if (next.has(name)) next.delete(name);
    else next.add(name);
    commit(next);
  };
  const setMany = (names: string[], on: boolean) => {
    const next = new Set(selectedSet);
    for (const n of names) {
      if (on) next.add(n);
      else next.delete(n);
    }
    commit(next);
  };

  const imageToolSelected = tools.some((t) => t.accepts_image && selectedSet.has(t.name));
  const sameAs = (list: string[]) => list.length === selected.length && list.every((n) => selectedSet.has(n));
  const defaultsAvailable = defaults.filter((n) => availableNames.includes(n));
  const allOpen = groups.every((g) => sections.isOpen(g.category));
  const current = searching ? searchSections : sections;

  const onSearchKey = (event: KeyboardEvent<HTMLInputElement>) => {
    // The picker sits inside the composer form: Enter must not start a run.
    if (event.key === "Enter") event.preventDefault();
    if (event.key === "Escape" && query) {
      event.preventDefault();
      event.stopPropagation();
      updateQuery("");
    }
  };

  return (
    <div className="tool-picker">
      <div className="tool-picker-head">
        <span className="tool-picker-count" aria-live="polite">
          <strong>{selectedCount}</strong> of {available.length} selected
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

      <div className="tool-picker-tools">
        <div className="search-box tool-picker-search">
          <Search size={15} className="search-icon" aria-hidden="true" />
          <label htmlFor={`${uid}-search`} className="sr-only">
            Search tools
          </label>
          <input
            id={`${uid}-search`}
            className="input search-input"
            type="search"
            placeholder={`Search ${tools.length} tools…`}
            value={query}
            onChange={(e) => updateQuery(e.target.value)}
            onKeyDown={onSearchKey}
            autoComplete="off"
            spellCheck={false}
            aria-controls={`${uid}-list`}
          />
          {query && (
            <button type="button" className="btn btn-ghost btn-icon btn-sm search-clear" aria-label="Clear search" onClick={() => updateQuery("")}>
              <X size={14} aria-hidden="true" />
            </button>
          )}
        </div>
        {!searching && groups.length > 1 && (
          <button type="button" className="btn btn-ghost btn-sm tool-picker-expand" onClick={() => sections.setAll(!allOpen)}>
            {allOpen ? "Collapse all" : "Expand all"}
          </button>
        )}
      </div>
      {searching && (
        <p className="sr-only" role="status">
          {matchCount === 0 ? "No tools match." : `${matchCount} tool${matchCount === 1 ? "" : "s"} match.`}
        </p>
      )}

      {selectedCount > ROUTER_THRESHOLD && (
        <p className="tool-picker-router" role="note">
          <Route size={13} aria-hidden="true" /> {ROUTER_HINT}
        </p>
      )}

      <div className="tool-picker-list" id={`${uid}-list`} ref={listRef}>
        {visibleGroups.length === 0 ? (
          <p className="tool-picker-empty faint">No tools match “{query.trim()}”.</p>
        ) : (
          visibleGroups.map(({ category, tools: all, visible }) => {
            const slug = `${uid}-${categorySlug(category)}`;
            const open = current.isOpen(category);
            const usable = all.filter((t) => t.available);
            const picked = usable.filter((t) => selectedSet.has(t.name)).length;
            const target = visible.filter((t) => t.available).map((t) => t.name);
            const targetPicked = target.filter((n) => selectedSet.has(n)).length;
            const state = targetPicked === 0 ? "none" : targetPicked === target.length ? "all" : "some";
            const unavailable = visible.filter((t) => !t.available);
            const Icon = categoryIcon(category);
            return (
              <section key={category} className={`tool-cat ${open ? "is-open" : ""}`} aria-labelledby={`${slug}-name`}>
                <div className="tool-cat-head">
                  <TriStateCheckbox
                    className="tool-cat-check"
                    state={state}
                    onChange={(on) => setMany(target, on)}
                    disabled={target.length === 0}
                    label={`${state === "all" ? "Deselect" : "Select"} all ${searching ? "matching " : ""}${category} tools`}
                  />
                  <button
                    type="button"
                    className="tool-cat-toggle"
                    aria-expanded={open}
                    aria-controls={`${slug}-tools`}
                    onClick={() => current.toggle(category)}
                  >
                    <ChevronRight size={14} aria-hidden="true" className="tool-cat-caret" />
                    <Icon size={14} aria-hidden="true" className="tool-cat-icon" />
                    <span className="tool-cat-name" id={`${slug}-name`}>
                      {category}
                    </span>
                    <span className="tool-cat-count">
                      {picked}/{usable.length}
                      <span className="sr-only"> selected</span>
                    </span>
                  </button>
                </div>
                {open && (
                  <div className="tool-cat-body" id={`${slug}-tools`}>
                    {visible.some((t) => t.available) && (
                      <div className="tool-chips" role="group" aria-label={`${category} tools`}>
                        {visible
                          .filter((t) => t.available)
                          .map((tool) => {
                            const on = selectedSet.has(tool.name);
                            return (
                              <button
                                key={tool.name}
                                type="button"
                                className={`chip tool-toggle ${on ? "active" : ""}`}
                                aria-pressed={on}
                                title={`${prettyToolName(tool.name)} — ${tool.description}${tool.accepts_image ? " (works with images)" : ""}`}
                                onClick={() => toggle(tool.name)}
                              >
                                <span className="tool-toggle-icon">
                                  {on ? <Check size={13} aria-hidden="true" /> : <ToolIcon name={tool.name} size={13} />}
                                </span>
                                {prettyToolName(tool.name)}
                                {tool.accepts_image && (
                                  <span className="tool-toggle-img" title="Works with images">
                                    <ImageIcon size={11} aria-hidden="true" />
                                    <span className="sr-only">(works with images)</span>
                                  </span>
                                )}
                              </button>
                            );
                          })}
                      </div>
                    )}
                    {unavailable.length > 0 && (
                      <ul className="tool-unavailable" aria-label={`Unavailable ${category} tools`}>
                        {unavailable.map((tool) => (
                          <li key={tool.name}>
                            <button type="button" className="chip tool-toggle unavailable" disabled aria-pressed={false}>
                              <span className="tool-toggle-icon">
                                <ToolIcon name={tool.name} size={13} />
                              </span>
                              {prettyToolName(tool.name)}
                            </button>
                            <span className="tool-unavailable-reason">{tool.unavailable_reason ?? "Not available on this server."}</span>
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
