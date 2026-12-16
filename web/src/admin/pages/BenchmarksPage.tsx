import { useEffect, useId, useState, type FormEvent } from "react";
import { Link } from "react-router-dom";
import { Calculator, CloudOff, Coins, FlaskConical, KeyRound, LoaderCircle, Play, RefreshCw, Stethoscope, Trophy, Wand2, GraduationCap } from "lucide-react";
import { api } from "@shared/api";
import { formatCost, formatTokens } from "@shared/format";
import type { AdminSettings, BenchmarkMethod, BenchmarkTask, CreateJobRequest, Job, PublicConfig } from "@shared/types";
import { JobsTable } from "../components/JobsTable";
import { ToolPicker, toolLabel, toolUsable } from "../components/ToolPicker";
import { EmptyState, ErrorAlert, Field, PageHeader, Segmented, SkeletonCard, SkeletonRows, isActiveStatus } from "../components/ui";
import { useAppData } from "../lib/appdata";
import { useConfirm } from "../lib/confirm";
import { useApi, useDocumentTitle, useInterval } from "../lib/hooks";
import { METHODS, estimateCost } from "../lib/jobs";
import { useToast } from "../lib/toast";

const TASK_ICONS: Record<string, React.ReactNode> = {
  gameof24: <Calculator size={18} />,
  medqa: <Stethoscope size={18} />,
  "mmlu-pro": <GraduationCap size={18} />,
};

const BASE_TOOL = "Generalist_Solution_Generator_Tool";

function clamp(v: number, lo: number, hi: number) {
  return Math.max(lo, Math.min(hi, v));
}

function CostEstimate({ calls, tokensPerCall, model, settings, note }: { calls: number; tokensPerCall: number; model: string; settings: AdminSettings | undefined; note?: string }) {
  const est = estimateCost(calls, tokensPerCall, settings?.pricing[model]);
  const high = est.usd !== null && est.usd >= 5;
  return (
    <div className={high ? "cost-estimate cost-high" : "cost-estimate"} role="note">
      <Coins size={16} aria-hidden className="shrink-0" />
      <div>
        <div>
          About <strong className="tabular">{est.calls.toLocaleString()}</strong> LLM calls and{" "}
          <strong className="tabular">{formatTokens(est.tokens)}</strong> tokens
          {est.usd !== null ? (
            <>
              {" "}
              ≈ <strong className="tabular">{formatCost(est.usd)}</strong> with <span className="mono">{model}</span>
            </>
          ) : (
            <> (no price set for <span className="mono">{model}</span>)</>
          )}
          .
        </div>
        <div className="faint small">{note ?? "A rough estimate from the pricing table in Settings; real usage varies by task."}</div>
      </div>
    </div>
  );
}

function BenchmarkForm({
  tasks,
  config,
  settings,
  task,
  setTask,
  onStart,
}: {
  tasks: BenchmarkTask[];
  config: PublicConfig;
  settings: AdminSettings | undefined;
  task: BenchmarkTask;
  setTask: (t: string) => void;
  onStart: (body: CreateJobRequest, summary: string, cost: string) => Promise<void>;
}) {
  const [method, setMethod] = useState<BenchmarkMethod>("octotools");
  const [split, setSplit] = useState<"validation" | "test">("test");
  const [n, setN] = useState(20);
  const [model, setModel] = useState(config.default_model);
  const [tools, setTools] = useState<string[]>(task.official_tools);
  const [workers, setWorkers] = useState(2);
  const [maxSteps, setMaxSteps] = useState(config.limits.max_steps_default);
  const [maxTime, setMaxTime] = useState(config.limits.max_time_default);
  const [busy, setBusy] = useState(false);
  const ids = { task: useId(), n: useId(), model: useId(), workers: useId(), steps: useId(), time: useId() };

  useEffect(() => setTools(task.official_tools), [task]);

  const splitSize = split === "validation" ? task.num_validation : task.num_test;
  const maxN = Math.min(200, splitSize);
  const m = METHODS.find((x) => x.value === method)!;
  const usesTools = method === "octotools" || method === "gpt_functions";
  const calls = n * m.callsPerExample;

  const submit = async (event: FormEvent) => {
    event.preventDefault();
    const body: CreateJobRequest = {
      kind: "benchmark",
      task: task.task,
      method,
      split,
      n: clamp(n, 1, maxN),
      model,
      workers,
      ...(usesTools ? { tools } : {}),
      ...(method === "octotools" ? { max_steps: maxSteps, max_time: maxTime } : {}),
    };
    const est = estimateCost(calls, m.tokensPerCall, settings?.pricing[model]);
    setBusy(true);
    await onStart(
      body,
      `${task.title} · ${m.label} on ${body.n} ${split} examples with ${model}`,
      `About ${est.calls.toLocaleString()} LLM calls (${formatTokens(est.tokens)} tokens)${est.usd !== null ? `, roughly ${formatCost(est.usd)}` : ""}.`,
    );
    setBusy(false);
  };

  return (
    <form onSubmit={submit} className="job-form">
      <div className="grid grid-2-even">
        <Field label="Task" htmlFor={ids.task}>
          <select id={ids.task} className="select" value={task.task} onChange={(e) => setTask(e.target.value)}>
            {tasks.map((t) => (
              <option key={t.task} value={t.task}>
                {t.title}
              </option>
            ))}
          </select>
        </Field>
        <Field label="Model" htmlFor={ids.model}>
          <select id={ids.model} className="select" value={model} onChange={(e) => setModel(e.target.value)}>
            {config.models.map((x) => (
              <option key={x} value={x}>
                {x}
              </option>
            ))}
          </select>
        </Field>
      </div>

      <div className="field">
        <span className="label">Method</span>
        <div className="method-grid" role="radiogroup" aria-label="Method">
          {METHODS.map((x) => (
            <button
              key={x.value}
              type="button"
              role="radio"
              aria-checked={method === x.value}
              className={method === x.value ? "method-option active" : "method-option"}
              onClick={() => setMethod(x.value)}
            >
              <span className="method-option-title">{x.label}</span>
              <span className="method-option-desc">{x.description}</span>
              <span className="method-option-cost faint tabular">~{x.callsPerExample} call{x.callsPerExample > 1 ? "s" : ""} / example</span>
            </button>
          ))}
        </div>
      </div>

      <div className="grid grid-3-even">
        <div className="field">
          <span className="label">Split</span>
          <Segmented
            label="Split"
            value={split}
            onChange={(v) => {
              setSplit(v);
              setN((cur) => clamp(cur, 1, Math.min(200, v === "validation" ? task.num_validation : task.num_test)));
            }}
            options={[
              { value: "validation", label: `Validation · ${task.num_validation}` },
              { value: "test", label: `Test · ${task.num_test}` },
            ]}
          />
        </div>
        <Field label="Examples (n)" htmlFor={ids.n} hint={`1–${maxN}; the first n of the split`}>
          <input id={ids.n} type="number" className="input" min={1} max={maxN} value={n} onChange={(e) => setN(clamp(Number(e.target.value) || 1, 1, maxN))} />
        </Field>
        <Field label="Workers" htmlFor={ids.workers} hint="Examples run in parallel (1–8)">
          <input id={ids.workers} type="number" className="input" min={1} max={8} value={workers} onChange={(e) => setWorkers(clamp(Number(e.target.value) || 1, 1, 8))} />
        </Field>
      </div>

      {usesTools && (
        <div className="field">
          <span className="label">Tools</span>
          <ToolPicker tools={config.tools} value={tools} onChange={setTools} presets={[{ label: "Official tools", tools: task.official_tools }]} allowAdminDisabled />
          <div className="hint">Defaults to the toolset the official repository uses for {task.title}.</div>
        </div>
      )}

      {method === "octotools" && (
        <div className="grid grid-2-even">
          <Field label="Max steps" htmlFor={ids.steps} hint="Paper: 10">
            <input id={ids.steps} type="number" className="input" min={1} max={config.limits.max_steps_cap} value={maxSteps} onChange={(e) => setMaxSteps(clamp(Number(e.target.value) || 1, 1, config.limits.max_steps_cap))} />
          </Field>
          <Field label="Max time (s)" htmlFor={ids.time} hint="Paper: 300">
            <input id={ids.time} type="number" className="input" min={10} max={config.limits.max_time_cap} value={maxTime} onChange={(e) => setMaxTime(clamp(Number(e.target.value) || 10, 10, config.limits.max_time_cap))} />
          </Field>
        </div>
      )}

      <CostEstimate
        calls={calls}
        tokensPerCall={m.tokensPerCall}
        model={model}
        settings={settings}
        note={method === "octotools" ? "Assumes ~15 LLM calls × ~3K tokens per example (Table 5 of the paper reports ~38K tokens per query)." : undefined}
      />

      <div className="form-actions">
        <span className="spacer" />
        <button type="submit" className="btn btn-primary" disabled={busy || (usesTools && tools.length === 0) || !config.api_key_configured}>
          {busy ? <LoaderCircle size={15} className="spin" /> : <Play size={15} />} Start benchmark
        </button>
      </div>
    </form>
  );
}

function OptimizeForm({
  tasks,
  config,
  settings,
  task,
  setTask,
  onStart,
}: {
  tasks: BenchmarkTask[];
  config: PublicConfig;
  settings: AdminSettings | undefined;
  task: BenchmarkTask;
  setTask: (t: string) => void;
  onStart: (body: CreateJobRequest, summary: string, cost: string) => Promise<void>;
}) {
  const available = config.tools.filter((t) => toolUsable(t, true)).map((t) => t.name);
  const defaultCandidates = (t: BenchmarkTask) => t.official_tools.filter((x) => x !== BASE_TOOL && available.includes(x));
  const [base, setBase] = useState<string[]>([BASE_TOOL]);
  const [candidates, setCandidates] = useState<string[]>(defaultCandidates(task));
  const [n, setN] = useState(20);
  const [model, setModel] = useState(config.default_model);
  const [workers, setWorkers] = useState(2);
  const [busy, setBusy] = useState(false);
  const ids = { task: useId(), n: useId(), model: useId(), workers: useId() };

  useEffect(() => setCandidates(defaultCandidates(task)), [task]); // eslint-disable-line react-hooks/exhaustive-deps

  const maxN = Math.min(100, task.num_validation);
  const realCandidates = candidates.filter((c) => !base.includes(c));
  const runsNeeded = 1 + realCandidates.length;
  const calls = runsNeeded * n * 15;

  const submit = async (event: FormEvent) => {
    event.preventDefault();
    const body: CreateJobRequest = { kind: "optimize", task: task.task, base_tools: base, candidates: realCandidates, n: clamp(n, 1, maxN), model, workers };
    const est = estimateCost(calls, 3000, settings?.pricing[model]);
    setBusy(true);
    await onStart(
      body,
      `Toolset optimization for ${task.title}: ${realCandidates.length} candidate${realCandidates.length === 1 ? "" : "s"} on ${body.n} validation examples with ${model}`,
      `${runsNeeded} OctoTools passes, about ${est.calls.toLocaleString()} LLM calls (${formatTokens(est.tokens)} tokens)${est.usd !== null ? `, roughly ${formatCost(est.usd)}` : ""}.`,
    );
    setBusy(false);
  };

  return (
    <form onSubmit={submit} className="job-form">
      <div className="algo-box">
        <div className="algo-title">
          <Wand2 size={15} aria-hidden /> Algorithm 1: task-specific toolset optimization
        </div>
        <ol className="algo-steps">
          <li>
            <strong>Baseline.</strong> Run OctoTools with the base toolset <em>D</em>
            <sub>base</sub> on <em>n</em> validation examples.
          </li>
          <li>
            <strong>Try each candidate.</strong> For every candidate tool <em>d</em>, run with <em>D</em>
            <sub>base</sub> ∪ {"{"}d{"}"} and measure the gain Δ over the baseline.
          </li>
          <li>
            <strong>Keep the winners.</strong> <em>D*</em> = <em>D</em>
            <sub>base</sub> ∪ {"{"}d : Δ &gt; 0{"}"}. Greedy and training-free: tools that do not help are left out.
          </li>
        </ol>
      </div>

      <div className="grid grid-3-even">
        <Field label="Task" htmlFor={ids.task}>
          <select id={ids.task} className="select" value={task.task} onChange={(e) => setTask(e.target.value)}>
            {tasks.map((t) => (
              <option key={t.task} value={t.task}>
                {t.title}
              </option>
            ))}
          </select>
        </Field>
        <Field label="Model" htmlFor={ids.model}>
          <select id={ids.model} className="select" value={model} onChange={(e) => setModel(e.target.value)}>
            {config.models.map((x) => (
              <option key={x} value={x}>
                {x}
              </option>
            ))}
          </select>
        </Field>
        <div className="grid grid-2-even">
          <Field label="Validation n" htmlFor={ids.n} hint={`1–${maxN} · paper: 100`}>
            <input id={ids.n} type="number" className="input" min={1} max={maxN} value={n} onChange={(e) => setN(clamp(Number(e.target.value) || 1, 1, maxN))} />
          </Field>
          <Field label="Workers" htmlFor={ids.workers}>
            <input id={ids.workers} type="number" className="input" min={1} max={8} value={workers} onChange={(e) => setWorkers(clamp(Number(e.target.value) || 1, 1, 8))} />
          </Field>
        </div>
      </div>

      <div className="field">
        <span className="label">Base toolset (D_base)</span>
        <ToolPicker tools={config.tools} value={base} onChange={setBase} presets={[{ label: "Generalist only", tools: [BASE_TOOL] }]} allowAdminDisabled />
      </div>
      <div className="field">
        <span className="label">Candidate tools</span>
        <ToolPicker
          tools={config.tools.filter((t) => !base.includes(t.name))}
          value={realCandidates}
          onChange={setCandidates}
          presets={[{ label: "Official tools", tools: defaultCandidates(task) }]}
          allowAdminDisabled
        />
        <div className="hint">Each candidate costs one more full pass over the validation examples.</div>
      </div>

      <CostEstimate calls={calls} tokensPerCall={3000} model={model} settings={settings} note={`${runsNeeded} passes (baseline + ${realCandidates.length} candidates) × ${n} examples × ~15 calls × ~3K tokens.`} />

      <div className="form-actions">
        <span className="spacer" />
        <button type="submit" className="btn btn-primary" disabled={busy || realCandidates.length === 0 || base.length === 0 || !config.api_key_configured}>
          {busy ? <LoaderCircle size={15} className="spin" /> : <Wand2 size={15} />} Start optimization
        </button>
      </div>
    </form>
  );
}

export function BenchmarksPage() {
  useDocumentTitle("Benchmarks");
  const toast = useToast();
  const confirm = useConfirm();
  const { config } = useAppData();
  const tasks = useApi(() => api.admin.benchmarks(), []);
  const jobs = useApi(() => api.admin.listJobs(), []);
  const settings = useApi(() => api.admin.settings(), []);
  const health = useApi(() => api.health(), []);
  const jobsOff = health.data?.hosting?.jobs === false;
  const [mode, setMode] = useState<"benchmark" | "optimize">("benchmark");
  const [taskName, setTaskName] = useState<string>("gameof24");

  const anyActive = (jobs.data ?? []).some((j) => isActiveStatus(j.status));
  useInterval(() => void jobs.reload(true), 2000, anyActive);

  const task = tasks.data?.find((t) => t.task === taskName) ?? tasks.data?.[0];

  const start = async (body: CreateJobRequest, summary: string, cost: string) => {
    const ok = await confirm({
      title: body.kind === "benchmark" ? "Start this benchmark?" : "Start toolset optimization?",
      message: (
        <>
          <p>{summary}.</p>
          <div className="alert alert-warning small">
            <Coins size={15} className="shrink-0" aria-hidden />
            <div>
              {cost} This is billed to the configured OpenAI key. You can cancel the job; examples already in flight still finish.
            </div>
          </div>
        </>
      ),
      confirmLabel: "Start job",
    });
    if (!ok) return;
    try {
      const job = await api.admin.createJob(body);
      jobs.setData((prev) => [job, ...(prev ?? []).filter((j) => j.id !== job.id)]);
      toast.success("Job started", "Progress updates every 2 seconds below.");
      document.getElementById("jobs")?.scrollIntoView({ behavior: "smooth", block: "start" });
    } catch (err) {
      toast.error("Could not start the job", err);
    }
  };

  const cancelJob = async (job: Job) => {
    if (!(await confirm({ title: "Cancel this job?", message: "It stops after the examples in flight finish. Results so far are kept.", confirmLabel: "Cancel job", cancelLabel: "Keep running", danger: true }))) return;
    try {
      const updated = await api.admin.cancelJob(job.id);
      jobs.setData((prev) => (prev ?? []).map((j) => (j.id === job.id ? updated : j)));
      toast.info("Cancelling job");
    } catch (err) {
      toast.error("Could not cancel the job", err);
    }
  };

  return (
    <div className="page">
      <PageHeader
        title="Benchmarks"
        description="Reproduce the paper's experiments on the bundled tasks, and let Algorithm 1 choose a task-specific toolset. The first 100 examples of each task are the validation split, the rest are test."
      />

      <ErrorAlert error={tasks.error} onRetry={() => tasks.reload()} title="Could not load the benchmark tasks" />

      <div className="grid grid-3">
        {tasks.loading && !tasks.data
          ? Array.from({ length: 3 }, (_, i) => <SkeletonCard key={i} height={180} />)
          : tasks.data?.map((t) => (
              <article key={t.task} className={task?.task === t.task ? "card task-card active" : "card task-card"}>
                <div className="task-card-head">
                  <span className="task-icon" aria-hidden>
                    {TASK_ICONS[t.task] ?? <Trophy size={18} />}
                  </span>
                  <h3>{t.title}</h3>
                </div>
                <p className="muted small task-desc">{t.description}</p>
                <div className="task-sizes">
                  <span>
                    <strong className="tabular">{t.num_validation}</strong> validation
                  </span>
                  <span>
                    <strong className="tabular">{t.num_test}</strong> test
                  </span>
                </div>
                <div className="chips chips-tight">
                  {t.official_tools.map((x) => (
                    <span key={x} className="badge" title={x}>
                      {toolLabel(x)}
                    </span>
                  ))}
                </div>
                <div className="task-actions">
                  <button
                    className="btn btn-sm"
                    onClick={() => {
                      setTaskName(t.task);
                      setMode("benchmark");
                      document.getElementById("job-form")?.scrollIntoView({ behavior: "smooth", block: "start" });
                    }}
                  >
                    <FlaskConical size={13} /> Benchmark
                  </button>
                  <button
                    className="btn btn-sm btn-ghost"
                    onClick={() => {
                      setTaskName(t.task);
                      setMode("optimize");
                      document.getElementById("job-form")?.scrollIntoView({ behavior: "smooth", block: "start" });
                    }}
                  >
                    <Wand2 size={13} /> Optimize toolset
                  </button>
                </div>
              </article>
            ))}
      </div>

      <section className="card" id="job-form">
        <div className="card-header card-header-tabs">
          <h3>New job</h3>
          <span className="spacer" />
          <Segmented
            label="Job type"
            value={mode}
            onChange={setMode}
            options={[
              { value: "benchmark", label: "Benchmark" },
              { value: "optimize", label: "Toolset optimization" },
            ]}
          />
        </div>
        <div className="card-body">
          {jobsOff ? (
            <div className="alert alert-info">
              <CloudOff size={16} className="shrink-0" aria-hidden />
              <div>
                Benchmarks and toolset optimization are turned off on this deployment. They run for a long time, and on{" "}
                {health.data?.hosting?.name === "vercel" ? "Vercel" : "this hosting"} each request must finish within a few
                minutes. Run them on your own machine with <code>tooler serve</code> or <code>tooler benchmark</code>.
              </div>
            </div>
          ) : null}
          {!jobsOff && config && !config.api_key_configured && (
            <div className="alert alert-warning" style={{ marginBottom: 16 }}>
              <KeyRound size={16} className="shrink-0" aria-hidden />
              <div>
                Jobs need an OpenAI API key. <Link to="/keys">Add one</Link> first.
              </div>
            </div>
          )}
          {jobsOff ? null : !config || !tasks.data || !task ? (
            <SkeletonRows rows={6} cols={3} />
          ) : mode === "benchmark" ? (
            <BenchmarkForm tasks={tasks.data} config={config} settings={settings.data} task={task} setTask={setTaskName} onStart={start} />
          ) : (
            <OptimizeForm tasks={tasks.data} config={config} settings={settings.data} task={task} setTask={setTaskName} onStart={start} />
          )}
        </div>
      </section>

      <section className="card" id="jobs">
        <div className="card-header">
          <h3>Jobs</h3>
          {anyActive && (
            <span className="badge badge-info">
              <LoaderCircle size={11} className="spin" /> updating
            </span>
          )}
          <span className="spacer" />
          <button className="btn btn-ghost btn-icon btn-sm" onClick={() => jobs.reload(true)} aria-label="Refresh jobs" title="Refresh">
            <RefreshCw size={14} />
          </button>
        </div>
        {jobs.loading && !jobs.data ? (
          <div className="card-body">
            <SkeletonRows rows={3} cols={5} />
          </div>
        ) : jobs.error ? (
          <div className="card-body">
            <ErrorAlert error={jobs.error} onRetry={() => jobs.reload()} />
          </div>
        ) : (jobs.data ?? []).length === 0 ? (
          <EmptyState compact icon={<FlaskConical size={20} />} title="No jobs yet">
            Start a benchmark or a toolset optimization above.
          </EmptyState>
        ) : (
          <JobsTable jobs={jobs.data!} onCancel={cancelJob} />
        )}
      </section>
    </div>
  );
}
