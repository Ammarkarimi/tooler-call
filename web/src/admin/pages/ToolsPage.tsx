import { useId, useMemo, useState } from "react";
import { Ban, ChevronDown, ChevronRight, CircleCheck, CircleX, FlaskConical, Image as ImageIcon, LoaderCircle, Play, Search, ShieldAlert, ShieldCheck, Sparkles, TriangleAlert } from "lucide-react";
import { api, withToken } from "@shared/api";
import { formatDuration, prettyJson } from "@shared/format";
import type { AdminSettings, AdminSettingsPatch, Example, PythonRunner, ToolCard, ToolRunResult } from "@shared/types";
import {
  COLLAPSE_THRESHOLD,
  categoryCounts,
  categoryIcon,
  categorySlug,
  groupToolsByCategory,
  toolCategory,
  toolMatchesQuery,
  useCategorySections,
} from "@shared/toolCategories";
import { ImagePicker, type PickedImage } from "../components/ImagePicker";
import { toolLabel } from "../components/ToolPicker";
import { CopyButton, EmptyState, ErrorAlert, PageHeader, Segmented, SkeletonCard, Toggle } from "../components/ui";
import { useAppData } from "../lib/appdata";
import { useConfirm } from "../lib/confirm";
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
  // Try it calls the admin endpoint, which also accepts tools turned off for runs.
  const canTry = tool.available || tool.disabled_by_admin;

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
        <button className="btn btn-primary" onClick={run} disabled={running || !parsed.ok || !canTry}>
          {running ? <LoaderCircle size={15} className="spin" /> : <Play size={14} />} Run tool
        </button>
        {!canTry && <span className="small text-warning">Unavailable: {tool.unavailable_reason}</span>}
        {needsImage && canTry && <span className="small faint">Pick an image first (this tool reads one).</span>}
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
  allowed,
  onToggleAllowed,
  saving,
  examples,
  models,
  defaultModel,
  pythonRunner,
}: {
  tool: ToolCard;
  isDefault: boolean;
  onToggleDefault: (on: boolean) => void;
  allowed: boolean;
  onToggleAllowed: (on: boolean) => void;
  saving: boolean;
  examples: Example[];
  models: string[];
  defaultModel: string;
  pythonRunner: PythonRunner;
}) {
  const [open, setOpen] = useState(false);
  const meta = Object.entries(tool.user_metadata ?? {});
  // "Turned off by the admin" is a setting, not a load failure: such a tool can be switched back on.
  const broken = !tool.available && !tool.disabled_by_admin;
  const usableInRuns = allowed && !broken;
  const CategoryIcon = categoryIcon(toolCategory(tool));
  return (
    <article className={open ? "card tool-card open" : "card tool-card"}>
      <div className="tool-card-head">
        <button className="tool-card-toggle" onClick={() => setOpen((o) => !o)} aria-expanded={open} aria-controls={`tool-${tool.name}`}>
          <span className={usableInRuns ? "tool-icon" : "tool-icon tool-icon-off"} aria-hidden title={toolCategory(tool)}>
            <CategoryIcon size={16} />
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
          {broken ? (
            <span className="badge badge-warning" title={tool.unavailable_reason ?? undefined}>
              Unavailable
            </span>
          ) : allowed ? (
            <span className="badge badge-success">Available</span>
          ) : (
            <span className="badge" title="Turned off for runs by the admin">
              <Ban size={11} /> Off in runs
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
        <div className="tool-card-switches">
          <Toggle checked={usableInRuns} onChange={onToggleAllowed} disabled={saving || broken} label="Allowed in runs" />
          <Toggle
            checked={isDefault && usableInRuns}
            onChange={onToggleDefault}
            disabled={saving || (!usableInRuns && !isDefault)}
            label="On by default"
          />
        </div>
        <button className="btn btn-ghost btn-icon btn-sm" onClick={() => setOpen((o) => !o)} aria-label={open ? "Collapse" : "Expand"}>
          <ChevronDown size={16} className={open ? "rot-180" : undefined} />
        </button>
      </div>
      {broken ? (
        <div className="tool-card-warning">
          <TriangleAlert size={14} aria-hidden /> {tool.unavailable_reason ?? "This tool cannot load on this server."}
        </div>
      ) : tool.name === PYTHON_TOOL && pythonRunner === "local" ? (
        <div className={allowed ? "tool-card-warning tool-card-danger" : "tool-card-warning"}>
          <ShieldAlert size={14} aria-hidden className="shrink-0" /> {PYTHON_WARNING}
        </div>
      ) : tool.name === PYTHON_TOOL && allowed ? (
        <div className="tool-card-note">
          <ShieldCheck size={13} aria-hidden className="shrink-0" /> {PYTHON_SANDBOX_NOTE}
        </div>
      ) : (
        !allowed && (
          <div className="tool-card-note">
            <Ban size={13} aria-hidden className="shrink-0" /> Turned off for runs. You can still try it here and use it in benchmark jobs.
          </div>
        )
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

const PYTHON_TOOL = "Python_Code_Generator_Tool";
const PYTHON_WARNING =
  "Runs code written by the model on this server. It can read files the server can read, including your stored keys. Turn on only if you trust everyone who can use the app.";
const PYTHON_SANDBOX_NOTE =
  "Runs model-written code in OpenAI's isolated code interpreter: no internet and no access to this server or its keys. Each run that uses it starts one sandbox session (about $0.03 on your OpenAI bill).";

/** For display only: show newlines inside JSON strings as real line breaks (Copy keeps valid JSON). */
function readableJson(text: string): string {
  return text.replace(/\\n/g, "\n").replace(/\\t/g, "  ");
}

export function ToolsPage() {
  useDocumentTitle("Tools");
  const toast = useToast();
  const confirm = useConfirm();
  const { config, refreshConfig } = useAppData();
  const pythonRunner: PythonRunner = config?.python_runner ?? "local";
  const tools = useApi(() => api.tools(), []);
  const settings = useApi(() => api.admin.settings(), []);
  const examples = useApi(() => api.examples(), []);
  const [saving, setSaving] = useState(false);
  const [query, setQuery] = useState("");
  const [filter, setFilter] = useState<Filter>("all");
  const [category, setCategory] = useState("");
  const categoryId = useId();
  const sections = useCategorySections((tools.data?.length ?? 0) <= COLLAPSE_THRESHOLD);

  const defaults = new Set(settings.data?.default_tools ?? tools.data?.filter((t) => t.enabled_by_default).map((t) => t.name) ?? []);

  const disabled = new Set(settings.data?.disabled_tools ?? tools.data?.filter((t) => t.disabled_by_admin).map((t) => t.name) ?? []);

  const toggleAllowed = async (name: string, allowed: boolean) => {
    if (!settings.data) return;
    if (
      allowed &&
      name === PYTHON_TOOL &&
      pythonRunner === "local" &&
      !(await confirm({ title: "Allow the Python tool in runs?", message: PYTHON_WARNING, confirmLabel: "Allow in runs", danger: true }))
    ) {
      return;
    }
    const prev = settings.data;
    const patch: AdminSettingsPatch = {
      disabled_tools: allowed ? prev.disabled_tools.filter((t) => t !== name) : [...prev.disabled_tools, name],
    };
    // A tool runs can't use is no useful default.
    if (!allowed && prev.default_tools.includes(name) && prev.default_tools.length > 1) {
      patch.default_tools = prev.default_tools.filter((t) => t !== name);
    }
    setSaving(true);
    settings.setData({ ...prev, ...patch });
    try {
      const updated: AdminSettings = await api.admin.updateSettings(patch);
      settings.setData(updated);
      void tools.reload(true);
      void refreshConfig();
      toast.success(allowed ? `${toolLabel(name)} is allowed in runs` : `${toolLabel(name)} is turned off for runs`);
    } catch (err) {
      settings.setData(prev);
      toast.error("Could not update the tool", err);
    } finally {
      setSaving(false);
    }
  };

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

  const inRuns = (t: ToolCard) => !disabled.has(t.name) && (t.available || t.disabled_by_admin);
  const list = (tools.data ?? []).filter((t) => {
    if (filter === "available" && !inRuns(t)) return false;
    if (filter === "default" && !defaults.has(t.name)) return false;
    if (category && toolCategory(t) !== category) return false;
    return toolMatchesQuery(t, query);
  });
  const groups = groupToolsByCategory(list);
  const categories = useMemo(() => categoryCounts(tools.data ?? []), [tools.data]);
  // A search, a filter or a single category opens every matching section.
  const narrowed = !!query.trim() || filter !== "all" || !!category;
  const isOpen = (c: string) => narrowed || groups.length === 1 || sections.isOpen(c);
  const allOpen = groups.every((g) => sections.isOpen(g.category));
  const availableCount = (tools.data ?? []).filter(inRuns).length;

  return (
    <div className="page">
      <PageHeader
        title="Tools"
        description="The tool cards the planner and executor can use. Allowed in runs controls what any run may use; tools on by default are pre-selected for new runs in the user app and here."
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
            { value: "available", label: "Allowed in runs" },
            { value: "default", label: "Default on" },
          ]}
        />
        {categories.length > 1 && (
          <>
            <label htmlFor={categoryId} className="sr-only">
              Category
            </label>
            <select id={categoryId} className="select filter-select" value={category} onChange={(e) => setCategory(e.target.value)}>
              <option value="">All categories</option>
              {categories.map((c) => (
                <option key={c.category} value={c.category}>
                  {c.category} ({c.count})
                </option>
              ))}
            </select>
          </>
        )}
        {tools.data && (
          <span className="muted small tabular">
            {tools.data.length} tools · {availableCount} allowed in runs · {defaults.size} on by default
          </span>
        )}
        {!narrowed && groups.length > 1 && (
          <button type="button" className="btn btn-ghost btn-sm" onClick={() => sections.setAll(!allOpen)}>
            {allOpen ? "Collapse all" : "Expand all"}
          </button>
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
          groups.map((group) => {
            const open = isOpen(group.category);
            const slug = `tools-${categorySlug(group.category)}`;
            const Icon = categoryIcon(group.category);
            const allowedHere = group.tools.filter(inRuns).length;
            const defaultHere = group.tools.filter((t) => defaults.has(t.name) && inRuns(t)).length;
            return (
              <section key={group.category} className="tool-group" aria-labelledby={`${slug}-title`}>
                <h2 className="tool-group-title" id={`${slug}-title`}>
                  <button
                    type="button"
                    className="tool-group-toggle"
                    aria-expanded={open}
                    aria-controls={slug}
                    disabled={narrowed || groups.length === 1}
                    onClick={() => sections.toggle(group.category)}
                  >
                    <ChevronRight size={15} aria-hidden className={open ? "tool-group-caret rot-90" : "tool-group-caret"} />
                    <Icon size={15} aria-hidden className="faint" />
                    <span>{group.category}</span>
                    <span className="tool-group-meta muted small tabular">
                      {group.tools.length} tool{group.tools.length === 1 ? "" : "s"} · {allowedHere} allowed · {defaultHere} default
                    </span>
                  </button>
                </h2>
                {open && (
                  <div className="stack" id={slug}>
                    {group.tools.map((tool) => (
                      <ToolItem
                        key={tool.name}
                        tool={tool}
                        isDefault={defaults.has(tool.name)}
                        onToggleDefault={(on) => toggleDefault(tool.name, on)}
                        allowed={!disabled.has(tool.name)}
                        onToggleAllowed={(on) => toggleAllowed(tool.name, on)}
                        saving={saving || !settings.data}
                        examples={examples.data ?? []}
                        models={config?.models ?? [settings.data?.default_model ?? "gpt-4o"]}
                        defaultModel={config?.default_model ?? "gpt-4o"}
                        pythonRunner={pythonRunner}
                      />
                    ))}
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
