"""Python_Code_Generator_Tool: writes Python for a calculation and runs it.

Two runners:

* ``local`` (the default for the library, CLI and benchmarks): the official
  tool runs generated code with ``exec`` inside the agent process. Here the code
  runs in a separate ``python -I`` process with a timeout, CPU and memory
  limits, a scratch working directory, and an environment stripped of secrets
  such as ``OPENAI_API_KEY``. That is safer, but it is still not a security
  sandbox: the code can read files and use the network. As in the official
  code, the tool is therefore excluded from ``"all"`` and must be named
  explicitly.
* ``sandbox`` (the default for the web server, always on Vercel): the model
  writes and runs the code in OpenAI's hosted code interpreter, an isolated
  container on OpenAI's side with no internet access. The code never runs on
  this machine, so it cannot see the server's keys or files. Each run gets its
  own container (OpenAI bills containers per session).

``TOOLER_PYTHON_RUNNER`` (``local`` or ``sandbox``) overrides the default.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any, Dict, List, Optional, Tuple

from ..engine import USAGE, create_llm_engine, is_reasoning_model
from .base import BaseTool, time_left

RUNNERS = ("local", "sandbox")
_default_runner = "local"
_forced = False


def set_default_runner(name: str, force: bool = False) -> None:
    """Choose the runner used when ``TOOLER_PYTHON_RUNNER`` is not set (the server picks ``sandbox``).

    ``force`` ignores ``TOOLER_PYTHON_RUNNER`` (serverless hosting, where local code would see the keys).
    """
    global _default_runner, _forced
    if name not in RUNNERS:
        raise ValueError(f"runner must be one of {', '.join(RUNNERS)}")
    _default_runner, _forced = name, force


def current_runner() -> str:
    value = (os.getenv("TOOLER_PYTHON_RUNNER") or "").strip().lower()
    return value if value in RUNNERS and not _forced else _default_runner


# One OpenAI container per run (keyed by the run's output folder), reused while it is alive:
# containers are billed per session, and runs must not see each other's files.
CONTAINER_IDLE = 15 * 60
_containers: Dict[str, Tuple[str, float]] = {}
_containers_lock = threading.Lock()
SANDBOX_MODEL_FALLBACK = "gpt-4.1-mini"
SANDBOX_INSTRUCTIONS = (
    "You solve the task by writing and running Python code with the code interpreter. Always run code; "
    "do not compute results in your head. Print the final result with a descriptive message. If the code fails, "
    "fix it and run it again. Then state the result in one or two sentences. Save any chart as a PNG file."
)

RUNNER = r'''
import json, runpy, sys, types
try:  # CPU and memory limits for the generated code (POSIX only)
    import resource
    resource.setrlimit(resource.RLIMIT_CPU, (20, 20))
    resource.setrlimit(resource.RLIMIT_AS, (2 * 1024 ** 3, 2 * 1024 ** 3))
except Exception:
    pass
code_path, vars_path = sys.argv[1], sys.argv[2]
g = runpy.run_path(code_path, run_name="__main__")
out = {}
for k, v in g.items():
    if k.startswith("__") or isinstance(v, (types.ModuleType, types.FunctionType, type)):
        continue
    if isinstance(v, (bool, int, float, str)) or v is None:
        out[k] = v if not isinstance(v, str) or len(v) < 2000 else v[:2000] + "..."
    else:
        r = repr(v)
        out[k] = r if len(r) < 2000 else r[:2000] + "..."
with open(vars_path, "w") as f:
    json.dump(out, f)
'''


class Python_Code_Generator_Tool(BaseTool):
    require_llm_engine = True
    load_with_all = False
    timeout_seconds = 10

    def __init__(self, model_string: Optional[str] = None) -> None:
        self.runner = current_runner()
        if self.runner == "sandbox":
            description = ("A tool that writes and runs Python code for calculations, math, counting, data processing "
                           "and charts. The code runs in an isolated sandbox (OpenAI code interpreter) with common "
                           "packages such as numpy, pandas, sympy and matplotlib; charts are returned as images.")
            query_type = ("str - A clear, specific description of the calculation or problem to be solved, including "
                          "all the numbers and data it needs.")
            output_type = "dict - The code that ran, its printed output, the result, and any images or errors."
            limitations = [
                "The sandbox has no internet access: include all input data in the query.",
                "It cannot see files on this server or images attached to the question.",
                "Each run starts a fresh sandbox session; OpenAI bills sessions separately from tokens.",
            ]
            best_practices = [
                "Provide clear and specific queries that describe the desired calculation.",
                "Include all necessary numbers and data directly in the query string.",
                "Keep each query focused on one calculation or algorithm.",
                "Use it whenever exact arithmetic matters instead of computing in your head.",
            ]
        else:  # the official card
            description = ("A tool that generates and executes Python code for arithmetic and math-related problems. "
                           f"The code runs in a separate Python process with a {self.timeout_seconds}-second timeout.")
            query_type = ("str - A clear, specific description of the arithmetic calculation or math problem to be "
                          "solved, including any necessary numerical inputs.")
            output_type = ("dict - A dictionary containing the generated code, the printed output, the final "
                           "variables, and any error messages.")
            limitations = [
                "Not included when enabled_tools is ['all']; select this tool by name to enable it.",
                "Generated code runs in a separate process with resource limits, but it is not a security sandbox.",
                f"Execution stops after {self.timeout_seconds} seconds.",
                "Only the Python standard library (and any packages installed on the host) is available.",
            ]
            best_practices = [
                "Provide clear and specific queries that describe the desired mathematical calculation.",
                "Include all necessary numerical inputs directly in the query string.",
                "Keep tasks focused on basic arithmetic, algebraic calculations, or simple mathematical algorithms.",
                "Ensure all required numerical data is included in the query.",
                "Verify that the query only involves mathematical operations and does not require any data processing or complex algorithms.",
                "Review generated code to ensure it only uses basic Python arithmetic operations and built-in math functions.",
            ]
        super().__init__(
            tool_name="Python_Code_Generator_Tool",
            tool_description=description,
            tool_version="1.0.0",
            input_types={"query": query_type},
            output_type=output_type,
            demo_commands=[
                {"command": 'execution = tool.execute(query="Calculate the factorial of 5")',
                 "description": "Generate a Python code snippet to calculate the factorial of 5."},
                {"command": 'execution = tool.execute(query="Find the sum of prime numbers up to 50")',
                 "description": "Generate a Python code snippet to find the sum of prime numbers up to 50."},
                {"command": 'query="Given the list [1, 2, 3, 4, 5, 6, 7, 8, 9, 10], calculate the sum of squares of odd numbers"\nexecution = tool.execute(query=query)',
                 "description": "Generate a Python function for a specific mathematical operation on a given list of numbers."},
            ],
            user_metadata={"limitations": limitations, "best_practices": best_practices},
            model_string=model_string,
        )

    @staticmethod
    def preprocess_code(response: str) -> str:
        match = re.search(r"```python\s*(.*?)\s*```", response, re.DOTALL)
        if not match:
            raise ValueError("No Python code block found in the response")
        return match.group(1).strip()

    def run_code(self, code: str) -> Dict[str, Any]:
        """Run code in a child process and return printed output and variables."""
        workdir = tempfile.mkdtemp(prefix="tooler_py_")
        code_path = os.path.join(workdir, "snippet.py")
        runner_path = os.path.join(workdir, "runner.py")
        vars_path = os.path.join(workdir, "vars.json")
        with open(code_path, "w", encoding="utf-8") as handle:
            handle.write(code)
        with open(runner_path, "w", encoding="utf-8") as handle:
            handle.write(RUNNER)
        env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": workdir, "LANG": "C.UTF-8",
               "PYTHONIOENCODING": "utf-8"}
        try:
            proc = subprocess.run([sys.executable, "-I", runner_path, code_path, vars_path], cwd=workdir, env=env,
                                  capture_output=True, text=True, timeout=self.timeout_seconds)
        except subprocess.TimeoutExpired:
            return {"code": code, "error": f"Execution timed out after {self.timeout_seconds} seconds"}
        result: Dict[str, Any] = {"code": code, "printed_output": proc.stdout.strip()[-8000:]}
        if os.path.exists(vars_path):
            with open(vars_path, encoding="utf-8") as handle:
                result["variables"] = json.load(handle)
        if proc.returncode != 0:
            lines = proc.stderr.strip().splitlines()
            result["error"] = "\n".join(lines[-6:]) or f"Exited with status {proc.returncode}"
        return result

    def execute(self, query: str) -> Dict[str, Any]:
        if self.runner == "sandbox":
            return self.run_in_sandbox(query)
        task_description = """
Given a query, generate a Python code snippet that performs the specified operation on the provided data. Please think step by step. Ensure to break down the process into clear, logical steps. Make sure to print the final result in the generated code snippet with a descriptive message explaining what the output represents. The final output should be presented in the following format:

```python
<code snippet>
```
""".strip()
        response = create_llm_engine(self.model_string, is_multimodal=False)(f"Task:\n{task_description}\n\nQuery:\n{query}")
        try:
            code = self.preprocess_code(str(response))
        except ValueError as exc:
            return {"error": str(exc), "raw_response": str(response)[:2000]}
        return self.run_code(code)

    # ------------------------------------------------------------------ sandbox (OpenAI code interpreter)
    @staticmethod
    def _client(timeout: float) -> Any:
        from openai import OpenAI

        return OpenAI(max_retries=2, timeout=timeout)

    def _container_key(self) -> str:
        return os.path.abspath(self.output_dir)

    def _reusable_container(self) -> Optional[str]:
        now = time.monotonic()
        with _containers_lock:
            for key, (_, used) in list(_containers.items()):
                if now - used > CONTAINER_IDLE:
                    del _containers[key]
            entry = _containers.get(self._container_key())
            return entry[0] if entry else None

    def _remember_container(self, container_id: Optional[str]) -> None:
        if container_id:
            with _containers_lock:
                _containers[self._container_key()] = (container_id, time.monotonic())

    def _respond(self, client: Any, model: str, query: str, container: Any) -> Any:
        kwargs: Dict[str, Any] = {}
        if not is_reasoning_model(model):
            kwargs["temperature"] = 0
        return client.responses.create(
            model=model,
            instructions=SANDBOX_INSTRUCTIONS,
            input=query,
            tools=[{"type": "code_interpreter", "container": container}],
            tool_choice="required",
            include=["code_interpreter_call.outputs"],
            **kwargs,
        )

    def run_in_sandbox(self, query: str) -> Dict[str, Any]:
        """Let the model write and run the code in OpenAI's hosted code interpreter."""
        budget = max(10.0, min(time_left(120.0) - 3, 120.0))
        client = self._client(budget)
        model = self.model_string or SANDBOX_MODEL_FALLBACK
        reuse = self._reusable_container()
        attempts: List[Tuple[str, Any]] = []
        if reuse:
            attempts.append((model, reuse))
        attempts.append((model, {"type": "auto"}))
        if model != SANDBOX_MODEL_FALLBACK:
            attempts.append((SANDBOX_MODEL_FALLBACK, {"type": "auto"}))  # the model may not support the tool
        response, last_error = None, None
        for attempt_model, container in attempts:
            try:
                response = self._respond(client, attempt_model, query, container)
                model = attempt_model
                break
            except Exception as exc:  # expired container, unsupported model, ...
                last_error = exc
        if response is None:
            return {"error": f"The Python sandbox failed: {type(last_error).__name__}: {last_error}"}
        usage = getattr(response, "usage", None)
        if usage is not None:
            USAGE.add(model, getattr(usage, "input_tokens", 0), getattr(usage, "output_tokens", 0))

        cells: List[str] = []
        logs: List[str] = []
        container_id: Optional[str] = None
        files: List[Tuple[str, str, str]] = []
        for item in getattr(response, "output", None) or []:
            kind = getattr(item, "type", "")
            if kind == "code_interpreter_call":
                container_id = getattr(item, "container_id", None) or container_id
                if getattr(item, "code", None):
                    cells.append(item.code.strip())
                for out in getattr(item, "outputs", None) or []:
                    if getattr(out, "type", "") == "logs" and getattr(out, "logs", None):
                        logs.append(out.logs.strip())
            elif kind == "message":
                for part in getattr(item, "content", None) or []:
                    for note in getattr(part, "annotations", None) or []:
                        if getattr(note, "type", "") == "container_file_citation":
                            files.append((note.container_id, note.file_id, note.filename))
        self._remember_container(container_id)
        answer = (getattr(response, "output_text", "") or "").strip()
        answer = re.sub(r"\[([^\]]*)\]\(sandbox:[^)]*\)", r"\1", answer)  # links that only work inside the sandbox
        result: Dict[str, Any] = {
            "code": "\n\n# ---\n\n".join(cells),
            "printed_output": "\n".join(logs)[-8000:],
            "result": answer,
            "runner": "sandbox (OpenAI code interpreter)",
        }
        if not cells:
            result["error"] = "The model did not run any code."
        saved = self._save_files(client, files)
        if saved:
            result["files"] = saved
        return result

    def _save_files(self, client: Any, files: List[Tuple[str, str, str]]) -> List[str]:
        """Download images the code produced into the run's folder (the apps show them)."""
        saved: List[str] = []
        for container_id, file_id, filename in files[:4]:
            name = os.path.basename(filename or "")
            if not re.fullmatch(r"[\w.-]{1,80}\.(png|jpe?g|gif|webp)", name, re.IGNORECASE):
                continue
            try:
                data = client.containers.files.content.retrieve(file_id, container_id=container_id).read()
            except Exception:
                continue
            if not data or len(data) > 10 * 1024 * 1024:
                continue
            path = os.path.join(self.ensure_output_dir(), name)
            with open(path, "wb") as handle:
                handle.write(data)
            saved.append(path)
        return saved
