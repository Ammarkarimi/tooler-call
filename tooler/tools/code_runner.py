"""Code_Runner_Tool: run, test and debug code in OpenAI's sandbox (Python, JavaScript, Go, Java, C, C++, shell).

Code is uploaded into the run's sandbox container exactly as given (the model does not retype it), and files
from a public GitHub repository can be loaded too. The model then runs it, writes and runs tests, or fixes it,
and reports the real output. Nothing runs on this server.
"""

from __future__ import annotations

import io
import re
import tarfile
import time
from typing import Any, Dict, List, Optional, Tuple

from . import sandbox
from .base import BaseTool, time_left
from .github_api import SNAPSHOTS, GitHubClient, GitHubError, list_matching, parse_repo

EXTENSIONS = {"python": "py", "javascript": "js", "go": "go", "java": "java", "c": "c", "cpp": "cpp", "bash": "sh"}
ALIASES = {"py": "python", "python3": "python", "js": "javascript", "node": "javascript", "nodejs": "javascript",
           "golang": "go", "c++": "cpp", "cxx": "cpp", "sh": "bash", "shell": "bash"}
MAX_REPO_FILES = 300
MAX_REPO_BYTES = 4 * 1024 * 1024
MAX_STEPS_SHOWN = 8

INSTRUCTIONS = """You are a software engineer with a sandbox: Linux with Python 3 (pytest and coverage installed), Node.js, Go, Java (javac and java), gcc and g++, and git. There is no internet, so packages cannot be installed.
Run programs in other languages from Python with subprocess.run([...], capture_output=True, text=True, timeout=60) and print the return code, stdout and stderr.
Rules:
- Do all the work in this turn. Never end by announcing what you will do next.
- The files named in the task are already in the sandbox. Use them as they are: do not retype or edit provided code unless the task asks for a change, and then write the changed version to a new file.
- Report only real output. Quote errors exactly. Never invent results.
- If the program or tests fail and the task asks for a fix, fix it and run it again (at most 3 attempts).
- Tests must check the intended, correct behavior (from the code's purpose, names, docs and the task), never just its current output. A failing test means you found a bug: do not change expected values to make tests pass; report the failure.
- If the expected result is unclear, say what the code does and what it probably should do.
- If something cannot run here (it needs the internet, a missing package or a GUI), say so plainly.
When everything is done, write your final message. Start it with RESULT: and give what you ran, the outcome (exit code, tests passed and failed, the key output) and, if you changed the code, the final version in a fenced code block."""
DONE = "RESULT:"


def guess_language(code: str) -> str:
    text = code or ""
    if re.search(r"^\s*package\s+main\b", text, re.M) or re.search(r"\bfunc\s+main\s*\(", text):
        return "go"
    if re.search(r"\bpublic\s+(final\s+)?class\s+\w+|public\s+static\s+void\s+main\s*\(", text):
        return "java"
    if re.search(r"#include\s*<(iostream|vector|string|map|algorithm|memory)>|\bstd::|\bcout\s*<<", text):
        return "cpp"
    if re.search(r"#include\s*[<\"]", text):
        return "c"
    if re.match(r"\s*#!.*\b(ba)?sh\b", text):
        return "bash"
    if re.search(r"\bconsole\.log\(|\brequire\(['\"]|^\s*(const|let)\s+\w+\s*=|=>\s*[{(]|\bfunction\s+\w+\s*\(", text, re.M):
        return "javascript"
    return "python"


def normalize_language(language: str, code: str) -> str:
    name = (language or "").strip().lower()
    name = ALIASES.get(name, name)
    return name if name in EXTENSIONS else guess_language(code)


def file_name_for(language: str, code: str) -> str:
    if language == "java":
        match = re.search(r"\bpublic\s+(?:final\s+)?class\s+(\w+)", code)
        return f"{match.group(1) if match else 'Main'}.java"
    return f"main.{EXTENSIONS[language]}"


def select_repo_files(snapshot: Any, patterns: List[str]) -> Tuple[List[Tuple[str, bytes]], bool]:
    """The snapshot's text files (those matching ``patterns``) within the upload limits; True if some were left out."""
    paths = sorted(f.path for f in snapshot.text_files())
    if patterns:
        chosen: List[str] = []
        for pattern in patterns:
            chosen += [p for p in list_matching(paths, pattern) if p not in chosen]
        paths = chosen
    files: List[Tuple[str, bytes]] = []
    total = 0
    for path in paths:
        data = (snapshot.read(path) or "").encode("utf-8")
        if len(files) >= MAX_REPO_FILES or total + len(data) > MAX_REPO_BYTES:
            return files, True
        files.append((path, data))
        total += len(data)
    return files, False


def make_archive(files: List[Tuple[str, bytes]]) -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        for path, data in files:
            info = tarfile.TarInfo(path)
            info.size = len(data)
            archive.addfile(info, io.BytesIO(data))
    return buffer.getvalue()


RUN_COMMANDS = {
    "python": [["python3", "{file}"]],
    "javascript": [["node", "{file}"]],
    "go": [["go", "run", "{file}"]],
    "java": [["javac", "{file}"], ["java", "{stem}"]],
    "c": [["gcc", "{file}", "-o", "prog", "-lm"], ["./prog"]],
    "cpp": [["g++", "{file}", "-o", "prog"], ["./prog"]],
    "bash": [["bash", "{file}"]],
}


def setup_code(archive_path: str, language: str = "", file_name: str = "") -> str:
    """Code the model runs first: unpack the files with their real names and run the program once."""
    lines = [
        "import os, subprocess, tarfile",
        f"tarfile.open({archive_path!r}).extractall('/mnt/data/work', filter='data')",
        "os.chdir('/mnt/data/work')",
        "print('Files:', sorted(os.listdir('.'))[:50])",
    ]
    if language and file_name:
        stem = file_name.rsplit(".", 1)[0]
        lines += [
            "def run(cmd):",
            "    try:",
            "        p = subprocess.run(cmd, capture_output=True, text=True, timeout=20, input='')",
            "    except subprocess.TimeoutExpired:",
            "        print('$', ' '.join(cmd), '-> stopped after 20 seconds'); return None",
            "    print('$', ' '.join(cmd)); print('exit code:', p.returncode)",
            "    print('stdout:', p.stdout[-3000:]); print('stderr:', p.stderr[-3000:])",
            "    return p",
        ]
        commands = [[part.format(file=file_name, stem=stem) for part in cmd] for cmd in RUN_COMMANDS[language]]
        if len(commands) == 1:
            lines.append(f"run({commands[0]!r})")
        else:
            lines.append(f"p = run({commands[0]!r})")
            lines.append(f"if p is not None and p.returncode == 0: run({commands[1]!r})")
    return "\n".join(lines)


class Code_Runner_Tool(BaseTool):
    tool_category = "Software engineering"
    require_llm_engine = True
    load_with_all = False

    def __init__(self, model_string: Optional[str] = None) -> None:
        super().__init__(
            tool_name="Code_Runner_Tool",
            tool_description=(
                "Runs, tests and debugs code in an isolated sandbox: Python, JavaScript (Node.js), Go, Java, C, C++ "
                "and shell. Give it code (it runs exactly as given) and/or files from a public GitHub repository, "
                "and say what to do: run it, write and run unit tests, reproduce a bug, or fix the code until it "
                "works. It returns the real output, test results and any fixed code."),
            tool_version="1.0.0",
            input_types={
                "task": "str - What to do, e.g. 'Run this and explain the error', 'Write pytest tests for "
                        "add() and run them', 'Fix the bug so the tests pass'.",
                "code": "str - The code (optional if repo is given). It is saved to a file and run as is.",
                "language": "str - python, javascript, go, java, c, cpp or bash (optional; detected from the code).",
                "repo": "str - A public GitHub repository as owner/name or URL whose files to load (optional).",
                "paths": "str - Comma-separated files, folders or globs from the repository to load (optional; "
                         "default: the whole repository within the size limit).",
            },
            output_type=("dict - {'result': summary of what ran and the outcome (with fixed code if any), "
                         "'steps': [{'code', 'output'}] as executed, 'language', 'files': images produced}."),
            demo_commands=[
                {"command": 'execution = tool.execute(task="Run this and tell me why it fails", '
                            'code="nums = [1, 2, 3]\\nprint(nums[3])")',
                 "description": "Run a snippet and explain the error."},
                {"command": 'execution = tool.execute(task="Write unit tests for is_prime and run them", '
                            'code="function isPrime(n) { for (let i = 2; i < n; i++) if (n % i === 0) return false; '
                            'return n > 1; }", language="javascript")',
                 "description": "Write and run tests for JavaScript code."},
                {"command": 'execution = tool.execute(task="Run the tests in tests/ and summarize failures", '
                            'repo="owner/name", paths="src, tests")',
                 "description": "Run a repository's tests (standard library and preinstalled packages only)."},
            ],
            user_metadata={
                "limitations": [
                    "No internet in the sandbox: it cannot install packages, so code that needs third-party "
                    "libraries (other than common Python ones such as numpy and pandas) cannot run.",
                    f"Repository files: text files only, at most {MAX_REPO_FILES} files and "
                    f"{MAX_REPO_BYTES // (1024 * 1024)} MB.",
                    "No GUI, network servers or long-running processes; each command is stopped after about "
                    "a minute.",
                    "Each run that uses the sandbox starts one sandbox session, billed by OpenAI (about $0.03).",
                ],
                "best_practices": [
                    "Pass the code in 'code' rather than describing it, so it runs exactly as written.",
                    "Say clearly whether to only run, to test, or to fix.",
                    "For calculations, prefer Python_Code_Generator_Tool.",
                ],
            },
            model_string=model_string,
        )

    @staticmethod
    def _client(timeout: float) -> Any:
        return sandbox.openai_client(timeout)

    def execute(self, task: str, code: str = "", language: str = "", repo: str = "", paths: str = "") -> Dict[str, Any]:
        if not (task or "").strip():
            return {"error": "Say what to do in 'task'."}
        if not (code or "").strip() and not (repo or "").strip():
            return {"error": "Give the code to run in 'code', or a repository in 'repo'."}
        deadline = time.monotonic() + max(15.0, min(time_left(180.0) - 3.0, 180.0))
        remaining = lambda: deadline - time.monotonic()  # noqa: E731
        client = self._client(max(10.0, remaining()))
        key = sandbox.container_key(self.output_dir)
        notes: List[str] = []
        prompt_parts = [f"Task: {task.strip()}"]
        result: Dict[str, Any] = {}

        lang, file_name = "", ""
        files: List[Tuple[str, bytes]] = []
        if (code or "").strip():
            lang = normalize_language(language, code)
            file_name = file_name_for(lang, code)
            files.append((file_name, code.encode("utf-8")))
            result["language"] = lang
        if (repo or "").strip():
            target = parse_repo(repo)
            if not target:
                return {"error": f"'{repo}' is not a GitHub repository. Use owner/name or a github.com URL."}
            try:
                github = GitHubClient(time_left=remaining)
                meta = github.repo(*target)
                snapshot = SNAPSHOTS.get(github, *meta["full_name"].split("/", 1), meta.get("default_branch") or "HEAD")
            except GitHubError as exc:
                return {"error": str(exc)}
            patterns = [p.strip() for p in (paths or "").split(",") if p.strip()]
            repo_files, partial = select_repo_files(snapshot, patterns)
            if not repo_files:
                return {"error": f"No text files in {snapshot.full_name} match '{paths}'."}
            prefix = "repo/" if files else ""
            files += [(prefix + path, data) for path, data in repo_files]
            prompt_parts.append(f"The repository {snapshot.full_name} (commit {(snapshot.commit or snapshot.ref)[:12]}, "
                                f"{len(repo_files)} files) is unpacked in /mnt/data/work/{prefix}.")
            result.update({"repository": snapshot.full_name, "commit": snapshot.commit,
                           "repo_files_loaded": len(repo_files)})
            if partial:
                notes.append(f"Only {len(repo_files)} files were loaded (limit {MAX_REPO_FILES} files / "
                             f"{MAX_REPO_BYTES // (1024 * 1024)} MB); pass 'paths' to choose.")
        if file_name:
            prompt_parts.append(f"The code to work on is /mnt/data/work/{file_name} ({lang}), exactly as given.")

        container: Optional[str] = None
        try:
            container = sandbox.ensure_container(client, key)
            archive_path = sandbox.upload(client, container, "work.tar.gz", make_archive(files))
            prompt_parts.append("First run exactly this code; it unpacks the files"
                                + (" and runs the program once" if file_name else "") + ":\n```python\n"
                                + setup_code(archive_path, lang, file_name) + "\n```\nThen do the task.")
        except Exception as exc:  # uploads unavailable: pass the code inline instead
            container = None
            sandbox.forget_container(key)
            if (repo or "").strip():
                return {"error": f"Could not upload the repository files to the sandbox: {type(exc).__name__}: {exc}"}
            prompt_parts.append(f"Save this {lang} code to /mnt/data/work/{file_name} exactly as given, run it, then "
                                f"do the task:\n```{lang}\n{code}\n```")
        run = sandbox.run_in_sandbox(client, key, sandbox.engineering_models(self.model_string), INSTRUCTIONS,
                                     "\n\n".join(prompt_parts), container=container, done_marker=DONE,
                                     remaining=remaining)
        if run.error:
            return {"error": run.error, **result}
        steps = [{"code": c[:4000], "output": o[-4000:]} for c, o in zip(run.cells, run.outputs)]
        if len(steps) > MAX_STEPS_SHOWN:
            notes.append(f"{len(steps) - MAX_STEPS_SHOWN} earlier steps are not shown.")
            steps = steps[-MAX_STEPS_SHOWN:]
        result.update({"result": run.answer, "steps": steps, "runner": "sandbox (OpenAI code interpreter)"})
        if not run.cells:
            result["error"] = "The model did not run any code."
        elif not run.finished:
            notes.append("The sandbox stopped before the model gave a final answer; the steps show what ran.")
        saved = sandbox.save_images(client, run, self.output_dir)
        if saved:
            result["files"] = saved
        if notes:
            result["notes"] = notes
        return result
