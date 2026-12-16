import { useMemo, useState } from "react";
import { ChevronDown, CircleCheck, CircleX, FlaskConical, Image as ImageIcon, LoaderCircle, Play, Search, Sparkles, TriangleAlert, Wrench } from "lucide-react";
import { api, withToken } from "@shared/api";
import { formatDuration, prettyJson } from "@shared/format";
import type { AdminSettings, Example, ToolCard, ToolRunResult } from "@shared/types";
import { ImagePicker, type PickedImage } from "../components/ImagePicker";
import { toolLabel } from "../components/ToolPicker";
import { CopyButton, EmptyState, ErrorAlert, PageHeader, Segmented, SkeletonCard, Toggle } from "../components/ui";
import { useAppData } from "../lib/appdata";
import { errorMessage } from "../lib/errors";
import { useApi, useDocumentTitle } from "../lib/hooks";
import { formatJson, initialArguments } from "../lib/toolArgs";
import { useToast } from "../lib/toast";

function MetadataValue({ value }: { value: unknown }) {
  if (Array.isArray(value)) {
    return (
      <ul className="meta-list">
        {value.map((v, i) => (
          <li key={i}>{typeof v === "string" ? v : prettyJson(v)}</li>
        ))}
      </ul>
    );
  }
  if (typeof value === "string") return <p className="meta-text">{value}</p>;
  return <pre className="code-block">{prettyJson(value)}</pre>;
}

function metaTitle(key: string): string {
  const k = key.replace(/_/g, " ");
  return k.charAt(0).toUpperCase() + k.slice(1);
}

function TryIt({ tool, examples, models, defaultModel }: { tool: ToolCard; examples: Example[]; models: string[]; defaultModel: string }) {
  const [demo, setDemo] = useState(0);
  const [text, setText] = useState(() => formatJson(initialArguments(tool, 0)));
  const [image, setImage] = useState<PickedImage | null>(null);
  const [model, setModel] = useState(defaultModel);
  const [running, setRunning] = useState(false);
  const [result, setResult] = useState<ToolRunResult | null>(null);
  const [requestError, setRequestError] = useState<string | null>(null);

  const parsed = useMemo((): { ok: true; value: Record<string, unknown> } | { ok: false; error: string } => {
    try {
      const value = JSON.parse(text || "{}");
      if (!value || typeof value !== "object" || Array.isArray(value)) return { ok: false, error: "Arguments must be a JSON object." };
      return { ok: true, value };
    } catch (err) {
      return { ok: false, error: (err as Error).message };
    }
  }, [text]);

  const loadDemo = (i: number) => {
    setDemo(i);
    setText(formatJson(initialArguments(tool, i)));
  };

  const run = async () => {
    if (!parsed.ok) return;
    setRunning(true);
    setResult(null);
    setRequestError(null);
    try {
      const res = await api.admin.runTool(tool.name, {
        arguments: parsed.value,
        image_id: tool.accepts_image ? image?.id ?? null : undefined,
        model: tool.requires_llm ? model : undefined,
      });
      setResult(res);
    } catch (err) {
      setRequestError(errorMessage(err));
    } finally {
      setRunning(false);
    }
  };

  const needsImage = tool.accepts_image && "image" in tool.input_types && !image;
  const resultText = result ? prettyJson(result.result) : "";

  return (
    <div className="tryit">
      <div className="tryit-head">
        <FlaskConical size={15} aria-hidden />
        <strong>Try it</strong>
        <span className="faint small">Runs the tool once, outside the agent loop.</span>
      </div>

      {tool.demo_commands.length > 1 && (
        <div className="tryit-demos">
          <span className="faint small">Load example:</span>
          {tool.demo_commands.map((d, i) => (
            <button key={i} type="button" className={i === demo ? "chip chip-sm active" : "chip chip-sm"} onClick={() => loadDemo(i)} title={d.command}>
              {d.description || `Example ${i + 1}`}
            </button>
          ))}
        </div>
      )}

      <label className="label" htmlFor={`args-${tool.name}`}>
        Arguments (JSON)
      </label>
      <textarea
        id={`args-${tool.name}`}
        className={parsed.ok ? "textarea mono json-editor" : "textarea mono json-editor input-invalid"}
        value={text}
        onChange={(e) => setText(e.target.value)}
        spellCheck={false}
        rows={Math.min(12, Math.max(4, text.split("\n").length + 1))}
        aria-invalid={!parsed.ok}
      />
      {!parsed.ok && <div className="field-error">Invalid JSON: {parsed.error}</div>}

      {tool.accepts_image && (
        <div className="field">
          <span className="label">Image</span>
          <ImagePicker value={image} onChange={setImage} examples={examples} compact />
          <div className="hint">
            The server sets <code>arguments.image</code> to the chosen image's path.
          </div>
        </div>
      )}

      {tool.requires_llm && (
        <div className="field">
          <label className="label" htmlFor={`model-${tool.name}`}>
            Model
          </label>
          <select id={`model-${tool.name}`} className="select" value={model} onChange={(e) => setModel(e.target.value)}>
            {models.map((m) => (
              <option key={m} value={m}>
                {m}
              </option>
            ))}
          </select>
        </div>
      )}

      <div className="tryit-actions">
        <button className="btn btn-primary" onClick={run} disabled={running || !parsed.ok || !tool.available}>
          {running ? <LoaderCircle size={15} className="spin" /> : <Play size={14} />} Run tool
        </button>
        {!tool.available && <span className="small text-warning">Unavailable: {tool.unavailable_reason}</span>}
        {needsImage && tool.available && <span className="small faint">Pick an image first (this tool reads one).</span>}
      </div>

      {requestError && (
        <div className="alert alert-danger" role="alert">
          <TriangleAlert size={16} className="shrink-0" aria-hidden /> {requestError}
        </div>
      )}

      {result && (
        <div className="tryit-result">
          <div className="tryit-result-head">
            {result.ok ? (
              <span className="badge badge-success">
                <CircleCheck size={12} /> Success
              </span>
            ) : (
              <span className="badge badge-danger">
                <CircleX size={12} /> Error
              </span>
            )}
            <span className="faint small tabular">{formatDuration(result.elapsed_ms / 1000)}</span>
            <span className="spacer" />
            {result.ok && <CopyButton text={resultText} />}
          </div>
          {result.error && <div className="alert alert-danger small">{result.error}</div>}
          {result.ok && <pre className="code-block tryit-output">{readableJson(resultText)}</pre>}
          {result.files.length > 0 && (
            <div className="log-files">
              {result.files.map((url) => (
                <a key={url} href={withToken(url)} target="_blank" rel="noreferrer" className="log-file log-file-lg">
                  <img src={withToken(url)} alt="Tool output" />
                </a>
              ))}
            </div>
          )}
        </div>
      )}
    </div>
  );
}

function ToolItem({
  tool,
  isDefault,
  onToggleDefault,
  saving,
  examples,
  models,
  defaultModel,
}: {
  tool: ToolCard;
  isDefault: boolean;
  onToggleDefault: (on: boolean) => void;
  saving: boolean;
  examples: Example[];
  models: string[];
  defaultModel: string;
}) {
  const [open, setOpen] = useState(false);
  const meta = Object.entries(tool.user_metadata ?? {});
  return (
    <article className={open ? "card tool-card open" : "card tool-card"}>
      <div className="tool-card-head">
        <button className="tool-card-toggle" onClick={() => setOpen((o) => !o)} aria-expanded={open} aria-controls={`tool-${tool.name}`}>
          <span className={tool.available ? "tool-icon" : "tool-icon tool-icon-off"} aria-hidden>
            <Wrench size={16} />
          </span>
          <span className="tool-card-titles">
            <span className="tool-card-name">
              {toolLabel(tool.name)}
              <span className="faint small mono tool-version">v{tool.version}</span>
            </span>
            <span className="tool-card-desc">{tool.description}</span>
          </span>
        </button>
        <div className="tool-card-badges">
          {tool.available ? (
            <span className="badge badge-success">Available</span>
          ) : (
            <span className="badge badge-warning" title={tool.unavailable_reason ?? undefined}>
              Unavailable
            </span>
          )}
          {tool.requires_llm && (
            <span className="badge" title="Calls the LLM (uses the run's model)">
              <Sparkles size={11} /> LLM
            </span>
          )}
          {tool.accepts_image && (
            <span className="badge" title="Reads an image">
              <ImageIcon size={11} /> Image
            </span>
          )}
          {!tool.load_with_all && (
            <span className="badge badge-info" title="Not part of 'all': loads only when named">
              Opt-in
            </span>
          )}
        </div>
        <div className="tool-card-default">
          <Toggle checked={isDefault} onChange={onToggleDefault} disabled={saving || (!tool.available && !isDefault)} label="Default" />
        </div>
        <button className="btn btn-ghost btn-icon btn-sm" onClick={() => setOpen((o) => !o)} aria-label={open ? "Collapse" : "Expand"}>
          <ChevronDown size={16} className={open ? "rot-180" : undefined} />
        </button>
      </div>
      {!tool.available && (
        <div className="tool-card-warning">
          <TriangleAlert size={14} aria-hidden /> {tool.unavailable_reason ?? "This tool cannot load on this server."}
        </div>
      )}
      {open && (
        <div className="tool-card-body" id={`tool-${tool.name}`}>
          <div className="tool-card-info">
            <div className="mono small faint">{tool.name}</div>
            <h4>Inputs</h4>
            {Object.keys(tool.input_types).length === 0 ? (
              <p className="muted small">No inputs.</p>
            ) : (
              <table className="table table-compact inputs-table">
                <tbody>
                  {Object.entries(tool.input_types).map(([name, type]) => (
                    <tr key={name}>
                      <td className="mono nowrap">{name}</td>
                      <td className="muted">{type}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            )}
            <h4>Output</h4>
            <p className="muted small">{tool.output_type}</p>
            {tool.demo_commands.length > 0 && (
              <>
                <h4>Demo commands</h4>
                <ul className="demo-list">
                  {tool.demo_commands.map((d, i) => (
                    <li key={i}>
                      <code className="demo-code">{d.command}</code>
                      {d.description && <div className="faint small">{d.description}</div>}
                    </li>
                  ))}
                </ul>
              </>
            )}
            {meta.map(([key, value]) => (
              <div key={key}>
                <h4>{metaTitle(key)}</h4>
                <MetadataValue value={value} />
              </div>
            ))}
          </div>
          <TryIt tool={tool} examples={examples} models={models} defaultModel={defaultModel} />
        </div>
      )}
    </article>
  );
}

type Filter = "all" | "available" | "default";

/** For display only: show newlines inside JSON strings as real line breaks (Copy keeps valid JSON). */
function readableJson(text: string): string {
  return text.replace(/\\n/g, "\n").replace(/\\t/g, "  ");
}

export function ToolsPage() {
  useDocumentTitle("Tools");
  const toast = useToast();
  const { config, refreshConfig } = useAppData();
  const tools = useApi(() => api.tools(), []);
  const settings = useApi(() => api.admin.settings(), []);
  const examples = useApi(() => api.examples(), []);
  const [saving, setSaving] = useState(false);
  const [query, setQuery] = useState("");
  const [filter, setFilter] = useState<Filter>("all");

  const defaults = new Set(settings.data?.default_tools ?? tools.data?.filter((t) => t.enabled_by_default).map((t) => t.name) ?? []);

  const toggleDefault = async (name: string, on: boolean) => {
    if (!settings.data) return;
    const current = settings.data.default_tools;
    const next = on ? [...current, name] : current.filter((t) => t !== name);
    if (next.length === 0) {
      toast.error("Keep at least one default tool");
      return;
    }
    setSaving(true);
    settings.setData({ ...settings.data, default_tools: next });
    try {
      const updated: AdminSettings = await api.admin.updateSettings({ default_tools: next });
      settings.setData(updated);
      void refreshConfig();
      toast.success(on ? `${toolLabel(name)} is on by default` : `${toolLabel(name)} is off by default`);
    } catch (err) {
      settings.setData({ ...settings.data, default_tools: current });
      toast.error("Could not update the default tools", err);
    } finally {
      setSaving(false);
    }
  };

  const list = (tools.data ?? []).filter((t) => {
    if (filter === "available" && !t.available) return false;
    if (filter === "default" && !defaults.has(t.name)) return false;
    const q = query.trim().toLowerCase();
    return !q || t.name.toLowerCase().includes(q) || t.description.toLowerCase().includes(q);
  });
  const availableCount = (tools.data ?? []).filter((t) => t.available).length;

  return (
    <div className="page">
      <PageHeader
        title="Tools"
        description="The tool cards the planner and executor can use. Tools switched on as Default are pre-selected for new runs in the user app and here."
      />
      <div className="filter-bar">
        <div className="search-input">
          <Search size={15} className="faint" aria-hidden />
          <input className="input" type="search" value={query} onChange={(e) => setQuery(e.target.value)} placeholder="Search tools…" aria-label="Search tools" />
        </div>
        <Segmented
          label="Filter tools"
          value={filter}
          onChange={setFilter}
          options={[
            { value: "all", label: "All" },
            { value: "available", label: "Available" },
            { value: "default", label: "Default on" },
          ]}
        />
        {tools.data && (
          <span className="muted small tabular">
            {tools.data.length} tools · {availableCount} available · {defaults.size} on by default
          </span>
        )}
      </div>
      <ErrorAlert error={tools.error || settings.error} onRetry={() => { void tools.reload(); void settings.reload(); }} title="Could not load the tools" />
      <div className="stack">
        {tools.loading && !tools.data ? (
          Array.from({ length: 5 }, (_, i) => <SkeletonCard key={i} height={84} />)
        ) : list.length === 0 ? (
          <div className="card">
            <EmptyState title="No tools match" compact>
              Try another search or filter.
            </EmptyState>
          </div>
        ) : (
          list.map((tool) => (
            <ToolItem
              key={tool.name}
              tool={tool}
              isDefault={defaults.has(tool.name)}
              onToggleDefault={(on) => toggleDefault(tool.name, on)}
              saving={saving || !settings.data}
              examples={examples.data ?? []}
              models={config?.models ?? [settings.data?.default_model ?? "gpt-4o"]}
              defaultModel={config?.default_model ?? "gpt-4o"}
            />
          ))
        )}
      </div>
    </div>
  );
}
