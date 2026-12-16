import { Brain, CircleCheck, CircleSlash, ImageIcon, Search, SearchX, Star, X } from "lucide-react";
import { useEffect, useMemo, useState } from "react";
import { ApiError, api } from "@shared/api";
import type { ToolCard } from "@shared/types";
import { EmptyState, ErrorState, Skeleton } from "../components/ui";
import { useDocumentTitle } from "../hooks/useDocumentTitle";
import { prettyKey, prettyToolName, splitInputType, toolIcon } from "../lib/tools";

type Filter = "all" | "available" | "default" | "image";

function MetadataValue({ value }: { value: unknown }) {
  if (Array.isArray(value)) {
    return (
      <ul className="meta-list">
        {value.map((item, i) => (
          <li key={i}>{typeof item === "string" ? item : JSON.stringify(item)}</li>
        ))}
      </ul>
    );
  }
  if (value && typeof value === "object") return <pre className="meta-pre">{JSON.stringify(value, null, 2)}</pre>;
  return <p className="meta-text">{String(value)}</p>;
}

function ToolCardView({ tool }: { tool: ToolCard }) {
  const Icon = toolIcon(tool.name);
  const inputs = Object.entries(tool.input_types ?? {});
  const output = splitInputType(tool.output_type ?? "");
  const metadata = Object.entries(tool.user_metadata ?? {}).filter(([, v]) => v !== null && v !== undefined && v !== "");
  const hasMore = (tool.demo_commands?.length ?? 0) > 0 || metadata.length > 0;

  return (
    <article className={`tool-card ${tool.available ? "" : "tool-card-off"}`} aria-labelledby={`tool-${tool.name}`}>
      <header className="tool-card-head">
        <span className="tool-card-icon">
          <Icon size={20} aria-hidden="true" />
        </span>
        <div className="tool-card-titles">
          <h2 id={`tool-${tool.name}`} className="tool-card-name">
            {prettyToolName(tool.name)}
          </h2>
          <span className="tool-card-raw mono">
            {tool.name}
            {tool.version ? ` · v${tool.version}` : ""}
          </span>
        </div>
      </header>

      <div className="tool-badges">
        {tool.available ? (
          <span className="badge badge-success">
            <CircleCheck size={12} aria-hidden="true" /> Available
          </span>
        ) : (
          <span className="badge badge-danger">
            <CircleSlash size={12} aria-hidden="true" /> Unavailable
          </span>
        )}
        {tool.enabled_by_default && (
          <span className="badge badge-accent">
            <Star size={12} aria-hidden="true" /> On by default
          </span>
        )}
        {tool.accepts_image && (
          <span className="badge badge-info">
            <ImageIcon size={12} aria-hidden="true" /> Works with images
          </span>
        )}
        {tool.requires_llm && (
          <span className="badge">
            <Brain size={12} aria-hidden="true" /> Uses the LLM
          </span>
        )}
      </div>

      {!tool.available && tool.unavailable_reason && <p className="inline-note inline-note-danger">{tool.unavailable_reason}</p>}

      <p className="tool-card-desc">{tool.description}</p>

      {inputs.length > 0 && (
        <div className="tool-io">
          <h3 className="tool-io-title">Inputs</h3>
          <table className="io-table">
            <tbody>
              {inputs.map(([name, spec]) => {
                const { type, description } = splitInputType(spec);
                return (
                  <tr key={name}>
                    <th scope="row">
                      <code>{name}</code>
                    </th>
                    <td className="io-type">{type && <span className="type-pill">{type}</span>}</td>
                    <td className="io-desc">{description}</td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        </div>
      )}
      {tool.output_type && (
        <div className="tool-io">
          <h3 className="tool-io-title">Output</h3>
          <p className="tool-output">
            {output.type && <span className="type-pill">{output.type}</span>} {output.description}
          </p>
        </div>
      )}

      {hasMore && (
        <details className="disclosure tool-more">
          <summary>Demo commands &amp; notes</summary>
          <div className="disclosure-body">
            {tool.demo_commands.length > 0 && (
              <div className="demo-list">
                {tool.demo_commands.map((demo, i) => (
                  <figure key={i} className="demo">
                    <pre className="demo-code">
                      <code>{demo.command}</code>
                    </pre>
                    {demo.description && <figcaption className="faint">{demo.description}</figcaption>}
                  </figure>
                ))}
              </div>
            )}
            {metadata.map(([key, value]) => (
              <div key={key} className="meta-block">
                <h4 className="meta-title">{prettyKey(key)}</h4>
                <MetadataValue value={value} />
              </div>
            ))}
          </div>
        </details>
      )}
    </article>
  );
}

export function ToolsPage() {
  useDocumentTitle("Tools");
  const [tools, setTools] = useState<ToolCard[] | null>(null);
  const [error, setError] = useState<ApiError | null>(null);
  const [attempt, setAttempt] = useState(0);
  const [query, setQuery] = useState("");
  const [filter, setFilter] = useState<Filter>("all");

  useEffect(() => {
    let cancelled = false;
    setError(null);
    api
      .tools()
      .then((list) => !cancelled && setTools(list))
      .catch((err) => !cancelled && setError(err as ApiError));
    return () => {
      cancelled = true;
    };
  }, [attempt]);

  const visible = useMemo(() => {
    if (!tools) return [];
    const q = query.trim().toLowerCase();
    return tools.filter((t) => {
      if (filter === "available" && !t.available) return false;
      if (filter === "default" && !t.enabled_by_default) return false;
      if (filter === "image" && !t.accepts_image) return false;
      if (!q) return true;
      return (
        t.name.toLowerCase().includes(q) ||
        prettyToolName(t.name).toLowerCase().includes(q) ||
        t.description.toLowerCase().includes(q)
      );
    });
  }, [tools, query, filter]);

  const counts = tools
    ? { all: tools.length, available: tools.filter((t) => t.available).length, default: tools.filter((t) => t.enabled_by_default).length, image: tools.filter((t) => t.accepts_image).length }
    : null;

  return (
    <div className="container page">
      <div className="page-head">
        <div>
          <h1>Tools</h1>
          <p className="muted page-lead">
            Each tool comes with a <strong>tool card</strong>: a description, input and output types, demo commands, and notes on
            limitations and best practices. The agents read exactly these cards when they plan which tool to use next.
          </p>
        </div>
      </div>

      <div className="history-toolbar">
        <div className="search-box">
          <Search size={16} className="search-icon" aria-hidden="true" />
          <label htmlFor="tool-search" className="sr-only">
            Search tools
          </label>
          <input
            id="tool-search"
            className="input search-input"
            type="search"
            placeholder="Search tools…"
            value={query}
            onChange={(e) => setQuery(e.target.value)}
          />
          {query && (
            <button type="button" className="btn btn-ghost btn-icon btn-sm search-clear" aria-label="Clear search" onClick={() => setQuery("")}>
              <X size={14} aria-hidden="true" />
            </button>
          )}
        </div>
        <div className="filter-chips" role="group" aria-label="Filter tools">
          {(
            [
              ["all", "All"],
              ["available", "Available"],
              ["default", "On by default"],
              ["image", "Works with images"],
            ] as [Filter, string][]
          ).map(([value, label]) => (
            <button
              key={value}
              type="button"
              className={`chip chip-sm ${filter === value ? "active" : ""}`}
              aria-pressed={filter === value}
              onClick={() => setFilter(value)}
            >
              {label}
              {counts && <span className="chip-count">{counts[value]}</span>}
            </button>
          ))}
        </div>
      </div>

      {error ? (
        <ErrorState error={error} onRetry={() => setAttempt((n) => n + 1)} title="Couldn’t load the tools" />
      ) : !tools ? (
        <div className="tools-grid">
          {Array.from({ length: 6 }, (_, i) => (
            <div key={i} className="tool-card" aria-hidden="true">
              <div className="row">
                <Skeleton width={40} height={40} />
                <Skeleton width="50%" height={18} />
              </div>
              <Skeleton width="40%" height={20} className="mt-12" />
              <Skeleton width="100%" height={12} className="mt-12" />
              <Skeleton width="85%" height={12} className="mt-8" />
              <Skeleton width="100%" height={70} className="mt-12" />
            </div>
          ))}
        </div>
      ) : visible.length === 0 ? (
        <EmptyState icon={SearchX} title="No tools match">
          Try another search term or filter.
        </EmptyState>
      ) : (
        <div className="tools-grid">
          {visible.map((tool) => (
            <ToolCardView key={tool.name} tool={tool} />
          ))}
        </div>
      )}
    </div>
  );
}
