# Tooler web API (contract)

The web server (`tooler serve`, package `tooler/server/`) exposes the agent
framework over HTTP for two browser apps built from `web/`:

| App | URL | Who |
|---|---|---|
| User app | `/` (routes `/`, `/runs/:id`, `/history`, `/tools`, `/about`) | Anyone allowed to start runs |
| Admin app | `/admin/` (routes under `/admin/...`) | The operator: API keys, settings, workflows, benchmarks |

All API routes live under `/api`. Request and response bodies are JSON unless
stated otherwise. Timestamps are ISO 8601 strings in UTC (`2026-12-16T10:00:00Z`)
except `Message.timestamp`, which is Unix seconds (float), as produced by the
framework. The TypeScript mirror of every type below is
`web/src/shared/types.ts`, and `web/src/shared/api.ts` is the client. **Keep the
three in sync.**

## Conventions

### Errors

Every error response, including validation errors, has this body:

```json
{ "error": { "code": "no_api_key", "message": "No OpenAI API key is configured. Ask the admin to add one." } }
```

| HTTP | `code` examples |
|---|---|
| 400 | `bad_request`, `no_api_key`, `unknown_model`, `unknown_tool`, `invalid_image`, `not_available` (not offered on this hosting, e.g. jobs on Vercel) |
| 401 | `unauthorized` (missing/invalid/expired token), `invalid_password`, `invalid_access_code`, `invalid_setup_code` |
| 403 | `forbidden` (valid token, wrong role) |
| 404 | `not_found` |
| 409 | `conflict` (e.g. setup already done, run already finished) |
| 413 | `too_large` |
| 422 | `validation_error` (message summarises the first problem) |
| 429 | `rate_limited` (too many login attempts) |
| 500 | `internal_error` |
| 503 | `unavailable` (Vercel deployment without a Blob store) |

### Authentication

Tokens are sent as `Authorization: Bearer <token>`. Endpoints that browsers load
directly (`<img src>`, file downloads, the event stream) also accept
`?token=<token>`.

Two roles:

* **admin** — obtained from `/api/admin/setup` or `/api/admin/login`. An admin
  token is accepted everywhere a user token is.
* **user** — needed only when the admin sets `user_access` to `"code"`. Then the
  user app exchanges the shared access code at `/api/auth/user`. When
  `user_access` is `"open"` (the default) user endpoints need no token.

Tokens are HMAC-signed with a secret stored in the data directory, carry their
role and expiry (admin 12 h, user 7 days), and survive restarts. Changing the
admin password invalidates admin tokens; changing the access code invalidates
user tokens.

**First run.** Until an admin password exists, the server prints a one-time
setup code to the console at startup (and writes it to
`<data dir>/setup_code.txt`, mode 0600), e.g.

```
Tooler admin setup: open http://127.0.0.1:8000/admin/setup?code=7KQ2-M9XD
```

The admin app's setup screen reads `?code=` from the URL (or the admin types
it). If `TOOLER_ADMIN_PASSWORD` is set in the environment, that is the admin
password and setup is not required.

### Data directory

`TOOLER_HOME` (default `./.tooler_data`) holds `settings.json` (mode 0600, holds
secrets), `secret.key`, `runs/<run_id>/run.json` (+ tool output files in
`runs/<run_id>/cache/`), `uploads/`, `jobs/<job_id>/`.

Secrets entered in the admin app are stored in `settings.json` and exported to
the process environment (`OPENAI_API_KEY`, `NCBI_API_KEY`, `GITHUB_TOKEN`, `STACKEXCHANGE_KEY`) so the framework
picks them up. A stored value overrides a value that came from the
environment/.env; deleting the stored value falls back to the environment.
**Secret values are never returned by the API** — only a masked form such as
`sk-…Xy9Z` (first 3 + last 4 characters).

---

## Public and user endpoints

### `GET /api/health` (public)

```json
{ "ok": true, "version": "0.1.0", "hosting": { "name": "server", "jobs": true, "max_time": null } }
```

`hosting` says where the server runs. `"server"` is `tooler serve`. On Vercel it
is `{ "name": "vercel", "jobs": false, "max_time": 195 }`: background jobs
(benchmarks, toolset optimization) are not available, and a run's `max_time`
is at most `max_time` seconds (the function's time limit minus a margin).

### `GET /api/config` (public)

Everything the user app needs to render the composer. Contains no secrets.

```ts
PublicConfig {
  app_name: string                 // "Tooler"
  version: string
  api_key_configured: boolean      // an OpenAI key is available (settings or env)
  user_access: "open" | "code"
  admin_setup_required: boolean
  default_model: string
  models: string[]                 // models users may pick (admin's allowed list)
  default_tools: string[]          // tools enabled by default in the composer
  tools: ToolSummary[]             // every known tool (also unavailable ones)
  limits: Limits
  share_verifier_feedback: boolean // default for the extension flag
  python_runner: "sandbox" | "local" // where Python_Code_Generator_Tool runs code: OpenAI's code
                                     // interpreter (server default; always on Vercel) or this server
}
ToolSummary { name, description, available: boolean, unavailable_reason: string|null,
              load_with_all: boolean, requires_llm: boolean, accepts_image: boolean,
              disabled_by_admin: boolean }
Limits { max_steps_default: number, max_steps_cap: number,
         max_time_default: number, max_time_cap: number }
```

`accepts_image` is true when the tool card's `input_types` has an `image` key.
A tool in the admin's `disabled_tools` has `available: false`,
`disabled_by_admin: true` and `unavailable_reason: "Turned off by the admin"`;
runs cannot use it.

### `POST /api/auth/user` (public)

Body `{ "access_code": "..." }` → `{ "token": "...", "role": "user", "expires_at": "..." }`.
When `user_access` is `"open"` it returns a token anyway (so clients can call it
unconditionally). Wrong code → 401 `invalid_access_code`. Rate limited per IP.

### `GET /api/tools` (user)

`ToolCard[]` — full tool cards for the Tools page:

```ts
ToolCard extends ToolSummary {
  version: string
  input_types: Record<string, string>
  output_type: string
  demo_commands: { command: string, description: string }[]
  user_metadata: Record<string, unknown> | null
  enabled_by_default: boolean
}
```

### `GET /api/examples` (user)

Ready-made tasks for the composer gallery.

```ts
Example { id: string, title: string, question: string, category: string,
          image_id: string | null, image_url: string | null, tools: string[] | null }
```

Bundled examples include the paper's baseball counting image
(`image_id: "example-baseball"`), plus text tasks (Game of 24, an arXiv/Wikipedia
lookup, a medical question, a quick calculation with the Python tool). `image_id`
values starting with `example-` can be passed straight to `POST /api/runs`.
An example's `tools` leaves out tools that are unavailable right now (for
instance turned off by the admin); `null` means "use the defaults".

### `GET /api/examples/{image_id}/image` (user, `?token=` allowed)

The bundled example image.

### `POST /api/uploads` (user)

`multipart/form-data` with one field `file`. PNG, JPEG, GIF, WEBP or BMP, at most
10 MB (413 `too_large`), verified with Pillow (400 `invalid_image`).

```ts
Upload { id: string, filename: string, url: string, width: number, height: number,
         size_bytes: number }
```

`url` is `/api/uploads/{id}` (GET, user, `?token=` allowed).

### `POST /api/runs` (user)

Starts the agent workflow (paper Figure 2) in the background.

```ts
CreateRunRequest {
  question: string                 // 1..8000 chars, required
  image_id?: string | null         // an upload id or an "example-..." id
  model?: string                   // default: settings.default_model; must be in models
  tools?: string[]                 // default: settings.default_tools; each must be available
  max_steps?: number               // default limits.max_steps_default, clamped to 1..max_steps_cap
  max_time?: number                // seconds; default limits.max_time_default, clamped to 10..max_time_cap
  share_verifier_feedback?: boolean
  source?: "app" | "admin"         // where the run was started (for the admin's run list); default "app"
}
```

→ `201 RunSummary`. 400 `no_api_key` when no OpenAI key is configured.
Runs execute in a worker pool of `max_concurrent_runs`; extra runs wait with
status `queued`.

### `GET /api/runs?limit=50&offset=0&status=&q=` (user)

`{ "items": RunSummary[], "total": number }`, newest first. `status` filters by
one status; `q` searches the question text (case-insensitive substring).

```ts
RunStatus = "queued" | "running" | "completed" | "failed" | "cancelled"
RunSummary {
  id: string
  status: RunStatus
  question: string
  image_id: string | null          // the upload or example id the run used (reusable in POST /api/runs)
  image_url: string | null
  model: string
  tools: string[]
  max_steps: number
  max_time: number
  source: "app" | "admin"
  created_at: string
  started_at: string | null
  finished_at: string | null
  current_step: number             // step the agents are on (0 = planning)
  current_role: string | null      // sender of the latest message while running, e.g. "Command Executor"
  step_count: number               // steps taken so far / in total
  message_count: number
  answer_preview: string | null    // first ~300 chars of direct_output (else final_output)
  error: string | null
  usage: UsageTotals
}
UsageTotals { calls: number, prompt_tokens: number, completion_tokens: number, cost_usd: number }
```

### `GET /api/runs/{id}` (user)

```ts
RunDetail extends RunSummary {
  messages: RunMessage[]
  query_analysis: string | null
  final_output: string | null      // markdown
  direct_output: string | null     // markdown
  memory: Record<string, { tool_name: string, sub_goal: string, command: string, result: unknown }>
  execution_time: number | null
  usage_by_model: Record<string, UsageTotals>
}
RunMessage {
  index: number                    // 0-based position in the conversation
  step: number
  sender: string                   // "User", "Query Analyzer", "Action Predictor", "Command Generator",
                                   // "Command Executor", "Context Verifier", "Solution Summarizer", "System"
  recipient: string
  team: "User" | "Planner" | "Executor" | "System"
  kind: string                     // query | analysis | action | command | result | verification |
                                   // final_output | direct_output | cancelled | error
  content: string
  data: Record<string, unknown>    // e.g. action: {tool_name, sub_goal, context, justification};
                                   // command: {tool_name, analysis, explanation, command};
                                   // result: {tool_name}; verification: {conclusion: "STOP"|"CONTINUE", analysis}
  timestamp: number                // Unix seconds
  files: string[]                  // URLs of images the tool produced in this step (result messages)
}
```

Server folders in agent output (messages, memory, answers) are shown with short
labels: the data directory as `tooler-data/` and the bundled examples as
`examples/`. The agents themselves work with the real paths.

When a run fails, the server appends a message from `"System"` to `"User"` with
kind `error`. When cancelled, the framework's own `cancelled` message is the
last one.

### `GET /api/runs/{id}/events?after=-1` (user, `?token=` allowed) — Server-Sent Events

Replays messages with `index > after`, then streams live until the run ends.
Content type `text/event-stream`. Events:

| `event:` | `data:` (JSON) | When |
|---|---|---|
| `message` | `RunMessage` | each agent message |
| `status` | `RunSummary` | status change, new step, usage update |
| `done` | `RunSummary` | the run finished (any terminal status); the server then closes the stream |

Every event has `id: <message index>` for `message` events. A comment line
`: ping` is sent every 15 s. If the run is already finished the server replays
the remaining messages, sends `done` and closes. Clients reconnect with
`after=<last index seen>`.

### `POST /api/runs/{id}/cancel` (user)

→ `RunSummary`. Queued runs are cancelled at once; running runs stop before the
next agent turn. 409 `conflict` if already finished.

### `GET /api/runs/{id}/files/{path}` (user, `?token=` allowed)

Serves a file the tools wrote for this run (zoomed patches, detected-object
crops). Paths are confined to the run's directory (404 otherwise).

### `GET /api/runs/{id}/transcript.md` (user, `?token=` allowed)

The agent conversation as Markdown (`Content-Disposition: attachment`).

### `DELETE /api/runs/{id}` (admin)

→ 204. Deletes the run and its files. 409 if it is still running (cancel first).

---

## Admin endpoints

### `GET /api/admin/status` (public)

```json
{ "setup_required": true, "password_from_env": false }
```

### `POST /api/admin/setup` (public, only while setup is required)

Body `{ "setup_code": "7KQ2-M9XD", "password": "at least 8 chars" }` →
`AuthToken { token, role: "admin", expires_at }`. 409 if already set up,
401 `invalid_setup_code`, 422 if the password is shorter than 8 characters.

### `POST /api/admin/login` (public)

Body `{ "password": "..." }` → `AuthToken`. 401 `invalid_password`, 429 after
repeated failures.

### `GET /api/admin/me` (admin)

`{ "role": "admin", "expires_at": "..." }` — lets the app check a stored token.

### `POST /api/admin/password` (admin)

Body `{ "current_password": "...", "new_password": "..." }` → new `AuthToken`
(old admin tokens stop working). Not available (409) when the password comes
from `TOOLER_ADMIN_PASSWORD`.

### Secrets — `GET /api/admin/secrets` (admin)

```ts
SecretStatus {
  name: "OPENAI_API_KEY" | "NCBI_API_KEY" | "GITHUB_TOKEN" | "STACKEXCHANGE_KEY"
  label: string                    // "OpenAI API key", "NCBI (PubMed) API key"
  description: string              // what it is for and where to get it (free for NCBI)
  required: boolean                // true for OPENAI_API_KEY
  configured: boolean
  source: "settings" | "environment" | null
  masked: string | null            // "sk-…Xy9Z"
  updated_at: string | null
  docs_url: string                 // where to create the key
  last_test: { ok: boolean, message: string, at: string } | null
}
```

→ `SecretStatus[]`

### `PUT /api/admin/secrets/{name}` (admin)

Body `{ "value": "sk-...", "validate": true }`. With `validate` (default true,
OpenAI only) the key is checked with a `models.list` call first; a rejected key
returns 400 `invalid_api_key` and is not saved. → `SecretStatus`.

### `DELETE /api/admin/secrets/{name}` (admin)

Removes the stored value (falls back to the environment). → `SecretStatus`.

### `POST /api/admin/secrets/OPENAI_API_KEY/test` (admin)

Tests the active OpenAI key.

```ts
KeyTestResult { ok: boolean, message: string, latency_ms: number,
                models: string[] }   // chat-capable model ids the key can use (gpt-*, o*), sorted
```

### Settings — `GET /api/admin/settings` / `PATCH /api/admin/settings` (admin)

`PATCH` takes any subset of the writable fields and returns the full object.

```ts
AdminSettings {
  app_name: string
  default_model: string            // must be in allowed_models
  allowed_models: string[]         // non-empty
  default_tools: string[]          // known tool names
  disabled_tools: string[]         // tools runs may not use (admin "try it" and jobs still can);
                                   // default ["Python_Code_Generator_Tool"]: it runs model-written code on
                                   // the server, which can read any file the server can
  max_steps_default: number        // paper: 10
  max_steps_cap: number            // 1..50
  max_time_default: number         // paper: 300 (seconds)
  max_time_cap: number             // 10..3600
  tool_timeout: number             // seconds per tool call, 5..600
  max_concurrent_runs: number      // 1..16
  share_verifier_feedback: boolean
  user_access: "open" | "code"
  access_code_set: boolean         // read-only
  access_code?: string             // write-only, min 4 chars; required to switch to "code" if none is set
  pricing: Record<string, { input_per_million: number, output_per_million: number }>  // USD, for cost estimates
}
```

Defaults: `default_model` = `TOOLER_MODEL` env or `gpt-4o`; `allowed_models` =
`["gpt-4o", "gpt-4o-mini", "gpt-4.1", "gpt-4.1-mini", "o4-mini", "gpt-6-luna"]`; `default_tools`
= every tool with `load_with_all`.

### `POST /api/admin/tools/{name}/run` (admin)

Runs one tool directly, outside the agent loop — the "try it" button. Works
for tools in `disabled_tools` too. Output images are served from
`GET /api/admin/tool-runs/{id}/files/{path}` (admin, `?token=` allowed).

Body `{ "arguments": { ... }, "image_id": "optional upload or example id", "model": "optional" }`.
If `image_id` is given, `arguments.image` is set to that image's path.
→ `{ ok: boolean, result: unknown, error: string | null, elapsed_ms: number, files: string[] }`.

### `GET /api/admin/usage?days=30` (admin)

Aggregated over stored runs and jobs.

```ts
UsageReport {
  totals: UsageTotals
  by_model: (UsageTotals & { model: string })[]
  by_day: { date: string /* YYYY-MM-DD */, runs: number, calls: number, prompt_tokens: number,
            completion_tokens: number, cost_usd: number }[]   // one entry per day in range, zero-filled
  runs: { total: number, completed: number, failed: number, cancelled: number, running: number, queued: number }
  avg_steps: number
  avg_duration_s: number
  tool_usage: { tool: string, count: number }[]               // tool calls across runs, descending
}
```

### Benchmarks and toolset optimization (admin)

`GET /api/admin/benchmarks` → `BenchmarkTask[]`

```ts
BenchmarkTask { task: "gameof24" | "medqa" | "mmlu-pro", title: string, description: string,
                num_validation: number, num_test: number, official_tools: string[] }
```

`POST /api/admin/jobs` — start a background job:

```ts
CreateJobRequest =
  | { kind: "benchmark", task: string, method: "zero_shot" | "cot" | "octotools" | "gpt_functions",
      split: "validation" | "test", n: number /* 1..200 */, model?: string, tools?: string[],
      workers?: number /* 1..8, default 2 */, max_steps?: number, max_time?: number }
  | { kind: "optimize", task: string, candidates: string[], base_tools?: string[],
      n: number /* 1..100 */, model?: string, workers?: number, max_steps?: number, max_time?: number }
```

→ `201 Job`, or 400 `not_available` when `hosting.jobs` is false (Vercel).

```ts
JobStatus = "queued" | "running" | "completed" | "failed" | "cancelled"
Job {
  id: string, kind: "benchmark" | "optimize", status: JobStatus, params: Record<string, unknown>,
  created_at: string, started_at: string | null, finished_at: string | null,
  progress: { done: number, total: number }
  accuracy: number | null          // benchmark: percent correct; optimize: accuracy of the chosen toolset
  error: string | null
  usage: UsageTotals
}
JobDetail extends Job {
  results: { pid: string, correct: boolean | null, answer_preview: string | null, error: string | null }[]
  summary: Record<string, unknown> | null   // benchmark summary.json / optimizer report (without per-run outputs)
  log: string[]                             // human-readable progress lines, newest last
}
```

`GET /api/admin/jobs` → `Job[]` (newest first) · `GET /api/admin/jobs/{id}` →
`JobDetail` · `POST /api/admin/jobs/{id}/cancel` → `Job` (stops after examples
in flight finish). Clients poll every 2 s while a job runs.

---

## Static files and SPA routing

The server serves the built apps from `tooler/server/static/` (built by
`npm run build` in `web/`):

* `/admin`, `/admin/` and any `/admin/<path>` without a file extension →
  `static/admin/index.html`
* any other non-`/api` path without a file extension → `static/index.html`
* `/assets/...` and other files → served from `static/`

If `static/` has not been built, `/` returns a short HTML page explaining how to
build the frontend. In development, run Vite (`npm run dev`, port 5173), which
proxies `/api` to `http://127.0.0.1:8000`.
