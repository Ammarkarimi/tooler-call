"""Run a method over benchmark examples, save per-example outputs, and score them."""

from __future__ import annotations

import concurrent.futures
import contextvars
import json
import os
import time
import traceback
from typing import Any, Callable, Dict, Iterable, List, Optional

from ..baselines import chain_of_thought, gpt_functions, zero_shot
from ..engine import DEFAULT_MODEL, USAGE
from ..solver import construct_solver
from . import get_task, load_examples

METHODS = ("zero_shot", "cot", "octotools", "gpt_functions")


def _answer(method: str, example: Dict[str, Any], model: str, tools: List[str], max_steps: int,
            max_time: int, solver: Any) -> Dict[str, Any]:
    question, image = example["query"], example.get("image")
    if method == "zero_shot":
        return {"response": zero_shot(question, image, model)}
    if method == "cot":
        return {"response": chain_of_thought(question, image, model)}
    if method == "gpt_functions":
        response, trace = gpt_functions(question, image, model, tools, max_steps=max_steps, max_time=max_time)
        return {"response": response, "tool_trace": trace}
    if method == "octotools":
        result = solver.solve(question, image)
        return {"response": result.get("direct_output", ""), "step_count": result.get("step_count"),
                "memory": result.get("memory"), "conversation": result.get("conversation"),
                "query_analysis": result.get("query_analysis")}
    raise ValueError(f"Unknown method '{method}'. Choose from {METHODS}")


def run_benchmark(task: str, method: str = "octotools", tools: Iterable[str] | str = ("Generalist_Solution_Generator_Tool",),
                  model: str = DEFAULT_MODEL, split: str = "test", n: Optional[int] = None,
                  examples: Optional[List[Dict[str, Any]]] = None, out_dir: Optional[str] = None,
                  workers: int = 4, max_steps: int = 10, max_time: int = 300, judge_model: Optional[str] = "gpt-4o-mini",
                  verbose: bool = True, progress_callback: Optional[Callable[[Dict[str, Any]], None]] = None,
                  should_stop: Optional[Callable[[], bool]] = None, cache_dir: Optional[str] = None) -> Dict[str, Any]:
    """Evaluate ``method`` on ``task`` and return accuracy plus per-example records.

    Outputs are written to ``out_dir/<pid>.json``; examples already there are
    reused, so an interrupted run can be resumed.

    ``progress_callback(record)`` is called (from worker threads) as each
    example finishes. When ``should_stop()`` returns true, examples that have not
    started yet are skipped; the summary then covers the finished ones and has
    ``stopped_early: true``. ``cache_dir`` sets where octotools runs keep tool outputs.
    """
    spec = get_task(task)
    tools = [t.strip() for t in (tools.split(",") if isinstance(tools, str) else tools) if t.strip()]
    examples = examples if examples is not None else load_examples(task, split, n)
    solver = None
    if method == "octotools":
        extra = {"root_cache_dir": cache_dir} if cache_dir else {}
        solver = construct_solver(model, tools, output_types="direct", max_steps=max_steps, max_time=max_time,
                                  verbose=False, **extra)
        tools = solver.available_tools
    if out_dir:
        os.makedirs(out_dir, exist_ok=True)

    usage_before = USAGE.snapshot()
    start = time.time()

    def work(example: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        if should_stop is not None and should_stop():
            return None
        record = evaluate(example)
        if progress_callback is not None:
            progress_callback(record)
        return record

    def evaluate(example: Dict[str, Any]) -> Dict[str, Any]:
        path = os.path.join(out_dir, f"{example['pid']}.json") if out_dir else None
        if path and os.path.exists(path):
            with open(path, encoding="utf-8") as handle:
                return json.load(handle)
        record: Dict[str, Any] = {"pid": example["pid"], "query": example["query"], "answer": example.get("answer"),
                                  "method": method, "model": model, "tools": tools}
        t0 = time.time()
        try:
            record.update(_answer(method, example, model, tools, max_steps, max_time, solver))
            record["correct"] = bool(spec.scorer(record["response"], example, judge_model))
        except Exception as exc:  # keep going; count as wrong
            record.update({"response": "", "correct": False, "error": f"{type(exc).__name__}: {exc}",
                           "traceback": traceback.format_exc()[-2000:]})
        record["seconds"] = round(time.time() - t0, 2)
        if path and "error" not in record:
            with open(path, "w", encoding="utf-8") as handle:
                json.dump(record, handle, indent=2, ensure_ascii=False, default=str)
        if verbose:
            mark = "✅" if record["correct"] else ("⚠️ " + record["error"][:80] if "error" in record else "❌")
            print(f"[{task}/{method}] pid={record['pid']} {mark} ({record['seconds']}s)", flush=True)
        return record

    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        # Each example runs in a copy of the caller's context, so USAGE.track() scopes see its LLM calls.
        futures = [pool.submit(contextvars.copy_context().run, work, example) for example in examples]
        records = [record for record in (future.result() for future in futures) if record is not None]

    usage_after = USAGE.snapshot()
    usage = {m: {k: v - usage_before.get(m, {}).get(k, 0) for k, v in s.items()} for m, s in usage_after.items()}
    correct = sum(1 for r in records if r.get("correct"))
    summary = {"task": task, "method": method, "model": model, "tools": tools, "split": split,
               "n": len(records), "correct": correct, "accuracy": round(100 * correct / max(1, len(records)), 2),
               "errors": sum(1 for r in records if "error" in r), "seconds": round(time.time() - start, 1),
               "usage": {m: u for m, u in usage.items() if any(u.values())}}
    if len(records) < len(examples):
        summary["stopped_early"] = True
    if out_dir:
        with open(os.path.join(out_dir, "summary.json"), "w", encoding="utf-8") as handle:
            json.dump(summary, handle, indent=2)
    if verbose:
        print(f"==> {task} / {method}: {summary['accuracy']}% ({correct}/{len(records)})")
    return {"summary": summary, "records": records}
