"""The OctoTools solving loop (paper §2.1, Figure 2).

    query ─► (Tool Router) ─► Query Analyzer ─► ┌─► Action Predictor ─► Command Generator ─► Command Executor ─┐
                               └──────────── CONTINUE ◄── Context Verifier ◄──────────────────┘
                                                              │ STOP
                                                              ▼
                                                    Solution Summarizer ─► answer

Each pass through the loop is one step s_t = (a_t, o_t, r_t); the loop ends when
the verifier says STOP or the step/time budget runs out.
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
from typing import Any, Callable, Dict, Iterable, List, Optional, Type

from .agents.executor import CommandExecutor, Executor
from .agents.planner import Planner
from .conversation import Conversation, Message, console_printer
from .engine import DEFAULT_MODEL, USAGE
from .memory import Memory
from .router import ToolRouter
from .toolbox import Toolbox
from .tools.base import BaseTool

OUTPUT_TYPES = ("base", "final", "direct")
MAX_REPEATS = 2  # identical tool calls refused before the loop ends and the team writes up what it has


def call_key(tool_name: str, command: str) -> tuple:
    """The same call written with other spacing or key order counts as the same call."""
    try:
        return tool_name, json.dumps(CommandExecutor.parse_arguments(command), sort_keys=True)
    except Exception:
        return tool_name, command.strip()


def looks_failed(result: Any) -> bool:
    """A failed call may be retried as it was; a successful one is not run again."""
    text = result if isinstance(result, str) else json.dumps(result, default=str)
    return bool(re.search(r"""["']error["']\s*:|\bError\b|timed out|not available""", text[:3000]))


class SolveCancelled(Exception):
    """Raised by :meth:`Solver.solve` when its ``cancel_event`` is set.

    The agent turn in progress finishes first; the loop stops before the next one.
    ``partial`` holds the conversation and usage collected so far.
    """

    def __init__(self, partial: Dict[str, Any]) -> None:
        super().__init__("The run was cancelled")
        self.partial = partial


class Solver:
    def __init__(self, planner: Planner, executor: Executor, toolbox: Toolbox,
                 output_types: str | Iterable[str] = "final,direct", max_steps: int = 10, max_time: int = 300,
                 max_tokens: int = 4000, verbose: bool = True, share_verifier_feedback: bool = False,
                 listeners: Optional[List[Callable[[Message], None]]] = None,
                 router: Optional[ToolRouter] = None) -> None:
        self.planner = planner
        self.router = router
        self.executor = executor
        self.toolbox = toolbox
        if isinstance(output_types, str):
            output_types = output_types.split(",")
        self.output_types = [t.strip().lower() for t in output_types if t.strip()]
        bad = [t for t in self.output_types if t not in OUTPUT_TYPES]
        if bad:
            raise ValueError(f"Invalid output types {bad}. Supported: {OUTPUT_TYPES}")
        self.max_steps = max_steps
        self.max_time = max_time
        self.max_tokens = max_tokens
        self.verbose = verbose
        self.share_verifier_feedback = share_verifier_feedback
        self.listeners = list(listeners or [])

    @property
    def available_tools(self) -> List[str]:
        return self.toolbox.available_tools

    def solve(self, question: str, image_path: Optional[str] = None,
              cancel_event: Optional[threading.Event] = None) -> Dict[str, Any]:
        """Solve one query. Safe to call from several threads at once.

        If ``cancel_event`` is set while the agents work, the run stops before the
        next agent turn and :class:`SolveCancelled` is raised.
        """
        with USAGE.track() as run_usage:
            return self._solve(question, image_path, cancel_event, run_usage)

    def _solve(self, question: str, image_path: Optional[str], cancel_event: Optional[threading.Event],
               run_usage: Any) -> Dict[str, Any]:
        if image_path and not os.path.isfile(image_path):
            raise FileNotFoundError(f"Image not found: {image_path}")
        image_path = os.path.abspath(image_path) if image_path else None

        listeners = list(self.listeners)
        if self.verbose:
            listeners.append(console_printer())
        conversation = Conversation(listeners)
        memory = Memory()
        memory.set_query(question)
        if image_path:
            memory.add_file(image_path)

        start = time.time()
        result: Dict[str, Any] = {"query": question, "image": image_path, "tools": self.available_tools}

        def check_cancel() -> None:
            if cancel_event is not None and cancel_event.is_set():
                conversation.post("User", "Query Analyzer", "cancelled", "The user cancelled this run.",
                                  step=result.get("step_count", 0))
                result.update({"execution_time": round(time.time() - start, 2),
                               "conversation": conversation.to_list(), "usage": run_usage.snapshot(),
                               "memory": memory.get_actions()})
                raise SolveCancelled(result)
        conversation.post("User", "Query Analyzer", "query",
                          question + (f"\n\n(Image: {image_path})" if image_path else ""))

        if "base" in self.output_types:
            result["base_response"] = self.planner.generate_base_response(question, image_path, self.max_tokens)

        if {"final", "direct"} & set(self.output_types):
            planner, executor = self.planner, self.executor
            query_cache_dir = executor.command_executor.new_query_cache_dir()

            # [0] With many tools enabled, shortlist the ones that fit this query (see tooler/router.py)
            if self.router is not None and self.router.needed(self.available_tools):
                check_cancel()
                shortlist, reason, method = self.router.route(
                    question, image_path, self.planner.toolbox_metadata, getattr(self.toolbox, "categories", {}))
                planner = self.planner.restricted(shortlist)
                result["routed_tools"] = planner.available_tools
                result["routing"] = {"method": method, "reason": reason,
                                     "from": len(self.available_tools), "to": len(planner.available_tools)}
                conversation.post("Tool Router", "Query Analyzer", "routing",
                                  f"Shortlisted {len(planner.available_tools)} of {len(self.available_tools)} "
                                  f"tools for this query: {', '.join(planner.available_tools)}."
                                  + (f"\n\nWhy: {reason}" if reason else ""),
                                  data={"tools": list(planner.available_tools), **result["routing"]})

            # [1] High-level plan
            check_cancel()
            query_analysis = planner.query_analyzer.run(question, image_path, conversation)
            result["query_analysis"] = query_analysis

            step_count = 0
            feedback: Optional[str] = None
            done_calls: Dict[tuple, int] = {}
            repeats = 0
            while step_count < self.max_steps and (time.time() - start) < self.max_time:
                step_count += 1
                result["step_count"] = step_count

                # [2] Low-level plan: next sub-goal and tool
                check_cancel()
                context, sub_goal, tool_name = planner.action_predictor.run(
                    question, image_path, query_analysis, memory, step_count, self.max_steps,
                    verifier_feedback=feedback if self.share_verifier_feedback else None,
                    conversation=conversation)

                if tool_name is None or tool_name not in self.available_tools:
                    command = "No command was generated because the tool was not found."
                    tool_result: Any = "No result was generated because the tool was not found."
                    conversation.post("Command Executor", "Context Verifier", "result",
                                      f"Tool '{tool_name}' is not available. {tool_result}", step=step_count)
                else:
                    # [3] Command generation and [4] execution
                    check_cancel()
                    _, _, command = executor.command_generator.run(
                        question, image_path, context, sub_goal, tool_name,
                        self.planner.toolbox_metadata[tool_name], step=step_count, conversation=conversation)
                    check_cancel()
                    key = call_key(tool_name, command)
                    if key in done_calls:
                        repeats += 1
                        tool_result = (f"Not run again: step {done_calls[key]} already called {tool_name} with "
                                       "exactly these arguments, and its result is in the memory. Use another "
                                       "tool or other input, or finish with what the memory holds.")
                        conversation.post("Command Executor", "Context Verifier", "result", tool_result,
                                          step=step_count)
                    else:
                        tool_result = executor.command_executor.run(
                            tool_name, command, query_cache_dir, step=step_count, conversation=conversation)
                        if not looks_failed(tool_result):
                            done_calls[key] = step_count

                memory.add_action(step_count, tool_name, sub_goal, command, tool_result)
                if repeats >= MAX_REPEATS:
                    break  # the team is going in circles: write up what it has

                # [5] Context verification
                check_cancel()
                analysis, conclusion = planner.context_verifier.run(
                    question, image_path, query_analysis, memory, step=step_count, conversation=conversation)
                feedback = analysis
                if conclusion == "STOP":
                    break

            result.update({"memory": memory.get_actions(), "step_count": step_count,
                           "query_cache_dir": query_cache_dir})

            # [6] Solution summarization
            check_cancel()
            if "final" in self.output_types:
                result["final_output"] = planner.solution_summarizer.final_output(
                    question, image_path, memory, conversation, step=step_count)
            if "direct" in self.output_types:
                check_cancel()
                result["direct_output"] = planner.solution_summarizer.direct_output(
                    question, image_path, query_analysis, memory, conversation, step=step_count)

        result["execution_time"] = round(time.time() - start, 2)
        result["conversation"] = conversation.to_list()
        result["transcript_markdown"] = conversation.to_markdown()
        result["usage"] = run_usage.snapshot()
        return result


def construct_solver(llm_engine_name: str = DEFAULT_MODEL, enabled_tools: Iterable[str] | str = ("all",),
                     output_types: str = "final,direct", max_steps: int = 10, max_time: int = 300,
                     max_tokens: int = 4000, root_cache_dir: str = ".tooler_cache/runs", verbose: bool = True,
                     extra_tools: Iterable[Type[BaseTool]] = (), share_verifier_feedback: bool = False,
                     tool_timeout: int = 120, listeners: Optional[List[Callable[[Message], None]]] = None,
                     route_tools: bool = True) -> Solver:
    """Build the toolbox, planner, and executor, and wire them into a Solver.

    With ``route_tools`` (the default), a query run with more than ``tooler.router.ROUTER_THRESHOLD`` tools first
    goes through the tool router, which shortlists the tools that fit it.
    """
    toolbox = Toolbox(enabled_tools, model_string=llm_engine_name, extra_tools=extra_tools, verbose=verbose)
    if not toolbox.available_tools:
        raise ValueError(f"No tools available. Skipped: {toolbox.unavailable}")
    planner = Planner(llm_engine_name, toolbox.toolbox_metadata, toolbox.available_tools, verbose=verbose)
    executor = Executor(llm_engine_name, toolbox, root_cache_dir=root_cache_dir, max_time=tool_timeout,
                        verbose=verbose)
    return Solver(planner, executor, toolbox, output_types=output_types, max_steps=max_steps, max_time=max_time,
                  max_tokens=max_tokens, verbose=verbose, share_verifier_feedback=share_verifier_feedback,
                  listeners=listeners, router=ToolRouter(llm_engine_name) if route_tools else None)


def save_result(result: Dict[str, Any], json_path: Optional[str] = None, transcript_path: Optional[str] = None) -> None:
    if json_path:
        os.makedirs(os.path.dirname(os.path.abspath(json_path)), exist_ok=True)
        with open(json_path, "w", encoding="utf-8") as handle:
            json.dump({k: v for k, v in result.items() if k != "transcript_markdown"}, handle, indent=2,
                      ensure_ascii=False, default=str)
    if transcript_path:
        os.makedirs(os.path.dirname(os.path.abspath(transcript_path)), exist_ok=True)
        with open(transcript_path, "w", encoding="utf-8") as handle:
            handle.write(result.get("transcript_markdown", ""))
