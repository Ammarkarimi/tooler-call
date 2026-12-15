# Results from this implementation

All runs were made on 2026-12-15 with the code in this repository. They are
small (20 puzzles each), so treat them as a check that the system behaves like
the paper describes, not as a re-measurement of the paper's numbers. One puzzle
is worth 5 percentage points.

## 1. The paper's worked example (Figure 3)

`python -m tooler solve "How many baseballs are there?" --image data/images/baseball.png --model gpt-4o`

| | Paper (Fig. 3) | This implementation |
|---|---|---|
| Step 1 | Object_Detector_Tool on "baseball" | Object_Detector_Tool on "baseball" (20 detections) |
| Verifier | continue: verify the count | CONTINUE: "detector may miss overlapping or small objects, verify" |
| Step 2 | Image_Captioner_Tool | Image_Captioner_Tool: "four blue buckets, each containing five baseballs" |
| Verifier | stop | STOP: both tools agree |
| Answer | 20 | **20** |
| Cost | ~38K tokens, ~2.6 steps, ~59 s per query (Table 5, GPT-4o average) | 39K tokens, 2 steps, 36 s |

Full trajectory: `examples/runs/baseball.json`. Agent conversation:
`examples/runs/baseball_conversation.md`.

Other saved runs: `examples/runs/octotools_paper*` (arXiv search, 1 step) and
`examples/runs/gameof24*` (Python tool, 4 steps, correct answer).

## 2. Game of 24, test puzzles 100–119

Answers are checked exactly: the expression must use the four given numbers
once each and evaluate to 24. OctoTools and GPT-Functions both get the toolset
the official repository uses for this task (`Python_Code_Generator_Tool`,
`Generalist_Solution_Generator_Tool`), 10 steps and 300 s.

| Method | gpt-4o-mini | gpt-4o | Paper, gpt-4o (200 puzzles) |
|---|---|---|---|
| Zero-shot | 20% (4/20) | 15% (3/20) | 22.2% |
| Chain-of-thought | 20% (4/20) | – | 33.3% |
| GPT-Functions (same tools) | **35% (7/20)** | – | 34.5% |
| OctoTools | 10% (2/20) | **25% (5/20)** | 44.7% |

Commands: `python -m tooler bench --task gameof24 --method <method> --n 20 --model <model>`.

**What this shows**

- With **gpt-4o**, OctoTools improves on zero-shot (+10 points here, +22.5 in
  the paper). The direction matches the paper; the gain is smaller on this
  sample.
- With **gpt-4o-mini**, OctoTools did *worse* than the baselines on this
  task. The trajectories show why. In 8 of 20 puzzles the Context Verifier
  stopped after one step and accepted an expression that skips or repeats a
  number (for example `(8 × 2) + 8` for `[1, 2, 8, 8]`). The Python tool,
  following the official prompt, which asks for "basic arithmetic" rather than
  algorithms, writes code to test one guess instead of searching every
  combination. GPT-Functions did better because the model sees the wrong total
  and calls the tool again in its own loop.
- The paper's own failure analysis (Table 6) lists the same causes: tool
  limitations and accepting incomplete results. Its GPT-4o-mini experiments
  report an average gain across 16 tasks, not on every task.

**Costs** (whole 20-puzzle run): OctoTools with gpt-4o used 324 LLM calls,
0.90M input and 0.15M output tokens, so about 16 calls and 45K input tokens
per puzzle, with 3.75 steps on average. With gpt-4o-mini: 316 calls, 0.65M
input and 0.11M output tokens, 3.45 steps on average. Game of 24 runs longer
than the paper's all-task average of 2.56 steps because the verifier often
asks for another attempt.

## 3. Toolset optimization (Algorithm 1), small live run

`python -m tooler optimize --task gameof24 --n 6 --model gpt-4o-mini --candidates Python_Code_Generator_Tool,Wikipedia_Knowledge_Searcher_Tool`

| Stage | Toolset | Validation accuracy (6 puzzles) | Δ |
|---|---|---|---|
| 1 | D_base = Generalist_Solution_Generator_Tool | 33.3% (2/6) | – |
| 2 | D_base + Python_Code_Generator_Tool | 16.7% (1/6) | −16.7 |
| 2 | D_base + Wikipedia_Knowledge_Searcher_Tool | 16.7% (1/6) | −16.7 |
| 3 | **D\* = [Generalist_Solution_Generator_Tool]** | | |

With gpt-4o-mini, adding the Python tool lowered accuracy, so the algorithm
left it out. That agrees with the benchmark in section 2, where gpt-4o-mini
did worse with the Python tool than without tools. (The official repository
enables the Python tool for Game of 24, a choice the paper made with gpt-4o.)
The three runs used 319 gpt-4o-mini calls and 1.27M input tokens in total.

The algorithm ran end to end (baseline, one run per candidate, selection of
the tools with Δ > 0). Six validation puzzles are far too few to choose a
toolset; the paper uses 100. The run only shows that the pipeline works.

## 4. Individual tools

Every tool was called live:

| Tool | Check | Outcome |
|---|---|---|
| Generalist_Solution_Generator_Tool | 17 × 23 | 391 |
| Python_Code_Generator_Tool | sum of primes ≤ 50 | 328, run in a separate process |
| Image_Captioner_Tool | baseball.png | "four blue buckets ... filled with baseballs" |
| Relevant_Patch_Zoomer_Tool | car.png, "color of the car?" | selected the bottom-right patch and saved a 2× zoom |
| Text_Detector_Tool | english.png | read every line of the poster |
| Object_Detector_Tool | baseball.png | 4 buckets; 16 of 20 baseballs alone, 20 inside the full loop |
| Web_Search_Tool | OctoTools authors | correct authors, arXiv and ACL sources |
| Wikipedia_Knowledge_Searcher_Tool | Theory of relativity, Eiffel Tower | article text (REST fallback when the API is rate limited) |
| ArXiv_Paper_Searcher_Tool | "OctoTools agentic framework" | arXiv 2502.11271 |
| Pubmed_Search_Tool | ulcerative colitis, colorectal cancer | 3 recent abstracts |
| Nature_News_Fetcher_Tool | latest 3 | current Nature news items |
| URL_Text_Extractor_Tool | example.com, internal IPs | page text; internal addresses refused |

## 5. Offline tests

`python -m pytest -q`: 53 tests, no network or API key. They cover the solver
loop and message order, the step budget, unknown tools, verifier feedback,
image routing, command validation, parsing of agent outputs, the Python
sandbox, the URL guard, scoring, Algorithm 1, function schemas, the vision tool
crops, and the OpenAI engine (requests, images, reasoning models, cache,
truncated outputs).
