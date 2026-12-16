"""Task-specific toolset optimization (paper §2.5, Algorithm 1).

Greedy O(n) search over the toolbox:

1. Baseline: accuracy of the base toolset D_base on the validation set.
2. Individual tool evaluation: for each other tool d_i, accuracy of
   D_base ∪ {d_i}; Δ_i = Acc(D_base ∪ {d_i}) - Acc(D_base).
3. Optimized toolset: D* = D_base ∪ {d_i | Δ_i > 0}.
"""

from __future__ import annotations

import json
import os
from typing import Any, Callable, Dict, Iterable, List, Optional

from .benchmarks import load_examples
from .benchmarks.runner import run_benchmark
from .engine import DEFAULT_MODEL

DEFAULT_BASE_TOOLS = ["Generalist_Solution_Generator_Tool"]

AccuracyFn = Callable[[List[str]], float]


def greedy_toolset_search(base_tools: List[str], candidate_tools: Iterable[str], accuracy: AccuracyFn,
                          verbose: bool = True) -> Dict[str, Any]:
    """Algorithm 1, independent of how accuracy is measured."""
    base_tools = list(base_tools)
    acc_baseline = accuracy(base_tools)
    if verbose:
        print(f"[Stage 1] Acc(D_base={base_tools}) = {acc_baseline:.2f}")
    deltas: Dict[str, float] = {}
    accuracies: Dict[str, float] = {}
    for tool in candidate_tools:
        if tool in base_tools:
            continue
        acc_i = accuracy(base_tools + [tool])
        accuracies[tool] = acc_i
        deltas[tool] = round(acc_i - acc_baseline, 4)
        if verbose:
            print(f"[Stage 2] + {tool}: Acc = {acc_i:.2f}, Δ = {deltas[tool]:+.2f}")
    beneficial = [tool for tool, delta in deltas.items() if delta > 0]
    optimized = base_tools + beneficial
    if verbose:
        print(f"[Stage 3] D* = {optimized}")
    return {"base_tools": base_tools, "baseline_accuracy": acc_baseline, "tool_accuracies": accuracies,
            "deltas": deltas, "beneficial_tools": beneficial, "optimized_toolset": optimized}


class _Stopped(Exception):
    """Raised inside the search when ``should_stop()`` turns true."""


def optimize_toolset(task: str, candidate_tools: Iterable[str], base_tools: Optional[List[str]] = None,
                     model: str = DEFAULT_MODEL, n: Optional[int] = None, workers: int = 4, max_steps: int = 10,
                     max_time: int = 300, out_dir: Optional[str] = None, verbose: bool = True,
                     progress_callback: Optional[Callable[[Dict[str, Any]], None]] = None,
                     should_stop: Optional[Callable[[], bool]] = None,
                     cache_dir: Optional[str] = None) -> Dict[str, Any]:
    """Run Algorithm 1 for a bundled task on its validation split.

    ``progress_callback``, ``should_stop`` and ``cache_dir`` are passed to :func:`run_benchmark`.
    If the search is stopped, the report holds the toolsets evaluated so far
    (``runs``) and ``stopped_early: true``.
    """
    base_tools = base_tools or list(DEFAULT_BASE_TOOLS)
    examples = load_examples(task, "validation", n)
    runs: Dict[str, Any] = {}

    def accuracy(toolset: List[str]) -> float:
        if should_stop is not None and should_stop():
            raise _Stopped
        label = "+".join(sorted(toolset))
        run_dir = os.path.join(out_dir, label) if out_dir else None
        result = run_benchmark(task, "octotools", toolset, model=model, examples=examples, out_dir=run_dir,
                               workers=workers, max_steps=max_steps, max_time=max_time, verbose=verbose,
                               progress_callback=progress_callback, should_stop=should_stop, cache_dir=cache_dir)
        runs[label] = result["summary"]
        return result["summary"]["accuracy"]

    try:
        report = greedy_toolset_search(base_tools, candidate_tools, accuracy, verbose=verbose)
    except _Stopped:
        report = {"base_tools": list(base_tools), "stopped_early": True}
    report.update({"task": task, "model": model, "n_validation": len(examples), "runs": runs})
    if out_dir:
        os.makedirs(out_dir, exist_ok=True)
        with open(os.path.join(out_dir, "toolset_optimization.json"), "w", encoding="utf-8") as handle:
            json.dump(report, handle, indent=2)
    return report
