import { useId, useState, type FormEvent } from "react";
import {
  CircleCheck,
  CircleX,
  ExternalLink,
  KeyRound,
  LoaderCircle,
  PlugZap,
  ShieldCheck,
  Trash2,
  TriangleAlert,
} from "lucide-react";
import { api } from "@shared/api";
import { formatDateTime, timeAgo } from "@shared/format";
import type { KeyTestResult, SecretStatus } from "@shared/types";
import { ErrorAlert, PageHeader, PasswordInput, SkeletonCard } from "../components/ui";
import { useAppData } from "../lib/appdata";
import { useConfirm } from "../lib/confirm";
import { errorMessage } from "../lib/errors";
import { useApi, useDocumentTitle } from "../lib/hooks";
import { useToast } from "../lib/toast";

const ENV_HINT: Record<string, string> = {
  OPENAI_API_KEY: "OPENAI_API_KEY",
  NCBI_API_KEY: "NCBI_API_KEY",
  GITHUB_TOKEN: "GITHUB_TOKEN",
  STACKEXCHANGE_KEY: "STACKEXCHANGE_KEY",
};

function TestResult({ result }: { result: KeyTestResult }) {
  const [showAll, setShowAll] = useState(false);
  const models = showAll ? result.models : result.models.slice(0, 18);
  return (
    <div className={result.ok ? "test-result test-ok" : "test-result test-fail"} role="status">
      <div className="test-result-head">
        {result.ok ? <CircleCheck size={16} className="text-success" aria-hidden /> : <CircleX size={16} className="text-danger" aria-hidden />}
        <strong>{result.ok ? "The key works" : "The key did not work"}</strong>
        <span className="muted">{result.message}</span>
        <span className="spacer" />
        <span className="faint small tabular">{result.latency_ms.toLocaleString()} ms</span>
      </div>
      {result.ok && result.models.length > 0 && (
        <div className="test-models">
          <div className="faint small">{result.models.length} chat models available to this key</div>
          <div className="chips chips-tight">
            {models.map((m) => (
              <span key={m} className="badge mono">
                {m}
              </span>
            ))}
            {result.models.length > 18 && (
              <button className="btn btn-ghost btn-xs" onClick={() => setShowAll((s) => !s)}>
                {showAll ? "Show fewer" : `+${result.models.length - 18} more`}
              </button>
            )}
          </div>
        </div>
      )}
    </div>
  );
}

function SecretCard({ secret, onChanged }: { secret: SecretStatus; onChanged: (s: SecretStatus) => void }) {
  const toast = useToast();
  const confirm = useConfirm();
  const [editing, setEditing] = useState(!secret.configured);
  const [value, setValue] = useState("");
  const [validate, setValidate] = useState(true);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [testing, setTesting] = useState(false);
  const [test, setTest] = useState<KeyTestResult | null>(null);
  const [removing, setRemoving] = useState(false);
  const inputId = useId();
  const isOpenAI = secret.name === "OPENAI_API_KEY";

  const save = async (event: FormEvent) => {
    event.preventDefault();
    const v = value.trim();
    if (!v) return;
    setSaving(true);
    setError(null);
    try {
      const status = await api.admin.setSecret(secret.name, v, isOpenAI ? validate : false);
      setValue("");
      setEditing(false);
      setTest(null);
      onChanged(status);
      toast.success(`${secret.label} saved`, isOpenAI && validate ? "OpenAI accepted the key." : undefined);
    } catch (err) {
      setError(errorMessage(err));
    } finally {
      setSaving(false);
    }
  };

  const runTest = async () => {
    setTesting(true);
    setTest(null);
    try {
      const result = await api.admin.testOpenAIKey();
      setTest(result);
      // the server records last_test; refresh the card
      const list = await api.admin.secrets();
      const updated = list.find((s) => s.name === secret.name);
      if (updated) onChanged(updated);
    } catch (err) {
      toast.error("Test failed", err);
    } finally {
      setTesting(false);
    }
  };

  const remove = async () => {
    const ok = await confirm({
      title: `Remove the stored ${secret.label}?`,
      message: (
        <>
          <p>
            The value stored in <code>settings.json</code> is deleted. Tooler then falls back to <code>{ENV_HINT[secret.name]}</code> from
            the server environment or <code>.env</code>, if one is set.
          </p>
          {secret.required && <p className="muted">If there is no fallback, nobody can start runs until a new key is added.</p>}
        </>
      ),
      confirmLabel: "Remove key",
      danger: true,
    });
    if (!ok) return;
    setRemoving(true);
    try {
      const status = await api.admin.deleteSecret(secret.name);
      onChanged(status);
      setTest(null);
      setEditing(!status.configured);
      toast.success(
        `${secret.label} removed`,
        status.configured ? "Now using the value from the server environment." : "No fallback value is set in the environment.",
      );
    } catch (err) {
      toast.error("Could not remove the key", err);
    } finally {
      setRemoving(false);
    }
  };

  return (
    <article className="card secret-card" aria-labelledby={`${inputId}-title`}>
      <div className="secret-head">
        <span className={secret.configured ? "secret-icon secret-icon-ok" : "secret-icon"} aria-hidden>
          <KeyRound size={18} />
        </span>
        <div className="secret-title-wrap">
          <h2 id={`${inputId}-title`} className="secret-title">
            {secret.label}
            {secret.required ? <span className="badge badge-accent">Required</span> : <span className="badge">Optional</span>}
          </h2>
          <code className="faint small">{secret.name}</code>
        </div>
        <span className="spacer" />
        {secret.configured ? (
          <span className="badge badge-success">
            <CircleCheck size={12} /> Configured
          </span>
        ) : (
          <span className={secret.required ? "badge badge-warning" : "badge"}>
            {secret.required ? <TriangleAlert size={12} /> : null} Not set
          </span>
        )}
      </div>

      <p className="secret-desc muted">{secret.description}</p>

      <dl className="secret-facts">
        <div>
          <dt>Current value</dt>
          <dd className="mono">{secret.masked ?? <span className="faint">—</span>}</dd>
        </div>
        <div>
          <dt>Source</dt>
          <dd>
            {secret.source === "settings" ? (
              "Stored here"
            ) : secret.source === "environment" ? (
              <span title="Set in the server's environment or .env file">Server environment</span>
            ) : (
              <span className="faint">—</span>
            )}
          </dd>
        </div>
        <div>
          <dt>Updated</dt>
          <dd title={formatDateTime(secret.updated_at)}>{secret.updated_at ? timeAgo(secret.updated_at) : <span className="faint">—</span>}</dd>
        </div>
        <div>
          <dt>Last test</dt>
          <dd>
            {secret.last_test ? (
              <span className={secret.last_test.ok ? "text-success" : "text-danger"} title={`${secret.last_test.message} · ${formatDateTime(secret.last_test.at)}`}>
                {secret.last_test.ok ? "OK" : "Failed"} <span className="faint">· {timeAgo(secret.last_test.at)}</span>
              </span>
            ) : (
              <span className="faint">{isOpenAI ? "never" : "—"}</span>
            )}
          </dd>
        </div>
      </dl>

      {editing ? (
        <form className="secret-form" onSubmit={save}>
          <label className="label" htmlFor={inputId}>
            {secret.configured ? "New value" : "Value"}
          </label>
          <div className="secret-form-row">
            <PasswordInput
              id={inputId}
              value={value}
              onChange={(v) => {
                setValue(v);
                setError(null);
              }}
              placeholder={isOpenAI ? "sk-…" : "Paste the key"}
              invalid={!!error}
              autoFocus={secret.configured}
            />
            <button type="submit" className="btn btn-primary" disabled={saving || !value.trim()}>
              {saving ? <LoaderCircle size={15} className="spin" /> : <ShieldCheck size={15} />}
              {isOpenAI && validate ? "Verify and save" : "Save"}
            </button>
            {secret.configured && (
              <button
                type="button"
                className="btn btn-ghost"
                onClick={() => {
                  setEditing(false);
                  setValue("");
                  setError(null);
                }}
              >
                Cancel
              </button>
            )}
          </div>
          {isOpenAI && (
            <label className="checkbox small">
              <input type="checkbox" checked={validate} onChange={(e) => setValidate(e.target.checked)} />
              Check the key with OpenAI before saving (recommended)
            </label>
          )}
          {error && (
            <div className="alert alert-danger" role="alert">
              <TriangleAlert size={16} className="shrink-0" aria-hidden /> {error}
            </div>
          )}
          <div className="hint">The value is stored on the server and never shown again.</div>
        </form>
      ) : null}

      {test && <TestResult result={test} />}

      <div className="secret-actions">
        {!editing && (
          <button className="btn btn-sm" onClick={() => setEditing(true)}>
            <KeyRound size={13} /> {secret.configured ? "Replace" : "Set key"}
          </button>
        )}
        {isOpenAI && secret.configured && (
          <button className="btn btn-sm" onClick={runTest} disabled={testing}>
            {testing ? <LoaderCircle size={13} className="spin" /> : <PlugZap size={13} />} Test key
          </button>
        )}
        {secret.source === "settings" && (
          <button className="btn btn-sm btn-danger" onClick={remove} disabled={removing}>
            {removing ? <LoaderCircle size={13} className="spin" /> : <Trash2 size={13} />} Remove
          </button>
        )}
        <span className="spacer" />
        <a href={secret.docs_url} target="_blank" rel="noreferrer" className="btn btn-ghost btn-sm">
          Get a key <ExternalLink size={13} />
        </a>
      </div>
    </article>
  );
}

export function KeysPage() {
  useDocumentTitle("API keys");
  const { refreshConfig } = useAppData();
  const secrets = useApi(() => api.admin.secrets(), []);

  const onChanged = (status: SecretStatus) => {
    secrets.setData((prev) => (prev ?? []).map((s) => (s.name === status.name ? status : s)));
    void refreshConfig();
  };

  return (
    <div className="page page-narrow">
      <PageHeader
        title="API keys"
        description={
          <>
            Tooler needs only an OpenAI key. A free NCBI key makes PubMed searches more reliable, a free GitHub token raises GitHub_Tool's rate limit, and a free Stack Exchange key raises the Stack Overflow tool's daily limit. Keys are stored in{" "}
            <code>settings.json</code> on the server (mode 0600) and exported to the process environment. The API never returns them.
          </>
        }
      />
      <ErrorAlert error={secrets.error} onRetry={() => secrets.reload()} title="Could not load the keys" />
      <div className="stack-lg">
        {secrets.loading && !secrets.data ? (
          <>
            <SkeletonCard height={220} />
            <SkeletonCard height={220} />
          </>
        ) : (
          secrets.data?.map((s) => <SecretCard key={s.name} secret={s} onChanged={onChanged} />)
        )}
      </div>
    </div>
  );
}
