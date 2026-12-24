import { useEffect, useId, useState, type FormEvent } from "react";
import { Link, useSearchParams } from "react-router-dom";
import { ChevronDown, KeyRound, LoaderCircle, Play, Plus, Sparkles } from "lucide-react";
import { api } from "@shared/api";
import { PIPELINE, roleInfo } from "@shared/roles";
import type { Example, RunSummary } from "@shared/types";
import { ImagePicker, type PickedImage } from "../components/ImagePicker";
import { LiveConsole } from "../components/LiveConsole";
import { RoleAvatar } from "../components/RoleIcon";
import { ToolPicker } from "../components/ToolPicker";
import { Field, PageHeader, SkeletonCard, Toggle } from "../components/ui";
import { useAppData } from "../lib/appdata";
import { useDocumentTitle } from "../lib/hooks";
import { useToast } from "../lib/toast";

const MAX_QUESTION = 8000;

function HowItWorks() {
  return (
    <section className="card how-card">
      <div className="card-header">
        <h3>How a run works</h3>
      </div>
      <div className="card-body">
        <p className="muted small">
          The Planner reads the question and picks a tool for each step; the Executor writes the tool call and runs it. After every step
          the Context Verifier decides to continue or stop, then the Solution Summarizer writes the answer (OctoTools, Figure 2).
        </p>
        <p className="muted small">
          With more than 16 tools picked, the <strong>Tool Router</strong> first shortlists the tools that fit the question before
          planning starts.
        </p>
        <ol className="how-list">
          {PIPELINE.map((role, i) => {
            const info = roleInfo(role);
            return (
              <li key={role}>
                <RoleAvatar role={role} size={28} />
                <div>
                  <div className="how-role">
                    <span className="faint tabular">{i + 1}.</span> {role}{" "}
                    <span className={`badge badge-${info.team.toLowerCase()}`}>{info.team}</span>
                  </div>
                  <div className="muted small">{info.short}</div>
                </div>
              </li>
            );
          })}
        </ol>
        <p className="faint small">Your run appears here live, message by message. You can leave the page; it keeps running on the server.</p>
      </div>
    </section>
  );
}

export function RunWorkflowPage() {
  useDocumentTitle("Run workflow");
  const toast = useToast();
  const { config } = useAppData();
  const [params, setParams] = useSearchParams();
  const runId = params.get("run");
  const [examples, setExamples] = useState<Example[]>([]);
  const [question, setQuestion] = useState("");
  const [image, setImage] = useState<PickedImage | null>(null);
  const [model, setModel] = useState("");
  const [tools, setTools] = useState<string[]>([]);
  const [maxSteps, setMaxSteps] = useState(10);
  const [maxTime, setMaxTime] = useState(300);
  const [feedback, setFeedback] = useState(false);
  const [showAdvanced, setShowAdvanced] = useState(false);
  const [busy, setBusy] = useState(false);
  const [started, setStarted] = useState<RunSummary | null>(null);
  const [initialized, setInitialized] = useState(false);
  const ids = { q: useId(), model: useId(), steps: useId(), time: useId() };

  useEffect(() => {
    api.examples().then(setExamples).catch(() => setExamples([]));
  }, []);

  useEffect(() => {
    if (!config || initialized) return;
    setModel(config.default_model);
    setTools(config.default_tools.filter((t) => config.tools.some((x) => x.name === t && x.available)));
    setMaxSteps(config.limits.max_steps_default);
    setMaxTime(config.limits.max_time_default);
    setFeedback(config.share_verifier_feedback);
    setInitialized(true);
  }, [config, initialized]);

  if (!config) {
    return (
      <div className="page">
        <PageHeader title="Run workflow" />
        <div className="grid grid-run">
          <SkeletonCard height={520} />
          <SkeletonCard height={520} />
        </div>
      </div>
    );
  }

  const applyExample = (ex: Example) => {
    setQuestion(ex.question);
    setImage(ex.image_id && ex.image_url ? { id: ex.image_id, url: ex.image_url, name: `${ex.title} (example)` } : null);
    if (ex.tools?.length) setTools(ex.tools.filter((t) => config.tools.some((x) => x.name === t && x.available)));
    else setTools(config.default_tools.filter((t) => config.tools.some((x) => x.name === t && x.available)));
  };

  const start = async (event: FormEvent) => {
    event.preventDefault();
    if (!question.trim()) return;
    setBusy(true);
    try {
      const run = await api.createRun({
        question: question.trim(),
        image_id: image?.id ?? null,
        model,
        tools,
        max_steps: maxSteps,
        max_time: maxTime,
        share_verifier_feedback: feedback,
        source: "admin",
      });
      setStarted(run);
      setParams({ run: run.id });
      toast.success("Workflow started", run.status === "queued" ? "Queued: it starts when a worker is free." : undefined);
    } catch (err) {
      toast.error("Could not start the run", err);
    } finally {
      setBusy(false);
    }
  };

  const keyMissing = !config.api_key_configured;
  const { limits } = config;

  return (
    <div className="page">
      <PageHeader
        title="Run workflow"
        description="Start the OctoTools agent workflow and watch the agents work. Runs started here are marked as admin runs."
        actions={
          runId ? (
            <button className="btn" onClick={() => setParams({})}>
              <Plus size={15} /> New run
            </button>
          ) : undefined
        }
      />
      <div className="grid grid-run">
        <form className="card composer" onSubmit={start}>
          <div className="card-header">
            <h3>New run</h3>
          </div>
          <div className="card-body stack">
            {keyMissing && (
              <div className="alert alert-warning">
                <KeyRound size={16} className="shrink-0" aria-hidden />
                <div>
                  No OpenAI API key is configured. <Link to="/keys">Add one</Link> to start runs.
                </div>
              </div>
            )}

            {examples.length > 0 && (
              <div>
                <div className="label">
                  <Sparkles size={13} className="faint" aria-hidden /> Examples
                </div>
                <div className="example-list">
                  {examples.map((ex) => (
                    <button key={ex.id} type="button" className="example-chip" onClick={() => applyExample(ex)} title={ex.question}>
                      <span className="example-chip-title">{ex.title}</span>
                      <span className="example-chip-cat">{ex.category}</span>
                    </button>
                  ))}
                </div>
              </div>
            )}

            <Field
              label="Question"
              htmlFor={ids.q}
              aside={
                <span className={question.length > MAX_QUESTION ? "small text-danger tabular" : "small faint tabular"}>
                  {question.length.toLocaleString()}/{MAX_QUESTION.toLocaleString()}
                </span>
              }
            >
              <textarea
                id={ids.q}
                className="textarea"
                rows={4}
                value={question}
                onChange={(e) => setQuestion(e.target.value)}
                placeholder="Ask anything, e.g. “How many baseballs are there?” with the example image."
                maxLength={MAX_QUESTION}
                onKeyDown={(e) => {
                  if ((e.metaKey || e.ctrlKey) && e.key === "Enter") (e.currentTarget.form as HTMLFormElement | null)?.requestSubmit();
                }}
              />
            </Field>

            <Field label="Image (optional)">
              <ImagePicker value={image} onChange={setImage} examples={examples} compact />
            </Field>

            <Field label="Model" htmlFor={ids.model}>
              <select id={ids.model} className="select" value={model} onChange={(e) => setModel(e.target.value)}>
                {config.models.map((m) => (
                  <option key={m} value={m}>
                    {m}
                    {m === config.default_model ? " (default)" : ""}
                  </option>
                ))}
              </select>
            </Field>

            <Field label="Tools">
              <ToolPicker tools={config.tools} value={tools} onChange={setTools} presets={[{ label: "Defaults", tools: config.default_tools }]} routerHint />
            </Field>

            <div>
              <button type="button" className="disclosure" onClick={() => setShowAdvanced((s) => !s)} aria-expanded={showAdvanced}>
                <ChevronDown size={14} className={showAdvanced ? "rot-180" : undefined} aria-hidden /> Budgets and options
                <span className="faint small">
                  {maxSteps} steps · {maxTime}s{feedback ? " · verifier feedback" : ""}
                </span>
              </button>
              {showAdvanced && (
                <div className="advanced">
                  <div className="grid grid-2-even">
                    <Field label="Max steps" htmlFor={ids.steps} hint={`1–${limits.max_steps_cap} · paper: 10`}>
                      <input
                        id={ids.steps}
                        type="number"
                        className="input"
                        min={1}
                        max={limits.max_steps_cap}
                        value={maxSteps}
                        onChange={(e) => setMaxSteps(Math.max(1, Math.min(limits.max_steps_cap, Number(e.target.value) || 1)))}
                      />
                    </Field>
                    <Field label="Max time (s)" htmlFor={ids.time} hint={`10–${limits.max_time_cap} · paper: 300`}>
                      <input
                        id={ids.time}
                        type="number"
                        className="input"
                        min={10}
                        max={limits.max_time_cap}
                        step={10}
                        value={maxTime}
                        onChange={(e) => setMaxTime(Math.max(10, Math.min(limits.max_time_cap, Number(e.target.value) || 10)))}
                      />
                    </Field>
                  </div>
                  <Toggle
                    checked={feedback}
                    onChange={setFeedback}
                    label="Share verifier feedback"
                    description="Pass the Context Verifier's reasoning to the Action Predictor on the next step (an extension; off in the paper)."
                  />
                </div>
              )}
            </div>
          </div>
          <div className="composer-foot">
            <span className="faint small">⌘/Ctrl + Enter to start</span>
            <span className="spacer" />
            <button type="submit" className="btn btn-primary" disabled={busy || keyMissing || !question.trim() || tools.length === 0}>
              {busy ? <LoaderCircle size={15} className="spin" /> : <Play size={15} />} Start run
            </button>
          </div>
        </form>

        <div className={runId ? "run-side run-side-active" : "run-side"}>
          {runId ? <LiveConsole key={runId} runId={runId} initial={started?.id === runId ? started : null} /> : <HowItWorks />}
        </div>
      </div>
    </div>
  );
}
