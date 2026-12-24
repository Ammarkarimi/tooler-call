import { useEffect, useId, useState, type FormEvent } from "react";
import { Link, useNavigate, useSearchParams } from "react-router-dom";
import { ArrowLeft, ArrowRight, Check, CircleCheck, ExternalLink, KeyRound, LoaderCircle, Play, SlidersHorizontal, TriangleAlert } from "lucide-react";
import { api, withToken } from "@shared/api";
import type { AdminSettings, Example, KeyTestResult, SecretStatus } from "@shared/types";
import { ToolPicker } from "../components/ToolPicker";
import { PasswordInput, Skeleton } from "../components/ui";
import { useAppData } from "../lib/appdata";
import { errorMessage } from "../lib/errors";
import { useDocumentTitle } from "../lib/hooks";
import { modelNote, pickableModels } from "../lib/models";
import { useToast } from "../lib/toast";
import { AuthShell } from "./AuthPages";

const STEPS = [
  { n: 1, label: "OpenAI API key", icon: KeyRound },
  { n: 2, label: "Defaults", icon: SlidersHorizontal },
  { n: 3, label: "First workflow", icon: Play },
];

function Stepper({ step }: { step: number }) {
  return (
    <ol className="stepper" aria-label="Setup progress">
      {STEPS.map((s) => (
        <li key={s.n} className={s.n === step ? "current" : s.n < step ? "done" : undefined} aria-current={s.n === step ? "step" : undefined}>
          <span className="stepper-dot">{s.n < step ? <Check size={13} strokeWidth={3} /> : s.n}</span>
          <span className="stepper-label">{s.label}</span>
        </li>
      ))}
    </ol>
  );
}

function KeyStep({ onDone }: { onDone: () => void }) {
  const toast = useToast();
  const { refreshConfig } = useAppData();
  const [secret, setSecret] = useState<SecretStatus | null>(null);
  const [loading, setLoading] = useState(true);
  const [value, setValue] = useState("");
  const [replacing, setReplacing] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const id = useId();

  useEffect(() => {
    api.admin
      .secrets()
      .then((list) => setSecret(list.find((s) => s.name === "OPENAI_API_KEY") ?? null))
      .catch((err) => setError(errorMessage(err)))
      .finally(() => setLoading(false));
  }, []);

  const save = async (event: FormEvent) => {
    event.preventDefault();
    const key = value.trim();
    if (!key) return;
    setBusy(true);
    setError(null);
    try {
      const status = await api.admin.setSecret("OPENAI_API_KEY", key, true);
      setValue("");
      setSecret(status);
      setReplacing(false);
      await refreshConfig();
      toast.success("OpenAI key saved", "OpenAI accepted the key.");
      onDone();
    } catch (err) {
      setError(errorMessage(err));
    } finally {
      setBusy(false);
    }
  };

  if (loading) return <Skeleton height={120} width="100%" />;

  const configured = secret?.configured && !replacing;
  return (
    <form onSubmit={save} className="wizard-step">
      <h2>Add your OpenAI API key</h2>
      <p className="muted">
        Every agent and most tools run on OpenAI models. The key is stored on this server only (in <code>settings.json</code>, mode
        0600) and is never shown again after you save it.
      </p>
      {configured ? (
        <div className="alert alert-success">
          <CircleCheck size={18} className="text-success shrink-0" aria-hidden />
          <div className="spacer">
            <strong>A key is already configured</strong>{" "}
            <span className="mono">{secret?.masked}</span>{" "}
            <span className="muted">({secret?.source === "environment" ? "from the server environment" : "stored here"})</span>
          </div>
          <button type="button" className="btn btn-sm" onClick={() => setReplacing(true)}>
            Replace
          </button>
        </div>
      ) : (
        <div className="field">
          <div className="field-label-row">
            <label className="label" htmlFor={id}>
              OpenAI API key
            </label>
            <a href="https://platform.openai.com/api-keys" target="_blank" rel="noreferrer" className="small">
              Create a key at platform.openai.com <ExternalLink size={11} />
            </a>
          </div>
          <PasswordInput id={id} value={value} onChange={setValue} placeholder="sk-…" autoFocus invalid={!!error} />
          <div className="hint">We check the key with OpenAI before saving it.</div>
        </div>
      )}
      {error && (
        <div className="alert alert-danger" role="alert">
          <TriangleAlert size={16} className="shrink-0" aria-hidden /> {error}
        </div>
      )}
      <div className="wizard-actions">
        <Link to="/" className="btn btn-ghost">
          Skip for now
        </Link>
        <span className="spacer" />
        {configured ? (
          <button type="button" className="btn btn-primary" onClick={onDone}>
            Continue <ArrowRight size={15} />
          </button>
        ) : (
          <>
            {replacing && (
              <button type="button" className="btn" onClick={() => setReplacing(false)}>
                Keep current key
              </button>
            )}
            <button type="submit" className="btn btn-primary" disabled={busy || !value.trim()}>
              {busy ? <LoaderCircle size={15} className="spin" /> : null} Save and verify <ArrowRight size={15} />
            </button>
          </>
        )}
      </div>
      <p className="faint small">
        Optional: a free NCBI key raises PubMed's rate limit. You can add it later on the API keys page.
      </p>
    </form>
  );
}

function DefaultsStep({ onBack, onDone }: { onBack: () => void; onDone: () => void }) {
  const toast = useToast();
  const { config, refreshConfig } = useAppData();
  const [settings, setSettings] = useState<AdminSettings | null>(null);
  const [test, setTest] = useState<KeyTestResult | null>(null);
  const [testError, setTestError] = useState<string | null>(null);
  const [model, setModel] = useState("");
  const [tools, setTools] = useState<string[]>([]);
  const [busy, setBusy] = useState(false);

  useEffect(() => {
    api.admin.settings().then((s) => {
      setSettings(s);
      setModel(s.default_model);
      setTools(s.default_tools);
    });
    api.admin
      .testOpenAIKey()
      .then((r) => {
        setTest(r);
        if (!r.ok) setTestError(r.message);
      })
      .catch((err) => setTestError(errorMessage(err)));
  }, []);

  if (!settings || !config) return <Skeleton height={200} width="100%" />;

  const models = pickableModels(test?.ok ? test.models : null, settings.allowed_models);
  const loadingModels = !test && !testError;

  const save = async () => {
    setBusy(true);
    try {
      const allowed = settings.allowed_models.includes(model) ? undefined : [...settings.allowed_models, model];
      await api.admin.updateSettings({ default_model: model, default_tools: tools, ...(allowed ? { allowed_models: allowed } : {}) });
      await refreshConfig();
      toast.success("Defaults saved");
      onDone();
    } catch (err) {
      toast.error("Could not save the defaults", err);
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="wizard-step">
      <h2>Choose the defaults</h2>
      <p className="muted">Runs use these unless someone picks something else. You can change them any time in Settings.</p>

      <div className="field">
        <div className="field-label-row">
          <span className="label">Default model</span>
          {loadingModels && (
            <span className="faint small row">
              <LoaderCircle size={12} className="spin" /> checking which models your key can use…
            </span>
          )}
          {test?.ok && <span className="faint small">{test.models.length} chat models available to this key</span>}
        </div>
        {testError && (
          <div className="alert alert-warning small">
            <TriangleAlert size={15} className="shrink-0" aria-hidden /> Could not list the key's models ({testError}). Showing the allowed
            models instead.
          </div>
        )}
        <div className="model-grid" role="radiogroup" aria-label="Default model">
          {models.map((m) => (
            <button
              key={m}
              type="button"
              role="radio"
              aria-checked={model === m}
              className={model === m ? "model-option active" : "model-option"}
              onClick={() => setModel(m)}
            >
              <span className="model-option-head">
                <span className="mono">{m}</span>
                {m === "gpt-4o" && <span className="badge badge-accent">paper</span>}
                {model === m && <Check size={15} className="model-option-check" />}
              </span>
              <span className="model-option-note">{modelNote(m) || "Available to your key."}</span>
            </button>
          ))}
        </div>
      </div>

      <div className="field">
        <span className="label">Tools enabled by default</span>
        <ToolPicker
          tools={config.tools}
          value={tools}
          onChange={setTools}
          presets={[{ label: "Recommended", tools: config.tools.filter((t) => t.load_with_all).map((t) => t.name) }]}
          routerHint
        />
        <div className="hint">
          {config.python_runner === "sandbox"
            ? "The Python tool runs model-written code in OpenAI's isolated code interpreter, not on this server."
            : "The Python tool runs model-written code on this server, so runs can't use it until you allow it on the Tools page."}
        </div>
      </div>

      <div className="wizard-actions">
        <button className="btn btn-ghost" onClick={onBack}>
          <ArrowLeft size={15} /> Back
        </button>
        <span className="spacer" />
        <button className="btn btn-primary" onClick={save} disabled={busy || !model || tools.length === 0}>
          {busy ? <LoaderCircle size={15} className="spin" /> : null} Save and continue <ArrowRight size={15} />
        </button>
      </div>
    </div>
  );
}

function FirstRunStep({ onBack }: { onBack: () => void }) {
  const navigate = useNavigate();
  const toast = useToast();
  const { config } = useAppData();
  const [example, setExample] = useState<Example | null>(null);
  const [question, setQuestion] = useState("");
  const [busy, setBusy] = useState(false);
  const [loaded, setLoaded] = useState(false);

  useEffect(() => {
    api
      .examples()
      .then((list) => {
        const ex = list.find((e) => e.image_id === "example-baseball") ?? list[0] ?? null;
        setExample(ex);
        setQuestion(ex?.question ?? "How many baseballs are there?");
      })
      .catch(() => setQuestion("How many baseballs are there?"))
      .finally(() => setLoaded(true));
  }, []);

  const start = async () => {
    setBusy(true);
    try {
      const run = await api.createRun({
        question: question.trim(),
        image_id: example?.image_id ?? null,
        tools: example?.tools ?? undefined,
        source: "admin",
      });
      toast.success("Workflow started");
      navigate(`/run?run=${encodeURIComponent(run.id)}`);
    } catch (err) {
      toast.error("Could not start the run", err);
      setBusy(false);
    }
  };

  if (!loaded) return <Skeleton height={200} width="100%" />;

  return (
    <div className="wizard-step">
      <h2>Run your first workflow</h2>
      <p className="muted">
        This is the paper's worked example (Figure 3): the agents detect the baseballs, double-check the count with the captioner and
        answer. It takes about a minute with {config?.default_model ?? "the default model"}.
      </p>
      <div className="first-run">
        {example?.image_url && <img src={withToken(example.image_url)} alt="Example: baseballs in buckets" className="first-run-img" />}
        <div className="first-run-body">
          <label className="label" htmlFor="first-q">
            Question
          </label>
          <textarea id="first-q" className="textarea" rows={3} value={question} onChange={(e) => setQuestion(e.target.value)} />
          <div className="hint">
            Uses {example?.tools ? `${example.tools.length} tools picked for this example` : "your default tools"} and your default
            model.
          </div>
        </div>
      </div>
      <div className="wizard-actions">
        <button className="btn btn-ghost" onClick={onBack}>
          <ArrowLeft size={15} /> Back
        </button>
        <span className="spacer" />
        <Link to="/" className="btn">
          Go to the dashboard
        </Link>
        <button className="btn btn-primary" onClick={start} disabled={busy || !question.trim()}>
          {busy ? <LoaderCircle size={15} className="spin" /> : <Play size={15} />} Start the run
        </button>
      </div>
    </div>
  );
}

export function OnboardingPage() {
  useDocumentTitle("Get started");
  const [params, setParams] = useSearchParams();
  const step = Math.min(3, Math.max(1, Number(params.get("step")) || 1));
  const go = (n: number) => setParams({ step: String(n) }, { replace: true });

  return (
    <AuthShell wide>
      <div className="card wizard">
        <div className="wizard-head">
          <div>
            <div className="eyebrow">Get started</div>
            <div className="wizard-title">Set up Tooler in three steps</div>
          </div>
          <Stepper step={step} />
        </div>
        <div className="wizard-body">
          {step === 1 && <KeyStep onDone={() => go(2)} />}
          {step === 2 && <DefaultsStep onBack={() => go(1)} onDone={() => go(3)} />}
          {step === 3 && <FirstRunStep onBack={() => go(2)} />}
        </div>
      </div>
    </AuthShell>
  );
}
