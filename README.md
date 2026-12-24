# tooler-call: OctoTools, reimplemented with only an OpenAI key

A working reimplementation of **OctoTools** ([Lu et al., 2025](https://arxiv.org/abs/2502.11271),
Stanford, ACL 2026): a training-free multi-agent framework where a **planner**
and an **executor** use a toolbox of standardized **tool cards** to solve
complex reasoning tasks step by step.

Every tool runs on **an OpenAI API key plus free public APIs** (Wikipedia,
arXiv, PubMed, Nature, the open web). Nothing needs a paid search key or a GPU.

- `docs/PAPER_NOTES.md`: what the paper implements, component by component, and where each piece lives here.
- `docs/RESULTS.md`: what this implementation measured.
- `tooler serve`: a web app to run the agents and watch them talk, plus an admin console for keys, settings, workflows and benchmarks.
- `notebooks/from_prompt_to_harness.ipynb`: a hands-on notebook for Google Colab built around a Student Attendance Management System (SQLite, roles, the 75% rule): from a first API call to a harness that runs the system, fixes its code and warns students, using 14 tools including read-only SQL, a model-made tool and an MCP notice service ([open in Colab](https://colab.research.google.com/github/ammarkarimi/tooler-call/blob/claude/optimistic-dijkstra-pkzoca/notebooks/from_prompt_to_harness.ipynb)).

## How it works

The agents talk to each other the way people on a team hand off work. This is
a real run (`examples/runs/baseball_conversation.md`), the same example as
Figure 3 of the paper:

```
🧑 User → Query Analyzer:               How many baseballs are there? (image: baseball.png)
🔍 Query Analyzer → Action Predictor:   plan: count objects; Object_Detector_Tool, Image_Captioner_Tool ...
🎯 Action Predictor → Command Generator: Please use Object_Detector_Tool to detect baseballs in baseball.png
📝 Command Generator → Command Executor: Object_Detector_Tool with [{"image": ".../baseball.png", "labels": ["baseball"]}]
🛠️ Command Executor → Context Verifier:  20 detections, each with a box and a saved crop
🤖 Context Verifier → Action Predictor:  Not done yet: the detector can miss objects, verify the count (CONTINUE)
🎯 Action Predictor → Command Generator: Please use Image_Captioner_Tool to cross-check the count
🛠️ Command Executor → Context Verifier:  "four blue buckets, each containing five baseballs"
🤖 Context Verifier → Solution Summarizer: both tools agree (STOP)
🐙 Solution Summarizer → User:           There are 20 baseballs in the image.
```

```
query ─► Query Analyzer ─► ┌─► Action Predictor ─► Command Generator ─► Command Executor ─┐
         (Planner)         │     (Planner)             (Executor)          (runs the tool)  │
                           └──────── CONTINUE ◄── Context Verifier (Planner) ◄──────────────┘
                                                       │ STOP
                                                       ▼
                                             Solution Summarizer (Planner) ─► answer
```

**Tool router.** The paper's planner reads every enabled tool card in each of
its prompts. That works for a dozen tools, but Tooler has 93 (more are being
added; see [docs/EXTRA_TOOLS.md](docs/EXTRA_TOOLS.md)). When a run has
more than 16 tools enabled, a 🧭 Tool Router goes first
(`tooler/router.py`). It shows the model one line per tool (name, category and
first sentence) and keeps up to 12 tools that fit the query, plus the
Generalist. The planner then works with only those cards. If that model call
fails, a keyword match picks the tools instead. The shortlist appears in the
conversation and in the run's `routed_tools`. Smaller toolsets, such as the
paper's experiments, skip the router. Pass `route_tools=False` to
`construct_solver` to turn it off.

## Setup

```bash
pip install -r requirements.txt        # or: pip install -e .
cp .env.example .env                   # then put your key in OPENAI_API_KEY
```

## Web app and admin console

```bash
pip install -e .                       # installs the `tooler` command, FastAPI and uvicorn
tooler serve                           # http://127.0.0.1:8000  (admin console: /admin/)
```

On first start the server prints a one-time setup link, for example
`http://127.0.0.1:8000/admin/setup?code=7KQ2-M9XD` (the code is also in
`.tooler_data/setup_code.txt`). Open it, choose an admin password, and the
console walks you through adding your OpenAI API key and running a first
workflow.

- **App** (`/`): ask a question (optionally with an image), pick the model and
  tools, and watch the agents talk in a live team chat: the plan, each tool
  call and result (with any images the tools produced), the verifier's
  CONTINUE/STOP calls, and the final answer. Also run history, the tool cards,
  and a short explainer.
- **Admin** (`/admin/`): API keys (OpenAI, plus optional free keys for
  PubMed and GitHub), start workflows and watch them live, every run with its full trace,
  turn tools on or off and try each one by hand, run the paper's benchmarks and
  toolset optimization, token use and estimated cost, models, limits, and who
  may use the app (open, or a shared access code).

The web server runs the Python tool's code in OpenAI's hosted code
interpreter, a sandbox on OpenAI's side with no internet access. Code written
by the model therefore never runs on your server and cannot read its files or
stored keys, so the tool is on by default. Each run that uses it starts one
sandbox session, billed by OpenAI (about $0.03 per session at the time of
writing, plus tokens). To run the code on the server instead, as the library
and CLI do, set `TOOLER_PYTHON_RUNNER=local`; the tool is then off for web
runs until you turn it on under **Tools**, because that code could read
everything the server can. Any tool can be switched off under **Tools**; the
admin can still try it by hand and use it in benchmarks.

Keys are stored in `.tooler_data/settings.json` (file mode 0600) and never sent
back to the browser; the API only returns a masked form. A key in `.env` or the
environment works too, and a key saved in the admin console takes precedence.
The server listens on 127.0.0.1 by default. If you expose it
(`--host 0.0.0.0`), set an access code in Settings so strangers cannot spend
your OpenAI credit, and put it behind HTTPS.

The HTTP API is documented in `docs/API.md`. The frontend source is in `web/`
(React + TypeScript + Vite). The built files are committed in
`tooler/server/static/`, so you need Node only to change the frontend:

```bash
cd web && npm install
npm run dev                            # http://localhost:5173, proxies /api to the server on :8000
npm run build                          # writes tooler/server/static/
```

### Host it on Vercel

The repository deploys to Vercel as a Python (FastAPI) project: `vercel.json`
and `[tool.vercel]` in `pyproject.toml` point Vercel at
`tooler/server/hosted.py`, and the built web apps are served by the same
function.

1. Import the repository in Vercel (framework preset: FastAPI).
2. Under **Storage**, create a **Blob** store with **private** access and
   connect it to the project. Vercel then sets `BLOB_READ_WRITE_TOKEN`.
   Function instances only have a temporary disk, so settings, keys, runs and
   uploads live in this store, and every instance sees the same data.
3. Optional: set `TOOLER_SETUP_CODE` (the admin setup code; else one is
   created and stored in the Blob store) and `TOOLER_BLOB_PREFIX` (the folder
   in the store, default `tooler/`; give preview deployments their own, such as
   `preview/`, so they never touch production data).
4. Deploy, open `https://<your-app>/admin/setup?code=<setup code>`, choose a
   password, and add your OpenAI key under **API keys**.

What is different on Vercel:

- A function may run for at most 300 seconds (`maxDuration` in `vercel.json`).
  Runs are therefore capped at 195 seconds and tool calls at 60 seconds; the
  admin console shows these limits. A run keeps working after the page that
  started it closes, and is stopped with a clear message before the time
  limit. If you change `maxDuration`, set `TOOLER_MAX_DURATION` to match.
- The Python tool always uses the OpenAI sandbox there (`TOOLER_PYTHON_RUNNER`
  is ignored), since local code could read `BLOB_READ_WRITE_TOKEN`.
- Benchmarks and toolset optimization take far longer than that, so they are
  turned off there. Run them on your own machine with `tooler serve` or
  `tooler benchmark`.
- The Blob store's free quota (Hobby plan) is ample for settings and run
  records; images produced by tools count toward it. Deleting a run deletes
  its files from the store.

## Command line

```bash
# Ask anything. Uses every tool except the Python one, which you add by name.
python -m tooler solve "How many baseballs are there?" --image data/images/baseball.png

python -m tooler solve "Find the arXiv paper that introduced OctoTools and the average gain it reports over GPT-4o." \
    --tools all --transcript conversation.md --out run.json

python -m tooler solve "Using the numbers [4, 9, 10, 13], create an expression that equals 24." \
    --tools Python_Code_Generator_Tool,Generalist_Solution_Generator_Tool --model gpt-4o-mini

python -m tooler tools                 # list tool cards and which tools are available
```

From Python:

```python
from tooler import construct_solver

solver = construct_solver(llm_engine_name="gpt-4o", enabled_tools=["all"])
result = solver.solve("What is the color of the car?", image_path="data/images/car.png")
print(result["direct_output"])          # concise answer
print(result["final_output"])           # detailed, step-by-step write-up
print(result["transcript_markdown"])    # the agents' conversation
```

`result` also contains `query_analysis`, `memory` (each step's tool, sub-goal,
command and result), `conversation`, `step_count`, `execution_time` and token
`usage`.

Main options (`construct_solver` and the CLI): `llm_engine_name` / `--model`
(default `gpt-4o`, the paper's model), `enabled_tools` / `--tools`,
`max_steps` (10) and `max_time` (300 s), the paper's budgets,
`output_types` (`base`, `final`, `direct`), and
`share_verifier_feedback` / `--share-feedback` (off by default; see the notes).

## Tools

| Tool | Backend | vs. official |
|---|---|---|
| Generalist_Solution_Generator_Tool | OpenAI | same (the paper's base tool) |
| Python_Code_Generator_Tool | OpenAI + local Python process, or OpenAI's code interpreter sandbox (web server) | same; isolated process or sandbox, must be enabled by name |
| Image_Captioner_Tool | OpenAI vision | same |
| Relevant_Patch_Zoomer_Tool | OpenAI vision + Pillow | same |
| Text_Detector_Tool | OpenAI vision | replaces EasyOCR (approximate boxes) |
| Object_Detector_Tool | OpenAI vision + Pillow | replaces Grounding DINO (approximate boxes) |
| Web_Search_Tool | OpenAI web search | replaces Google_Search_Tool (no Google key needed) |
| Wikipedia_Knowledge_Searcher_Tool | Wikipedia API | same |
| ArXiv_Paper_Searcher_Tool | arXiv API | same |
| Pubmed_Search_Tool | NCBI E-utilities | same |
| Nature_News_Fetcher_Tool | nature.com | same |
| URL_Text_Extractor_Tool | HTTP | same, and refuses internal addresses |
| GitHub_Tool | GitHub REST API + archive download, OSV.dev, OpenAI | new: repository audits, pull request reviews and GitHub questions |
| Code_Runner_Tool | OpenAI code interpreter sandbox | new: run and test code in 7 languages, or a repository's tests (opt-in) |
| Package_Intelligence_Tool | deps.dev, OSV.dev, endoflife.date (free, no keys) | new: package versions, vulnerabilities, licenses, maintenance, end of life (opt-in) |
| Static_Analysis_Tool | Ruff (runs on the server; reads code, never runs it) | new: bug and security checks for Python (opt-in) |
| StackOverflow_Search_Tool | Stack Exchange API (free) | new: questions and answers for errors and how-tos (opt-in) |
| Diagram_Generator_Tool | OpenAI + Kroki (free), or Graphviz in the OpenAI sandbox | new: architecture, flow, sequence, ER and other diagrams as PNG (opt-in) |

The software engineering tools marked opt-in are not part of `all`: name them in
the toolbox, pick them for a run in the web app, or turn them on by default on
the admin console's **Tools** page.

### Extra tools

75 more opt-in tools sit in `tooler/tools/extra/`, three per module. They cover
software engineering, packages, security, the web, research, world data,
finance, weather, math and text, and 33 more are being written. None needs an
API key. The web app groups them by category, and the tool router shortlists
them per query. [docs/EXTRA_TOOLS.md](docs/EXTRA_TOOLS.md) lists every tool and
what was checked live.

### GitHub_Tool

A GitHub specialist the planner can call like any other tool. It reads public
repositories and needs no GitHub key.

- **Audit** (`mode="audit"`, or a request such as "find the flaws in this
  repo"): downloads the repository once as an archive (no API requests), then
  runs automated checks: leaked secrets (shown masked), risky GitHub Actions
  workflows (pull-request code run with secrets, script injection, unpinned
  actions, missing permissions), Dockerfiles, about 40 code patterns across
  Python, JavaScript, PHP, Go, Java, Ruby, C and shell, project hygiene
  (license, tests, CI, README), and known vulnerabilities in pinned
  dependencies from lockfiles (via OSV.dev). An AI review then dismisses false
  alarms it can rule out and adds problems it can quote from the code;
  claims whose quoted code is not in the file are dropped. The result is a
  Markdown report sorted by severity, with links to the exact lines.
- **Review** (`mode="review"`, or a request with a pull request URL or
  "PR #123" and a word such as review, check or safe to merge): reads the pull
  request, its diff and the CI results for its head commit; runs the audit's
  checks, Ruff and an OSV.dev lookup of newly added or upgraded dependencies,
  keeping only what falls on the changed lines; then an AI review of the
  change with the surrounding code (quoted code is verified) gives a verdict:
  approve, comment or request changes. About five GitHub API requests; the
  changed files are read from raw.githubusercontent.com.
- **Ask** (any other request): an agent with 22 read-only functions:
  repository facts, file listing, reading and searching code, issues, pull
  requests and their diffs, commits, comparing refs, releases, Actions runs,
  contributors, branches, and searching GitHub for repositories, issues and
  users.

```python
from tooler.tools.github import GitHub_Tool
tool = GitHub_Tool(model_string="gpt-4o")
print(tool.execute(query="Find security flaws", repo="owner/name")["answer"])
print(tool.execute(query="What changed in the latest release?", repo="https://github.com/owner/name")["answer"])
print(tool.execute(query="Review https://github.com/owner/name/pull/42")["answer"])
```

Settings (environment variables, all optional):

| Variable | Effect |
|---|---|
| `GITHUB_TOKEN` | Raises GitHub's limit from 60 to 5,000 API requests an hour and enables code search across GitHub. Use a fine-grained token with read-only access to public repositories. It can also be added in the admin console under **API keys**. |
| `TOOLER_GITHUB_REVIEW_MODEL` | Model for the AI review in audits and pull request reviews (default `gpt-5.4-mini`; `run` uses the run's model). If the key cannot use it, the run's model is used. |
| `TOOLER_GITHUB_ALLOW_PRIVATE` | `1` lets the tool read private repositories the token can see. Leave it off on a shared server: anyone who can start a run could read them. |

The tool cannot create issues, comment, merge or push; asked to, it drafts the
text instead.

### Software engineering tools

All five are opt-in (see above) and keep to the executor's time limit.

- **Code_Runner_Tool** runs code and tests in OpenAI's code interpreter sandbox
  (no internet, nothing runs on this server): Python, JavaScript, Go, Java, C,
  C++ and Bash. Give it `code` and a `task` ("write tests for this function",
  "why does this crash?"), or a public `repo` (optionally `paths`) to run its
  tests. The files are uploaded unchanged, the program runs once as given, and
  the model then works on the task, fixing its own test code up to three
  times. Tests check the intended behavior, so a failing test reports a bug
  instead of being bent to match it. Each run that uses it starts one sandbox
  session (about $0.03 on your OpenAI bill).
- **Package_Intelligence_Tool** answers "is this dependency safe and current?"
  for PyPI, npm, Go, Maven, Cargo, NuGet and RubyGems packages
  (`requests==2.19.0`, `npm:lodash@4.17.15`, `pkg:pypi/django@4.2`): latest
  version, known vulnerabilities with the smallest fixing version, licenses,
  deprecation, release activity and the source repository's OpenSSF
  Scorecard. Runtimes and systems (`python 3.8`, `nodejs 18`, `postgresql 13`)
  get their support and end-of-life dates. Pass a `manifest`
  (requirements.txt, package.json, lockfiles, go.mod...) to check a whole file.
- **Static_Analysis_Tool** runs Ruff on pasted code or a public repository:
  syntax errors, undefined names, likely bugs (flake8-bugbear, pylint errors)
  and Bandit's security rules as ported to Ruff (eval/exec, shell injection,
  SQL built from strings, unsafe pickle and YAML, disabled TLS checks,
  hard-coded passwords, weak hashes). Findings come with severity, the source
  line and a link. `focus` picks `bugs`, `security`, `style` or `all`. Ruff
  runs with `--isolated`, so a repository's own configuration is ignored. On
  hosts that drop installed executables (Vercel keeps the `ruff` package but
  not its binary), the same Ruff version's static build is downloaded from its
  PyPI wheel on first use and checked against PyPI's SHA-256
  (`TOOLER_RUFF_DOWNLOAD=0` turns this off).
- **StackOverflow_Search_Tool** finds questions matching an error message (a
  pasted traceback works: paths, line numbers and addresses are stripped) or a
  how-to question, and returns the accepted and top-voted answers with their
  code, authors and links (CC BY-SA attribution). Without a key Stack Exchange
  allows 300 requests a day per server and a search uses two.
- **Diagram_Generator_Tool** draws architecture and component diagrams,
  flowcharts, request flows, sequence, class, ER, state and dependency
  diagrams as PNG images, from a description (plus code or notes as
  `context`) or from Graphviz, Mermaid, PlantUML or D2 source. The model writes
  the source; Kroki renders it; a source with an error goes back to the model
  with the renderer's message. If Kroki cannot be reached, Graphviz diagrams
  are rendered with `dot` in the OpenAI sandbox.

| Variable | Effect |
|---|---|
| `STACKEXCHANGE_KEY` | A free Stack Exchange app key (register an app on stackapps.com and copy its Key): raises the limit from 300 to 10,000 requests a day. Also under **API keys** in the admin console. |
| `TOOLER_SANDBOX_MODEL` | Model that drives the sandbox for Code_Runner_Tool and the diagram fallback (default `gpt-5.4-mini`, which follows the steps far more reliably than gpt-4o; `run` uses the run's model). If the key cannot use it, the run's model is used, then `gpt-4.1-mini`. |
| `TOOLER_KROKI_URL` | Kroki server for diagrams (default `https://kroki.io`, a free public service that receives the diagram source). Point it at a self-hosted Kroki, or set `off` to draw Graphviz diagrams only, in the OpenAI sandbox. |

### Add your own tool

Write a tool card and an `execute` method. The planner and executor pick it up
from the card; nothing else changes. A full runnable version is in
`examples/custom_tool.py`:

```python
from tooler import BaseTool, construct_solver

class Calculator_Tool(BaseTool):
    def __init__(self):
        super().__init__(
            tool_name="Calculator_Tool",
            tool_description="Evaluates arithmetic expressions.",
            input_types={"expression": "str - e.g. '(3 + 5) * 2'"},
            output_type="dict - {'value': number}",
            demo_commands=[{"command": 'execution = tool.execute(expression="2 ** 10")', "description": "Power"}],
            user_metadata={"limitation": "Numbers and + - * / ** % only."},
        )

    def execute(self, expression: str):
        ...

solver = construct_solver("gpt-4o-mini", ["Calculator_Tool", "Wikipedia_Knowledge_Searcher_Tool"],
                          extra_tools=[Calculator_Tool])
```

Tools that need an LLM set `require_llm_engine = True` and receive the solver's
model as `model_string`. Tools that need a key override `check_available()` to
return `(False, "reason")` when it is missing; the toolbox then skips them
instead of failing.

## Reproduce the paper's experiments

Bundled benchmarks: `gameof24`, `medqa`, `mmlu-pro`. Splits follow the paper:
the first 100 examples are validation, the rest are test.

```bash
# Methods: zero_shot, cot, octotools, gpt_functions (same tools as octotools)
python -m tooler bench --task gameof24 --method octotools --n 20 --model gpt-4o-mini --out results/g24_octo
python -m tooler bench --task gameof24 --method zero_shot --n 20 --model gpt-4o-mini --out results/g24_zs

# OctoTools_base: the generalist tool only
python -m tooler bench --task medqa --method octotools --tools Generalist_Solution_Generator_Tool --n 20

# Task-specific toolset optimization (Algorithm 1) on the validation split
python -m tooler optimize --task gameof24 --n 20 --model gpt-4o-mini \
    --candidates Python_Code_Generator_Tool,Wikipedia_Knowledge_Searcher_Tool,Web_Search_Tool --out results/g24_opt
```

`--out` saves one JSON file per example (with the full agent conversation) and
a `summary.json`; rerunning with the same `--out` resumes. Set `TOOLER_CACHE=1`
to cache LLM calls on disk.

## Tests

```bash
python -m pytest -q        # offline: a scripted fake LLM, no key or network needed
```

## Layout

```
tooler/
  engine.py            OpenAI engine: text + images, structured outputs, cache, token usage
  formatters.py        QueryAnalysis, NextStep, ToolCommand, MemoryVerification schemas
  memory.py            the trajectory s_0..s_T
  conversation.py      the channel the agents talk on (+ Markdown transcript)
  toolbox.py           loads tool cards (the paper's planner initialization)
  router.py            shortlists the tools that fit a query when many are enabled
  agents/planner.py    Query Analyzer, Action Predictor, Context Verifier, Solution Summarizer
  agents/executor.py   Command Generator, Command Executor
  solver.py            the loop in Figure 2
  optimizer.py         toolset optimization (Algorithm 1)
  baselines.py         zero-shot, CoT, GPT-Functions
  benchmarks/          data loading, splits, scoring, runner
  tools/               the tool cards (tools/extra/: the extra opt-in tools, one module per group)
  server/              FastAPI server for the web app and admin console (static/ = built frontend)
web/                   frontend source: src/app (user app), src/admin (admin console), src/shared
docs/API.md            HTTP API of the server
data/images/           example images (benchmark data is in tooler/benchmarks/data/; see THIRD_PARTY_NOTICES.md)
examples/              custom tool example and saved runs
```

## Credit

Reimplements OctoTools by Pan Lu, Bowen Chen, Sheng Liu, Rahul Thapa, Joseph
Boen and James Zou. Prompts and tool-card text follow the official MIT-licensed
code; benchmark data is CC BY 4.0. See `THIRD_PARTY_NOTICES.md`.
