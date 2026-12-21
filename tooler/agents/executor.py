"""Executor agent (paper §2.4).

* :class:`CommandGenerator` turns the planner's text action into a concrete
  tool command.
* :class:`CommandExecutor` runs that command against the tool and returns
  the result.

The paper describes the command as a short Python script. The current
official code replaced that with JSON argument lists that are validated and
passed to ``tool.execute(**arguments)``, so model output is never evaluated as
code. This implementation follows the current official design.
"""

from __future__ import annotations

import concurrent.futures
import contextvars
import inspect
import json
import math
import os
import re
import time
import uuid
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

from ..conversation import Conversation, dumps_result
from ..formatters import ToolCommand
from ..toolbox import Toolbox
from ..tools.base import set_tool_deadline
from ..utils import make_json_serializable_truncated, shorten
from .base import Agent

MAX_COMMAND_LENGTH = 65536
MAX_TOOL_CALLS = 16
MAX_JSON_DEPTH = 16


class CommandGenerator(Agent):
    role = "Command Generator"

    def run(self, question: str, image: Optional[str], context: str, sub_goal: str, tool_name: str,
            tool_metadata: Dict[str, Any], step: int = 0,
            conversation: Optional[Conversation] = None) -> Tuple[str, str, str]:
        response = self.generate_tool_command(question, image, context, sub_goal, tool_name, tool_metadata)
        analysis, explanation, command = self.extract_explanation_and_command(response)
        try:
            CommandExecutor.parse_arguments(command)
        except Exception as exc:  # one retry, told what was wrong, before the executor sees it
            response = self.generate_tool_command(question, image, context, sub_goal, tool_name, tool_metadata,
                                                  previous_error=f"{exc}"[:300])
            analysis, explanation, command = self.extract_explanation_and_command(response)
        self.say(conversation, "Command Executor", "command",
                 f"{tool_name} with arguments:\n{command}\n\n# {explanation}", step=step,
                 data={"tool_name": tool_name, "analysis": analysis, "explanation": explanation, "command": command})
        return analysis, explanation, command

    def generate_tool_command(self, question: str, image: Optional[str], context: str, sub_goal: str,
                              tool_name: str, tool_metadata: Dict[str, Any], previous_error: str = "") -> Any:
        retry_note = (f"\nYour previous command could not be read: {previous_error}\nReturn it again as valid JSON.\n"
                      if previous_error else "")
        prompt_generate_tool_command = f"""
Task: Prepare arguments for the selected tool. Return data, not executable code.

Query: {question}
Image: {image}
Context: {context}
Sub-Goal: {sub_goal}
Selected Tool: {tool_name}
Tool Metadata: {tool_metadata}

Instructions:
1. Use the tool's input_types and execute examples to identify its parameters.
2. Set command to a JSON-encoded nonempty list of argument objects. Each object
   becomes one call to the selected tool. Use [{{}}] for a call with no arguments.
3. Include all required parameters, using exact parameter names. Supply literal
   strings, numbers, booleans, null, arrays, or objects. Use context to fill values.
4. Tool-card demo_commands are Python API examples for reference only. Convert
   their arguments to JSON. Never include Python, assignments, imports, expressions,
   function calls, tool names, or method names in command.
5. Use at most {MAX_TOOL_CALLS} calls and {MAX_COMMAND_LENGTH} characters in command.
   Keep nested arrays and objects within {MAX_JSON_DEPTH} levels.
6. Do not generate preprocessing code. If further processing is needed, explain
   it in analysis and provide only valid arguments for this step's selected tool.
7. Do not paste long earlier results (such as a whole report) into an argument:
   summarize the parts the tool needs in a few sentences. Escape every double
   quote inside a string as \\" so the command stays valid JSON.
8. Make only the calls this step's sub-goal needs. Leave the other parts of the
   query to later steps, where a tool made for them can be chosen.
{retry_note}
Examples of command values:
- One image: [{{"image": "path/to/image.png", "labels": ["baseball"], "threshold": 0.5}}]
- Multiple calls: [{{"query": "first topic"}}, {{"query": "second topic"}}]
- No arguments: [{{}}]

Return analysis, explanation, and command using the requested response schema.
The command field remains a string containing the JSON list. If using plain text,
use Analysis:, Command Explanation:, and Generated Command:, followed by that list.
"""
        return self.llm(prompt_generate_tool_command, response_format=ToolCommand)

    @staticmethod
    def extract_explanation_and_command(response: Any) -> Tuple[str, str, str]:
        if isinstance(response, str):
            try:
                response = ToolCommand(**json.loads(response))
            except Exception:
                pass
        if isinstance(response, ToolCommand):
            analysis = response.analysis.strip()
            explanation = response.explanation.strip()
            command = response.command.strip()
        else:
            text = str(response)
            m = re.search(r"Analysis:(.*?)Command Explanation", text, re.DOTALL)
            analysis = m.group(1).strip() if m else "No analysis found."
            m = re.search(r"Command Explanation:(.*?)Generated Command", text, re.DOTALL)
            explanation = m.group(1).strip() if m else "No explanation found."
            m = re.search(r"Generated Command:\s*(.*)\Z", text, re.DOTALL)
            command = m.group(1).strip() if m else "No command found."
            fenced = re.match(r"```(?:json)?[ \t]*\r?\n(.*?)\r?\n[ \t]*```(?=\s|$)", command, re.DOTALL)
            if fenced:
                command = fenced.group(1).strip()
        fence = re.fullmatch(r"```(?:json)?\s*(.*?)\s*```", command, re.DOTALL)
        if fence:
            command = fence.group(1).strip()
        return analysis, explanation, command


class CommandExecutor(Agent):
    """Runs validated tool calls. Not an LLM: it is the hands of the executor."""

    role = "Command Executor"
    uses_llm = False

    def __init__(self, toolbox: Toolbox, root_cache_dir: str = ".tooler_cache/runs", max_time: int = 120,
                 max_output_length: int = 20000, verbose: bool = False) -> None:
        super().__init__(None, verbose)
        self.toolbox = toolbox
        self.root_cache_dir = root_cache_dir
        self.max_time = max_time
        self.max_output_length = max_output_length

    def new_query_cache_dir(self) -> str:
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        path = os.path.join(self.root_cache_dir, f"{stamp}_{uuid.uuid4().hex[:6]}")
        os.makedirs(path, exist_ok=True)
        return path

    @staticmethod
    def parse_arguments(command: str) -> List[dict]:
        if not isinstance(command, str) or len(command) > MAX_COMMAND_LENGTH:
            raise ValueError(f"Command must be a JSON string of at most {MAX_COMMAND_LENGTH} characters")

        def reject_constant(value: str) -> None:
            raise ValueError(f"Non-finite JSON number: {value}")

        def unique_object(pairs: List[Tuple[str, Any]]) -> dict:
            result: dict = {}
            for key, value in pairs:
                if key in result:
                    raise ValueError(f"Duplicate JSON key: {key}")
                result[key] = value
            return result

        decoder = json.JSONDecoder(parse_constant=reject_constant, object_pairs_hook=unique_object)
        text = command.strip()
        calls, end = decoder.raw_decode(text)
        # Models sometimes close one bracket too many ('[{...}]}'); tolerate only that.
        trailing = text[end:].strip()
        if trailing and set(trailing) - set("]}` \t\r\n"):
            raise ValueError(f"Unexpected text after the JSON arguments: {trailing[:40]!r}")
        if isinstance(calls, dict):  # be lenient: a single object means one call
            calls = [calls]
        if not isinstance(calls, list) or not 1 <= len(calls) <= MAX_TOOL_CALLS:
            raise ValueError(f"Command must contain 1 to {MAX_TOOL_CALLS} argument objects")
        if any(not isinstance(arguments, dict) for arguments in calls):
            raise ValueError("Each tool call must be an argument object")
        pending: List[Tuple[Any, int]] = [(calls, 0)]
        while pending:
            value, depth = pending.pop()
            if depth > MAX_JSON_DEPTH:
                raise ValueError(f"JSON nesting exceeds {MAX_JSON_DEPTH} levels")
            if isinstance(value, float) and not math.isfinite(value):
                raise ValueError("JSON numbers must be finite")
            if isinstance(value, dict):
                pending.extend((item, depth + 1) for item in value.values())
            elif isinstance(value, list):
                pending.extend((item, depth + 1) for item in value)
        return calls

    def _call_with_timeout(self, tool: Any, arguments: dict) -> Any:
        pool = concurrent.futures.ThreadPoolExecutor(max_workers=1)
        # Copy the context so per-run usage tracking sees LLM calls made by tools,
        # and tell the tool when it must be done.
        context = contextvars.copy_context()
        context.run(set_tool_deadline, time.monotonic() + self.max_time)
        future = pool.submit(context.run, tool.execute, **arguments)
        try:
            return future.result(timeout=self.max_time)
        except concurrent.futures.TimeoutError:
            return f"Execution timed out after {self.max_time} seconds"
        except Exception as exc:
            return f"Error while executing {type(tool).__name__}: {type(exc).__name__}: {exc}"
        finally:
            pool.shutdown(wait=False)

    def execute_tool_command(self, tool_name: str, command: str, query_cache_dir: Optional[str] = None) -> Any:
        """Call an enabled tool with JSON arguments; never evaluate generated code."""
        try:
            if tool_name not in self.toolbox.available_tools:
                raise ValueError(f"Tool '{tool_name}' is not enabled")
            calls = self.parse_arguments(command)
            tool = self.toolbox.create(tool_name)
            # Validate the whole batch before any call can have side effects.
            signature = inspect.signature(tool.execute)
            for arguments in calls:
                signature.bind(**arguments)
            tool.set_custom_output_dir(query_cache_dir or self.new_query_cache_dir())
            executions = []
            for arguments in calls:
                result = self._call_with_timeout(tool, arguments)
                executions.append(result if result is not None
                                  else f"No execution captured for arguments: {arguments}")
            return executions
        except Exception as exc:
            return f"Error in execute_tool_command: {exc}"

    def run(self, tool_name: str, command: str, query_cache_dir: Optional[str] = None, step: int = 0,
            conversation: Optional[Conversation] = None) -> Any:
        result = make_json_serializable_truncated(self.execute_tool_command(tool_name, command, query_cache_dir),
                                                  self.max_output_length)
        self.say(conversation, "Context Verifier", "result",
                 shorten(dumps_result(result), 4000), step=step, data={"tool_name": tool_name})
        return result


class Executor:
    """The executor agent: groups the command generator and command executor."""

    def __init__(self, llm_engine_name: Optional[str], toolbox: Toolbox, root_cache_dir: str = ".tooler_cache/runs",
                 max_time: int = 120, max_output_length: int = 20000, verbose: bool = False) -> None:
        self.command_generator = CommandGenerator(llm_engine_name, verbose)
        self.command_executor = CommandExecutor(toolbox, root_cache_dir, max_time, max_output_length, verbose)
