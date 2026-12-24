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
from typing import Any, Dict, Optional

from ..engine import create_llm_engine
from . import sandbox
from .base import BaseTool, time_left
from .sandbox import CONTAINER_IDLE, SANDBOX_MODEL_FALLBACK, _containers  # noqa: F401 (re-exported)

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
    tool_category = "Math"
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
        return sandbox.openai_client(timeout)

    def run_in_sandbox(self, query: str) -> Dict[str, Any]:
        """Let the model write and run the code in OpenAI's hosted code interpreter."""
        budget = max(10.0, min(time_left(120.0) - 3, 120.0))
        client = self._client(budget)
        run = sandbox.run_in_sandbox(client, sandbox.container_key(self.output_dir), self.model_string,
                                     SANDBOX_INSTRUCTIONS, query)
        if run.error:
            return {"error": run.error.replace("The sandbox failed", "The Python sandbox failed")}
        result: Dict[str, Any] = {
            "code": "\n\n# ---\n\n".join(run.cells),
            "printed_output": run.logs[-8000:],
            "result": run.answer,
            "runner": "sandbox (OpenAI code interpreter)",
        }
        if not run.cells:
            result["error"] = "The model did not run any code."
        saved = sandbox.save_images(client, run, self.output_dir)
        if saved:
            result["files"] = saved
        return result
