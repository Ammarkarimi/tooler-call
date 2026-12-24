// TypeScript mirror of the server API. The contract is docs/API.md; keep both in sync.

// ---------------------------------------------------------------- common
export interface ApiErrorBody {
  error: { code: string; message: string };
}

export interface UsageTotals {
  calls: number;
  prompt_tokens: number;
  completion_tokens: number;
  cost_usd: number;
}

export interface AuthToken {
  token: string;
  role: "admin" | "user";
  expires_at: string;
}

export interface Hosting {
  /** "server" for `tooler serve`, "vercel" on Vercel. */
  name: string;
  /** Whether benchmark and optimization jobs can run here. */
  jobs: boolean;
  /** Longest run the hosting allows, in seconds (null: no limit). */
  max_time: number | null;
}

export interface Health {
  ok: boolean;
  version: string;
  hosting?: Hosting;
}

// ---------------------------------------------------------------- config & tools
export interface Limits {
  max_steps_default: number;
  max_steps_cap: number;
  max_time_default: number;
  max_time_cap: number;
}

export interface ToolSummary {
  name: string;
  description: string;
  available: boolean;
  unavailable_reason: string | null;
  load_with_all: boolean;
  requires_llm: boolean;
  accepts_image: boolean;
  /** The admin turned this tool off for runs (it is then also `available: false`). */
  disabled_by_admin: boolean;
  /** Toolbox section, e.g. "Web" or "Math" (see shared/toolCategories.ts). Missing means "General". */
  category?: string;
}

export interface ToolCard extends ToolSummary {
  version: string;
  input_types: Record<string, string>;
  output_type: string;
  demo_commands: { command: string; description: string }[];
  user_metadata: Record<string, unknown> | null;
  enabled_by_default: boolean;
}

export type UserAccess = "open" | "code";

export type PythonRunner = "local" | "sandbox";

export interface PublicConfig {
  app_name: string;
  version: string;
  api_key_configured: boolean;
  user_access: UserAccess;
  admin_setup_required: boolean;
  default_model: string;
  models: string[];
  default_tools: string[];
  tools: ToolSummary[];
  limits: Limits;
  share_verifier_feedback: boolean;
  /** Where Python_Code_Generator_Tool runs code: "sandbox" = OpenAI's code interpreter, "local" = this server. */
  python_runner: PythonRunner;
}

export interface Example {
  id: string;
  title: string;
  question: string;
  category: string;
  image_id: string | null;
  image_url: string | null;
  tools: string[] | null;
}

export interface Upload {
  id: string;
  filename: string;
  url: string;
  width: number;
  height: number;
  size_bytes: number;
}

// ---------------------------------------------------------------- runs
export type RunStatus = "queued" | "running" | "completed" | "failed" | "cancelled";
export const TERMINAL_RUN_STATUSES: RunStatus[] = ["completed", "failed", "cancelled"];

export type RunSource = "app" | "admin";

export interface CreateRunRequest {
  question: string;
  image_id?: string | null;
  model?: string;
  tools?: string[];
  max_steps?: number;
  max_time?: number;
  share_verifier_feedback?: boolean;
  source?: RunSource;
}

export interface RunSummary {
  id: string;
  status: RunStatus;
  question: string;
  image_id: string | null;
  image_url: string | null;
  model: string;
  tools: string[];
  max_steps: number;
  max_time: number;
  source: RunSource;
  created_at: string;
  started_at: string | null;
  finished_at: string | null;
  current_step: number;
  current_role: string | null;
  step_count: number;
  message_count: number;
  answer_preview: string | null;
  error: string | null;
  usage: UsageTotals;
}

export type Team = "User" | "Planner" | "Executor" | "System";

export type MessageKind =
  | "query"
  | "analysis"
  | "action"
  | "command"
  | "result"
  | "verification"
  | "routing"
  | "final_output"
  | "direct_output"
  | "cancelled"
  | "error"
  | (string & {});

/** `data` of a "routing" message from the Tool Router (sent when more than 16 tools are picked). */
export interface RoutingData {
  /** The shortlisted tool names. */
  tools: string[];
  method: "model" | "keywords";
  reason: string;
  /** How many tools were picked before routing. */
  from: number;
  /** How many tools the shortlist kept. */
  to: number;
}

export interface RunMessage {
  index: number;
  step: number;
  sender: string;
  recipient: string;
  team: Team;
  kind: MessageKind;
  content: string;
  data: Record<string, unknown>;
  timestamp: number; // Unix seconds
  files: string[];
}

export interface MemoryAction {
  tool_name: string;
  sub_goal: string;
  command: string;
  result: unknown;
}

export interface RunDetail extends RunSummary {
  messages: RunMessage[];
  query_analysis: string | null;
  final_output: string | null;
  direct_output: string | null;
  memory: Record<string, MemoryAction>;
  execution_time: number | null;
  usage_by_model: Record<string, UsageTotals>;
  /** The Tool Router's shortlist; empty (or missing) when the router did not run. */
  routed_tools?: string[];
}

export interface RunList {
  items: RunSummary[];
  total: number;
}

export interface RunListQuery {
  limit?: number;
  offset?: number;
  status?: RunStatus | "";
  q?: string;
}

// ---------------------------------------------------------------- admin
export interface AdminStatus {
  setup_required: boolean;
  password_from_env: boolean;
}

export type SecretName = "OPENAI_API_KEY" | "NCBI_API_KEY" | "GITHUB_TOKEN" | "STACKEXCHANGE_KEY";

export interface SecretStatus {
  name: SecretName;
  label: string;
  description: string;
  required: boolean;
  configured: boolean;
  source: "settings" | "environment" | null;
  masked: string | null;
  updated_at: string | null;
  docs_url: string;
  last_test: { ok: boolean; message: string; at: string } | null;
}

export interface KeyTestResult {
  ok: boolean;
  message: string;
  latency_ms: number;
  models: string[];
}

export interface ModelPrice {
  input_per_million: number;
  output_per_million: number;
}

export interface AdminSettings {
  app_name: string;
  default_model: string;
  allowed_models: string[];
  default_tools: string[];
  /** Tools runs may not use; the admin can still try them and use them in jobs. */
  disabled_tools: string[];
  max_steps_default: number;
  max_steps_cap: number;
  max_time_default: number;
  max_time_cap: number;
  tool_timeout: number;
  max_concurrent_runs: number;
  share_verifier_feedback: boolean;
  user_access: UserAccess;
  access_code_set: boolean;
  pricing: Record<string, ModelPrice>;
}

export type AdminSettingsPatch = Partial<Omit<AdminSettings, "access_code_set">> & {
  access_code?: string;
};

export interface ToolRunRequest {
  arguments: Record<string, unknown>;
  image_id?: string | null;
  model?: string;
}

export interface ToolRunResult {
  ok: boolean;
  result: unknown;
  error: string | null;
  elapsed_ms: number;
  files: string[];
}

export interface UsageReport {
  totals: UsageTotals;
  by_model: (UsageTotals & { model: string })[];
  by_day: {
    date: string;
    runs: number;
    calls: number;
    prompt_tokens: number;
    completion_tokens: number;
    cost_usd: number;
  }[];
  runs: {
    total: number;
    completed: number;
    failed: number;
    cancelled: number;
    running: number;
    queued: number;
  };
  avg_steps: number;
  avg_duration_s: number;
  tool_usage: { tool: string; count: number }[];
}

// ---------------------------------------------------------------- benchmarks & jobs
export type BenchmarkTaskName = "gameof24" | "medqa" | "mmlu-pro";
export type BenchmarkMethod = "zero_shot" | "cot" | "octotools" | "gpt_functions";

export interface BenchmarkTask {
  task: BenchmarkTaskName;
  title: string;
  description: string;
  num_validation: number;
  num_test: number;
  official_tools: string[];
}

export interface BenchmarkJobRequest {
  kind: "benchmark";
  task: string;
  method: BenchmarkMethod;
  split: "validation" | "test";
  n: number;
  model?: string;
  tools?: string[];
  workers?: number;
  max_steps?: number;
  max_time?: number;
}

export interface OptimizeJobRequest {
  kind: "optimize";
  task: string;
  candidates: string[];
  base_tools?: string[];
  n: number;
  model?: string;
  workers?: number;
  max_steps?: number;
  max_time?: number;
}

export type CreateJobRequest = BenchmarkJobRequest | OptimizeJobRequest;

export type JobStatus = "queued" | "running" | "completed" | "failed" | "cancelled";

export interface Job {
  id: string;
  kind: "benchmark" | "optimize";
  status: JobStatus;
  params: Record<string, unknown>;
  created_at: string;
  started_at: string | null;
  finished_at: string | null;
  progress: { done: number; total: number };
  accuracy: number | null;
  error: string | null;
  usage: UsageTotals;
}

export interface JobDetail extends Job {
  results: { pid: string; correct: boolean | null; answer_preview: string | null; error: string | null }[];
  summary: Record<string, unknown> | null;
  log: string[];
}
