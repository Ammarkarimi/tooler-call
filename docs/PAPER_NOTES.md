# OctoTools: what the paper implements, and where it lives here

**Paper:** *OctoTools: An Agentic Framework with Extensible Tools for Complex Reasoning*,
Pan Lu, Bowen Chen, Sheng Liu, Rahul Thapa, Joseph Boen, James Zou (Stanford), arXiv
[2502.11271](https://arxiv.org/abs/2502.11271), Feb 2025. Published at ACL 2026 as
*OctoTools: A Multi-Agent Framework with Extensible Tools for Complex Reasoning*.
Official code: <https://github.com/octotools/octotools> (MIT). Project page:
<https://octotools.github.io>.

This document was written after reading both the paper (v2) and the official
code, so it notes where the two differ.

## 1. The idea in one paragraph

A naive LLM answers in one shot, `y ~ LLM(q)`. OctoTools instead runs a
training-free, multi-step loop. A **planner** agent looks at the query and a
toolbox of **tool cards**, writes a high-level plan, then repeatedly picks the
next sub-goal and tool. An **executor** agent turns each pick into a concrete
tool call and runs it. A **context verifier** checks after every step whether
the accumulated trajectory is enough to answer, and a **solution summarizer**
writes the final answer from the trajectory. A greedy **toolset optimization**
step picks which tools to enable for a task using a small validation set.
Nothing is fine-tuned.

## 2. Components, paper section, and this repo

| Paper component (§) | What it does | Here |
|---|---|---|
| Tool cards (§2.2) | Standard wrapper: `tool_name`, `tool_description`, `tool_version`, `input_types`, `output_type`, `demo_commands`, `user_metadata` (limitations, best practices), and an `execute()` function | `tooler/tools/base.py` (`BaseTool`) |
| Planner initialization (§2.3) | Load the enabled tool cards into the toolbox `D = {d_i}`, metadata `M = {m_i}` | `tooler/toolbox.py` (`Toolbox`) |
| Query analysis (§2.3) | High-level plan: summary, required skills, relevant tools, considerations | `QueryAnalyzer` in `tooler/agents/planner.py` |
| Action prediction (§2.3) | Low-level plan per step: justification, **context**, **sub-goal**, **tool name** | `ActionPredictor` |
| Command generation (§2.4) | Turn the text action into an executable tool command | `CommandGenerator` in `tooler/agents/executor.py` |
| Command execution (§2.4) | Run the command, capture the result | `CommandExecutor` |
| Context / memory (§2.1) | Trajectory `s_t = (a_t, o_t, r_t)`: tool, sub-goal, command, result per step | `tooler/memory.py` (`Memory`) |
| Context verification (§2.3) | Completeness, unused tools, inconsistencies, verification needs, ambiguities → `STOP` / `CONTINUE` | `ContextVerifier` |
| Solution summarization (§2.3) | Final answer from the trajectory. The code produces two: a detailed *final* output and a concise *direct* output (used for scoring) | `SolutionSummarizer.final_output` / `.direct_output` |
| The loop (Fig. 2) | Analyze → (predict → generate → execute → verify)* → summarize, with budgets of 10 steps and 300 s | `tooler/solver.py` (`Solver.solve`) |
| Toolset optimization (§2.5, Alg. 1) | Baseline accuracy with `D_base`; accuracy of `D_base ∪ {d_i}` for each tool; keep tools with Δ > 0 | `tooler/optimizer.py` |
| Baselines (§3.2–3.3) | Zero-shot, chain-of-thought, OctoTools_base (only the generalist tool), GPT-Functions, LangChain, AutoGen | `tooler/baselines.py` (zero-shot, CoT, GPT-Functions) and `--tools Generalist_Solution_Generator_Tool` for OctoTools_base |
| Benchmarks (§3.1) | 16 benchmarks; 100 validation + 200 test examples each | `tooler/benchmarks/` with Game of 24, MedQA, MMLU-Pro bundled |

All four structured outputs use the same schemas as the official code
(`tooler/formatters.py`): `QueryAnalysis`, `NextStep`, `ToolCommand`,
`MemoryVerification`. The prompts are the official ones, word for word.

### How the agents talk

The ACL version calls OctoTools a *multi-agent* framework. Here every role is
its own agent, and each posts a message to the next one on a shared channel
(`tooler/conversation.py`), so a run reads like a team handing off work:

```
🧑 User → Query Analyzer              the question
🔍 Query Analyzer → Action Predictor   "here is my read of the task and the plan"
🎯 Action Predictor → Command Generator "please use Object_Detector_Tool next, because ..."
📝 Command Generator → Command Executor "Object_Detector_Tool with arguments [...]"
🛠️ Command Executor → Context Verifier  the tool's result
🤖 Context Verifier → Action Predictor  "not done yet, here is what's missing" (CONTINUE)
   ... or → Solution Summarizer         "we have enough, write it up" (STOP)
🐙 Solution Summarizer → User           the answer
```

The prompts still read the structured `Memory`, exactly as in the paper, so
the conversation adds visibility without changing behaviour. One opt-in
extension (`share_verifier_feedback=True`, CLI `--share-feedback`) passes the
verifier's last explanation to the next action prediction. The paper does not
do this, so it is off by default.

## 3. Tools: official toolbox vs. this one (OpenAI key only)

| Official tool | Needs | Here |
|---|---|---|
| Generalist_Solution_Generator_Tool (base tool) | LLM | same, OpenAI |
| Python_Code_Generator_Tool | LLM + Python | same; code runs in a separate `python -I` process with limits and no secrets in its environment (official: in-process `exec`) |
| Image_Captioner_Tool | multimodal LLM | same, OpenAI vision |
| Relevant_Patch_Zoomer_Tool | multimodal LLM + OpenCV | same, Pillow instead of OpenCV |
| Text_Detector_Tool | EasyOCR (local PyTorch) | **substituted**: OpenAI vision reads text and gives approximate boxes |
| Object_Detector_Tool | Grounding DINO (local PyTorch) | **substituted**: OpenAI vision gives approximate boxes; crops saved the same way |
| Advanced_Object_Detector_Tool | DINO-X paid API key | not included (Object_Detector_Tool covers it) |
| Google_Search_Tool | Google API key + custom search engine | **substituted** by `Web_Search_Tool` (OpenAI's built-in web search via the Responses API) |
| Wikipedia_Knowledge_Searcher_Tool | free | same (Wikipedia API, REST fallback when rate limited) |
| ArXiv_Paper_Searcher_Tool | free | same results, via the official arXiv API instead of scraping the search page |
| Pubmed_Search_Tool | free | same, via NCBI E-utilities directly (optional free `NCBI_API_KEY`) |
| Nature_News_Fetcher_Tool | free | same |
| URL_Text_Extractor_Tool | free | same, plus a check that blocks private and internal addresses |
| Path_Generalist_Classifier_Tool and other medical tools | local models | not included |

Substituted tools keep the official names and inputs, and their tool cards
state the limitation (for example "bounding boxes are approximate"), so the
planner can weigh their output, which is how the paper intends tool cards to work.

## 4. Where the paper and the official code differ (and what this repo follows)

1. **Command format.** The paper (§2.4) says the command generator writes a
   Python script that calls the tool. The current official code has the model
   return a JSON list of argument objects, validates it (at most 16 calls, no
   duplicate keys, finite numbers, nesting of 16 levels or fewer, arguments
   bound to the tool's signature), and calls `tool.execute(**args)`, so model
   output is never `exec`-ed. **This repo follows the code.**
2. **Python tool safety.** Officially the Python tool is excluded from
   `enabled_tools=["all"]` and must be named explicitly. Same here.
3. **Verifier feedback** is not passed to the planner in either the paper or
   the code. Here it is an off-by-default option (see above).

## 5. Reported results (paper, GPT-4o)

- 16 benchmarks, average accuracy 58.5% vs 49.2% zero-shot GPT-4o (+9.3) and
  50.8% CoT (+7.7). OctoTools_base (generalist tool only) averages 53.4%.
- Same tools and budgets: AutoGen 47.9%, GPT-Functions 51.0%, LangChain 51.2%.
- Biggest gains: Game of 24 (22.2 → 44.7), PathCLS (+22.2), PathVQA (+17.2),
  CLEVR-Math (+14.5), Hallusion-VD (+11.3), GAIA-Text (8.7 → 18.4).
- With GPT-4o-mini, still +7.1% on average. Accuracy rises with the step budget.

See `docs/RESULTS.md` for what this implementation measured.
