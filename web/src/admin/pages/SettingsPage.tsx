import { useEffect, useId, useMemo, useState, type FormEvent, type ReactNode } from "react";
import { Link, useLocation } from "react-router-dom";
import { Download, Globe, LoaderCircle, Lock, Plus, RotateCcw, Save, ShieldCheck, Trash2, TriangleAlert, X } from "lucide-react";
import { api } from "@shared/api";
import type { AdminSettings, AdminSettingsPatch, KeyTestResult, UserAccess } from "@shared/types";
import { Modal } from "../components/Modal";
import { ErrorAlert, Field, PageHeader, PasswordInput, SkeletonCard, Toggle } from "../components/ui";
import { useAppData } from "../lib/appdata";
import { useAuth } from "../lib/auth";
import { errorMessage } from "../lib/errors";
import { useApi, useBeforeUnload, useDocumentTitle } from "../lib/hooks";
import { SUGGESTED_MODELS } from "../lib/models";
import { useToast } from "../lib/toast";
import { StrengthMeter } from "./AuthPages";

interface PriceRow {
  id: number;
  model: string;
  input: string;
  output: string;
}

interface Draft {
  app_name: string;
  default_model: string;
  allowed_models: string[];
  max_steps_default: string;
  max_steps_cap: string;
  max_time_default: string;
  max_time_cap: string;
  tool_timeout: string;
  max_concurrent_runs: string;
  share_verifier_feedback: boolean;
  user_access: UserAccess;
  pricing: PriceRow[];
}

let rowId = 1;

function toDraft(s: AdminSettings): Draft {
  return {
    app_name: s.app_name,
    default_model: s.default_model,
    allowed_models: [...s.allowed_models],
    max_steps_default: String(s.max_steps_default),
    max_steps_cap: String(s.max_steps_cap),
    max_time_default: String(s.max_time_default),
    max_time_cap: String(s.max_time_cap),
    tool_timeout: String(s.tool_timeout),
    max_concurrent_runs: String(s.max_concurrent_runs),
    share_verifier_feedback: s.share_verifier_feedback,
    user_access: s.user_access,
    pricing: Object.entries(s.pricing).map(([model, p]) => ({
      id: rowId++,
      model,
      input: String(p.input_per_million),
      output: String(p.output_per_million),
    })),
  };
}

function pricingRecord(rows: PriceRow[]): AdminSettings["pricing"] {
  const out: AdminSettings["pricing"] = {};
  for (const r of rows) {
    if (!r.model.trim()) continue;
    out[r.model.trim()] = { input_per_million: Number(r.input), output_per_million: Number(r.output) };
  }
  return out;
}

function sortedJson(record: Record<string, unknown>): string {
  return JSON.stringify(Object.keys(record).sort().map((k) => [k, record[k]]));
}

const NUMBER_FIELDS = [
  { key: "max_steps_default", label: "Default max steps", min: 1, maxKey: "max_steps_cap", hint: "Paper: 10" },
  { key: "max_steps_cap", label: "Max steps cap", min: 1, max: 50, hint: "Highest value a run may ask for (1–50)" },
  { key: "max_time_default", label: "Default max time (s)", min: 10, maxKey: "max_time_cap", hint: "Paper: 300 s" },
  { key: "max_time_cap", label: "Max time cap (s)", min: 10, max: 3600, hint: "10–3600 s" },
  { key: "tool_timeout", label: "Tool timeout (s)", min: 5, max: 600, hint: "Per tool call, 5–600 s" },
  { key: "max_concurrent_runs", label: "Max concurrent runs", min: 1, max: 16, hint: "Extra runs wait as queued (1–16)" },
] as const;

type NumberKey = (typeof NUMBER_FIELDS)[number]["key"];

function validate(d: Draft, accessCode: string, original: AdminSettings): Record<string, string> {
  const errors: Record<string, string> = {};
  if (!d.app_name.trim()) errors.app_name = "Enter a name.";
  if (d.allowed_models.length === 0) errors.allowed_models = "Allow at least one model.";
  if (!d.allowed_models.includes(d.default_model)) errors.default_model = "The default model must be one of the allowed models.";
  const num = (k: NumberKey) => Number(d[k]);
  for (const f of NUMBER_FIELDS) {
    const v = num(f.key);
    const max = "maxKey" in f ? num(f.maxKey as NumberKey) : f.max;
    if (d[f.key].trim() === "" || !Number.isFinite(v) || !Number.isInteger(v)) errors[f.key] = "Enter a whole number.";
    else if (v < f.min || v > max) errors[f.key] = `Must be between ${f.min} and ${max}.`;
  }
  if (d.user_access === "code") {
    if (!original.access_code_set && !accessCode) errors.access_code = "Set an access code to require one.";
  }
  if (accessCode && accessCode.length < 4) errors.access_code = "Use at least 4 characters.";
  const seen = new Set<string>();
  d.pricing.forEach((r) => {
    const name = r.model.trim();
    if (!name) errors[`price-${r.id}`] = "Enter a model name.";
    else if (seen.has(name)) errors[`price-${r.id}`] = "This model is listed twice.";
    seen.add(name);
    if (r.input === "" || Number(r.input) < 0 || !Number.isFinite(Number(r.input))) errors[`price-${r.id}`] = "Prices must be 0 or more.";
    if (r.output === "" || Number(r.output) < 0 || !Number.isFinite(Number(r.output))) errors[`price-${r.id}`] = "Prices must be 0 or more.";
  });
  return errors;
}

function buildPatch(d: Draft, s: AdminSettings, accessCode: string): AdminSettingsPatch {
  const patch: AdminSettingsPatch = {};
  if (d.app_name.trim() !== s.app_name) patch.app_name = d.app_name.trim();
  if (d.default_model !== s.default_model) patch.default_model = d.default_model;
  if (JSON.stringify(d.allowed_models) !== JSON.stringify(s.allowed_models)) patch.allowed_models = d.allowed_models;
  for (const f of NUMBER_FIELDS) {
    const v = Number(d[f.key]);
    if (v !== s[f.key]) (patch as Record<string, number>)[f.key] = v;
  }
  if (d.share_verifier_feedback !== s.share_verifier_feedback) patch.share_verifier_feedback = d.share_verifier_feedback;
  if (d.user_access !== s.user_access) patch.user_access = d.user_access;
  const pricing = pricingRecord(d.pricing);
  if (sortedJson(pricing) !== sortedJson(s.pricing)) patch.pricing = pricing;
  if (accessCode) patch.access_code = accessCode;
  return patch;
}

function Section({ id, title, description, children }: { id: string; title: string; description?: ReactNode; children: ReactNode }) {
  return (
    <section className="card settings-section" id={id} aria-labelledby={`${id}-title`}>
      <div className="settings-section-head">
        <h2 id={`${id}-title`}>{title}</h2>
        {description && <p className="muted small">{description}</p>}
      </div>
      <div className="settings-section-body">{children}</div>
    </section>
  );
}

function ImportModelsModal({ open, onClose, allowed, onAdd }: { open: boolean; onClose: () => void; allowed: string[]; onAdd: (models: string[]) => void }) {
  const [result, setResult] = useState<KeyTestResult | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [picked, setPicked] = useState<Set<string>>(new Set());
  const [filter, setFilter] = useState("");

  useEffect(() => {
    if (!open) return;
    setResult(null);
    setError(null);
    setFilter("");
    api.admin
      .testOpenAIKey()
      .then((r) => {
        if (!r.ok) setError(r.message);
        setResult(r);
        setPicked(new Set(r.models.filter((m) => SUGGESTED_MODELS.includes(m) && !allowed.includes(m))));
      })
      .catch((err) => setError(errorMessage(err)));
  }, [open, allowed]);

  const models = (result?.models ?? []).filter((m) => m.toLowerCase().includes(filter.toLowerCase()));
  const toggle = (m: string) =>
    setPicked((prev) => {
      const next = new Set(prev);
      if (next.has(m)) next.delete(m);
      else next.add(m);
      return next;
    });

  return (
    <Modal
      open={open}
      onClose={onClose}
      title="Import models from OpenAI"
      size="md"
      footer={
        <>
          <button className="btn" onClick={onClose}>
            Cancel
          </button>
          <button
            className="btn btn-primary"
            disabled={picked.size === 0}
            onClick={() => {
              onAdd([...picked]);
              onClose();
            }}
          >
            Add {picked.size || ""} model{picked.size === 1 ? "" : "s"}
          </button>
        </>
      }
    >
      {!result && !error ? (
        <div className="row muted">
          <LoaderCircle size={15} className="spin" /> Asking OpenAI which models your key can use…
        </div>
      ) : error && !result?.models.length ? (
        <div className="alert alert-danger">
          <TriangleAlert size={16} className="shrink-0" aria-hidden /> {error}
        </div>
      ) : (
        <div className="stack">
          <p className="muted small">
            Chat models your key can use. Suggested models are pre-selected. Models that are already allowed are marked.
          </p>
          <input className="input" placeholder="Filter…" value={filter} onChange={(e) => setFilter(e.target.value)} aria-label="Filter models" />
          <div className="import-list">
            {models.map((m) => {
              const already = allowed.includes(m);
              return (
                <label key={m} className={already ? "import-item import-item-done" : "import-item"}>
                  <input type="checkbox" checked={already || picked.has(m)} disabled={already} onChange={() => toggle(m)} />
                  <span className="mono">{m}</span>
                  {already && <span className="badge">allowed</span>}
                  {!already && SUGGESTED_MODELS.includes(m) && <span className="badge badge-accent">suggested</span>}
                </label>
              );
            })}
          </div>
        </div>
      )}
    </Modal>
  );
}

function PasswordSection() {
  const toast = useToast();
  const { replaceToken } = useAuth();
  const [current, setCurrent] = useState("");
  const [next, setNext] = useState("");
  const [confirmPw, setConfirmPw] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const ids = { cur: useId(), next: useId(), conf: useId() };
  const mismatch = confirmPw.length > 0 && confirmPw !== next;

  const submit = async (event: FormEvent) => {
    event.preventDefault();
    if (next.length < 8 || next !== confirmPw) return;
    setBusy(true);
    setError(null);
    try {
      const token = await api.admin.changePassword(current, next);
      replaceToken(token);
      setCurrent("");
      setNext("");
      setConfirmPw("");
      toast.success("Password changed", "Other admin sessions have been signed out.");
    } catch (err) {
      setError(errorMessage(err));
    } finally {
      setBusy(false);
    }
  };

  return (
    <form onSubmit={submit} className="password-form">
      <Field label="Current password" htmlFor={ids.cur}>
        <PasswordInput id={ids.cur} value={current} onChange={setCurrent} autoComplete="current-password" />
      </Field>
      <div className="grid grid-2-even">
        <Field label="New password" htmlFor={ids.next}>
          <PasswordInput id={ids.next} value={next} onChange={setNext} autoComplete="new-password" />
          <StrengthMeter password={next} />
        </Field>
        <Field label="Confirm new password" htmlFor={ids.conf} error={mismatch ? "The passwords do not match." : undefined}>
          <PasswordInput id={ids.conf} value={confirmPw} onChange={setConfirmPw} autoComplete="new-password" invalid={mismatch} />
        </Field>
      </div>
      {error && (
        <div className="alert alert-danger" role="alert">
          <TriangleAlert size={16} className="shrink-0" aria-hidden /> {error}
        </div>
      )}
      <div className="form-actions">
        <span className="faint small">You stay signed in here; other admin sessions are signed out.</span>
        <span className="spacer" />
        <button type="submit" className="btn" disabled={busy || !current || next.length < 8 || next !== confirmPw}>
          {busy ? <LoaderCircle size={14} className="spin" /> : <ShieldCheck size={14} />} Change password
        </button>
      </div>
    </form>
  );
}

const NAV = [
  { id: "general", label: "General" },
  { id: "models", label: "Models" },
  { id: "limits", label: "Limits" },
  { id: "behaviour", label: "Behaviour" },
  { id: "access", label: "User access" },
  { id: "pricing", label: "Pricing" },
  { id: "security", label: "Security" },
];

export function SettingsPage() {
  useDocumentTitle("Settings");
  const toast = useToast();
  const location = useLocation();
  const { status } = useAuth();
  const { refreshConfig } = useAppData();
  const settings = useApi(() => api.admin.settings(), []);
  const [draft, setDraft] = useState<Draft | null>(null);
  const [accessCode, setAccessCode] = useState("");
  const [newModel, setNewModel] = useState("");
  const [saving, setSaving] = useState(false);
  const [serverError, setServerError] = useState<string | null>(null);
  const [showErrors, setShowErrors] = useState(false);
  const [importOpen, setImportOpen] = useState(false);
  const ids = { name: useId(), model: useId(), add: useId(), code: useId() };

  useEffect(() => {
    if (settings.data && !draft) setDraft(toDraft(settings.data));
  }, [settings.data, draft]);

  useEffect(() => {
    if (!draft || !location.hash) return;
    document.getElementById(location.hash.slice(1))?.scrollIntoView({ block: "start" });
    // only once the form has rendered
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [!!draft]);

  const original = settings.data;
  const patch = useMemo(() => (draft && original ? buildPatch(draft, original, accessCode) : {}), [draft, original, accessCode]);
  const errors = useMemo(() => (draft && original ? validate(draft, accessCode, original) : {}), [draft, original, accessCode]);
  const changes = Object.keys(patch).length;
  const dirty = changes > 0;
  useBeforeUnload(dirty);

  if (!draft || !original) {
    return (
      <div className="page">
        <PageHeader title="Settings" />
        <ErrorAlert error={settings.error} onRetry={() => settings.reload()} title="Could not load the settings" />
        {!settings.error && (
          <div className="stack-lg">
            <SkeletonCard height={160} />
            <SkeletonCard height={220} />
          </div>
        )}
      </div>
    );
  }

  const set = <K extends keyof Draft>(key: K, value: Draft[K]) => {
    setDraft((d) => (d ? { ...d, [key]: value } : d));
    setServerError(null);
  };
  const err = (key: string) => (showErrors || key.startsWith("price") ? errors[key] : undefined);

  const addModels = (models: string[]) => {
    const add = models.map((m) => m.trim()).filter((m) => m && !draft.allowed_models.includes(m));
    if (add.length) set("allowed_models", [...draft.allowed_models, ...add]);
  };

  const save = async () => {
    setShowErrors(true);
    if (Object.keys(errors).length > 0) {
      toast.error("Fix the highlighted fields first");
      return;
    }
    setSaving(true);
    setServerError(null);
    try {
      const updated = await api.admin.updateSettings(patch);
      settings.setData(updated);
      setDraft(toDraft(updated));
      setAccessCode("");
      setShowErrors(false);
      void refreshConfig();
      toast.success("Settings saved", `${changes} change${changes === 1 ? "" : "s"} applied.`);
    } catch (e) {
      setServerError(errorMessage(e));
      toast.error("The server rejected the settings", e);
    } finally {
      setSaving(false);
    }
  };

  const discard = () => {
    setDraft(toDraft(original));
    setAccessCode("");
    setServerError(null);
    setShowErrors(false);
  };

  return (
    <div className="page">
      <PageHeader title="Settings" description="Server-wide defaults for runs, the user app and cost estimates." />
      <div className="settings-layout">
        <nav className="settings-nav" aria-label="Settings sections">
          {NAV.map((n) => (
            <a key={n.id} href={`#${n.id}`} onClick={(e) => { e.preventDefault(); document.getElementById(n.id)?.scrollIntoView({ behavior: "smooth", block: "start" }); history.replaceState(null, "", `#${n.id}`); }}>
              {n.label}
            </a>
          ))}
        </nav>

        <div className="settings-main">
          <Section id="general" title="General">
            <Field label="App name" htmlFor={ids.name} hint="Shown in the user app's header and the browser tab." error={err("app_name")}>
              <input id={ids.name} className="input input-md" value={draft.app_name} onChange={(e) => set("app_name", e.target.value)} />
            </Field>
          </Section>

          <Section
            id="models"
            title="Models"
            description={
              <>
                Users can pick any allowed model. The default is preselected in the user app and here. Default tools are set on the{" "}
                <Link to="/tools">Tools</Link> page.
              </>
            }
          >
            <Field label="Default model" htmlFor={ids.model} error={err("default_model")}>
              <select id={ids.model} className="select input-md" value={draft.default_model} onChange={(e) => set("default_model", e.target.value)}>
                {!draft.allowed_models.includes(draft.default_model) && <option value={draft.default_model}>{draft.default_model} (not allowed)</option>}
                {draft.allowed_models.map((m) => (
                  <option key={m} value={m}>
                    {m}
                  </option>
                ))}
              </select>
            </Field>
            <Field
              label="Allowed models"
              error={err("allowed_models")}
              aside={
                <button type="button" className="btn btn-ghost btn-xs" onClick={() => setImportOpen(true)}>
                  <Download size={12} /> Import from OpenAI
                </button>
              }
            >
              <div className="tag-list">
                {draft.allowed_models.map((m) => (
                  <span key={m} className={m === draft.default_model ? "tag tag-accent" : "tag"}>
                    <span className="mono">{m}</span>
                    {m === draft.default_model && <span className="tag-note">default</span>}
                    <button
                      type="button"
                      className="tag-remove"
                      onClick={() => set("allowed_models", draft.allowed_models.filter((x) => x !== m))}
                      aria-label={`Remove ${m}`}
                      disabled={m === draft.default_model}
                      title={m === draft.default_model ? "Pick another default model first" : `Remove ${m}`}
                    >
                      <X size={12} />
                    </button>
                  </span>
                ))}
              </div>
              <form
                className="inline-add"
                onSubmit={(e) => {
                  e.preventDefault();
                  addModels([newModel]);
                  setNewModel("");
                }}
              >
                <input
                  id={ids.add}
                  className="input mono"
                  placeholder="Add a model id, e.g. gpt-4.1-mini"
                  value={newModel}
                  onChange={(e) => setNewModel(e.target.value)}
                  aria-label="Model id to allow"
                  list="suggested-models"
                />
                <datalist id="suggested-models">
                  {SUGGESTED_MODELS.filter((m) => !draft.allowed_models.includes(m)).map((m) => (
                    <option key={m} value={m} />
                  ))}
                </datalist>
                <button type="submit" className="btn" disabled={!newModel.trim()}>
                  <Plus size={14} /> Add
                </button>
              </form>
            </Field>
          </Section>

          <Section id="limits" title="Limits" description="Budgets for each run. Requests above a cap are clamped to it.">
            <div className="grid grid-3-even">
              {NUMBER_FIELDS.map((f) => (
                <Field key={f.key} label={f.label} hint={f.hint} error={err(f.key)} htmlFor={`num-${f.key}`}>
                  <input
                    id={`num-${f.key}`}
                    type="number"
                    className={err(f.key) ? "input input-invalid" : "input"}
                    value={draft[f.key]}
                    onChange={(e) => set(f.key, e.target.value)}
                    min={f.min}
                  />
                </Field>
              ))}
            </div>
          </Section>

          <Section id="behaviour" title="Behaviour">
            <Toggle
              checked={draft.share_verifier_feedback}
              onChange={(v) => set("share_verifier_feedback", v)}
              label="Share verifier feedback by default"
              description="When the Context Verifier says CONTINUE, pass its reasoning to the Action Predictor for the next step. This is an extension: the paper keeps it off. Users can still change it per run."
            />
          </Section>

          <Section
            id="access"
            title="User access"
            description="Who can use the user app at /. The admin console always needs the admin password."
          >
            <div className="access-options" role="radiogroup" aria-label="User access">
              <button
                type="button"
                role="radio"
                aria-checked={draft.user_access === "open"}
                className={draft.user_access === "open" ? "access-option active" : "access-option"}
                onClick={() => set("user_access", "open")}
              >
                <Globe size={18} aria-hidden />
                <span>
                  <strong>Open</strong>
                  <span className="muted small">Anyone who can reach the server can start runs. Fine when the server only listens on localhost.</span>
                </span>
              </button>
              <button
                type="button"
                role="radio"
                aria-checked={draft.user_access === "code"}
                className={draft.user_access === "code" ? "access-option active" : "access-option"}
                onClick={() => set("user_access", "code")}
              >
                <Lock size={18} aria-hidden />
                <span>
                  <strong>Access code</strong>
                  <span className="muted small">Users enter a shared code once per device. Use this when others can reach the server.</span>
                </span>
              </button>
            </div>
            <Field
              label={original.access_code_set ? "Change access code" : "Access code"}
              htmlFor={ids.code}
              error={showErrors || accessCode ? errors.access_code : undefined}
              hint={
                original.access_code_set
                  ? "A code is set. Leave empty to keep it; a new code signs out existing users."
                  : "At least 4 characters. Share it with the people who should use the app."
              }
              aside={original.access_code_set ? <span className="badge badge-success">code set</span> : <span className="badge">no code set</span>}
            >
              <div className="input-md">
                <PasswordInput id={ids.code} value={accessCode} onChange={(v) => { setAccessCode(v); setServerError(null); }} placeholder={original.access_code_set ? "••••••" : "New access code"} autoComplete="new-password" />
              </div>
            </Field>
          </Section>

          <Section
            id="pricing"
            title="Pricing"
            description="USD per 1M tokens, used for the cost estimates on the dashboard, runs and jobs. These are estimates: check OpenAI's pricing page and your bill."
          >
            <div className="table-wrap">
              <table className="table table-compact pricing-table">
                <thead>
                  <tr>
                    <th>Model</th>
                    <th className="num">Input $ / 1M</th>
                    <th className="num">Output $ / 1M</th>
                    <th aria-label="Remove" />
                  </tr>
                </thead>
                <tbody>
                  {draft.pricing.map((row) => (
                    <tr key={row.id} className={errors[`price-${row.id}`] ? "row-invalid" : undefined}>
                      <td>
                        <input
                          className="input input-sm mono"
                          value={row.model}
                          onChange={(e) => set("pricing", draft.pricing.map((r) => (r.id === row.id ? { ...r, model: e.target.value } : r)))}
                          aria-label="Model"
                          placeholder="model id"
                        />
                        {errors[`price-${row.id}`] && <div className="field-error">{errors[`price-${row.id}`]}</div>}
                      </td>
                      <td className="num">
                        <input
                          className="input input-sm num-input"
                          type="number"
                          min={0}
                          step="0.01"
                          value={row.input}
                          onChange={(e) => set("pricing", draft.pricing.map((r) => (r.id === row.id ? { ...r, input: e.target.value } : r)))}
                          aria-label={`Input price for ${row.model || "model"}`}
                        />
                      </td>
                      <td className="num">
                        <input
                          className="input input-sm num-input"
                          type="number"
                          min={0}
                          step="0.01"
                          value={row.output}
                          onChange={(e) => set("pricing", draft.pricing.map((r) => (r.id === row.id ? { ...r, output: e.target.value } : r)))}
                          aria-label={`Output price for ${row.model || "model"}`}
                        />
                      </td>
                      <td className="num">
                        <button
                          type="button"
                          className="btn btn-ghost btn-icon btn-sm"
                          onClick={() => set("pricing", draft.pricing.filter((r) => r.id !== row.id))}
                          aria-label={`Remove ${row.model || "row"}`}
                        >
                          <Trash2 size={14} />
                        </button>
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
            <div className="row-wrap">
              <button type="button" className="btn btn-sm" onClick={() => set("pricing", [...draft.pricing, { id: rowId++, model: "", input: "0", output: "0" }])}>
                <Plus size={13} /> Add row
              </button>
              {draft.allowed_models.some((m) => !draft.pricing.some((r) => r.model.trim() === m)) && (
                <button
                  type="button"
                  className="btn btn-sm btn-ghost"
                  onClick={() =>
                    set("pricing", [
                      ...draft.pricing,
                      ...draft.allowed_models
                        .filter((m) => !draft.pricing.some((r) => r.model.trim() === m))
                        .map((m) => ({ id: rowId++, model: m, input: "0", output: "0" })),
                    ])
                  }
                >
                  Add rows for allowed models without a price
                </button>
              )}
            </div>
          </Section>

          <Section id="security" title="Security" description="The admin password protects this console.">
            {status?.password_from_env ? (
              <div className="alert alert-info">
                <Lock size={16} className="shrink-0" aria-hidden />
                <div>
                  The admin password comes from the <code>TOOLER_ADMIN_PASSWORD</code> environment variable. Change it there and restart
                  the server.
                </div>
              </div>
            ) : (
              <PasswordSection />
            )}
          </Section>
        </div>
      </div>

      <div className={dirty ? "save-bar visible" : "save-bar"} role="region" aria-label="Unsaved changes" aria-hidden={!dirty}>
        <div className="save-bar-inner">
          <span className="save-bar-dot" aria-hidden />
          <div className="save-bar-text">
            <strong>Unsaved changes</strong>
            <span className="muted small">
              {changes} field{changes === 1 ? "" : "s"} changed
              {Object.keys(patch).length > 0 && `: ${Object.keys(patch).map((k) => k.replace(/_/g, " ")).join(", ")}`}
            </span>
            {serverError && <span className="text-danger small">{serverError}</span>}
          </div>
          <span className="spacer" />
          <button className="btn" onClick={discard} disabled={saving} tabIndex={dirty ? 0 : -1}>
            <RotateCcw size={14} /> Discard
          </button>
          <button className="btn btn-primary" onClick={save} disabled={saving} tabIndex={dirty ? 0 : -1}>
            {saving ? <LoaderCircle size={14} className="spin" /> : <Save size={14} />} Save changes
          </button>
        </div>
      </div>

      <ImportModelsModal open={importOpen} onClose={() => setImportOpen(false)} allowed={draft.allowed_models} onAdd={addModels} />
    </div>
  );
}
