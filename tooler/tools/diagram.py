"""Diagram_Generator_Tool: architecture diagrams, flowcharts, sequence, class, ER and state diagrams as PNG images.

The model writes Graphviz (DOT) or Mermaid source; Kroki (https://kroki.io, free, no key) renders it. If the
source has an error, the renderer's message goes back to the model for a fix. If Kroki cannot be reached,
Graphviz diagrams are rendered with ``dot`` in OpenAI's code-interpreter sandbox instead.

``TOOLER_KROKI_URL`` points at a self-hosted Kroki; ``off`` keeps diagram text on this server and OpenAI only
(Graphviz in the sandbox).
"""

from __future__ import annotations

import os
import re
import time
import uuid
from typing import Any, Dict, List, Literal, Optional, Tuple

import requests
from pydantic import BaseModel

from . import sandbox
from .base import BaseTool, time_left
from .github_api import USER_AGENT

KROKI = "https://kroki.io"
LANGUAGES = ("graphviz", "mermaid", "plantuml", "d2")
LANGUAGE_ALIASES = {"dot": "graphviz", "gv": "graphviz", "mmd": "mermaid", "puml": "plantuml", "uml": "plantuml"}
EXTENSIONS = {"graphviz": "dot", "mermaid": "mmd", "plantuml": "puml", "d2": "d2"}
MERMAID_START = re.compile(
    r"^\s*(%%\{.*?\}%%\s*)?(graph|flowchart|sequenceDiagram|classDiagram|erDiagram|stateDiagram(-v2)?|gantt|pie|"
    r"mindmap|timeline|journey|gitGraph|quadrantChart|requirementDiagram|C4\w+|sankey-beta|xychart-beta|block-beta|"
    r"architecture-beta|packet-beta|kanban)\b", re.S)
MAX_SOURCE = 50_000
MAX_CONTEXT = 20_000
PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
FIX_ROUNDS = 2
EXECUTOR = ("You execute code for a program. Your first action is one code interpreter call whose code is exactly the "
            "code in the user's message, character for character: do not inspect files or change anything first. "
            "After it runs, reply with 'RESULT:' followed by the printed output, and nothing else.")

WRITER_PROMPT = """You write diagram source code that renders on the first try.

Language: use {language_rule}

Rules:
- Draw what the description and context say. Do not invent components, steps or relations they do not imply.
- Short labels (at most about 6 words). At most about 40 nodes: group or summarize beyond that.
- Graphviz: a digraph; rankdir=LR for pipelines and request flows, TB for hierarchies. Shape it like this:
  digraph G {{
    graph [fontname="Helvetica", rankdir=LR];
    node [shape=box, style="rounded,filled", fillcolor="#eef2ff", color="#6366f1", fontname="Helvetica"];
    edge [fontname="Helvetica", fontsize=10];
    "Step one" -> "Step two";
  }}
  Quote every ID and label. Use subgraph cluster_<name> with a label for layers, services or modules;
  cylinders for databases, folders/notes/diamonds where they help.
- Mermaid: put labels with spaces or punctuation in quotes, e.g. A["Load config (YAML)"]; no HTML, no
  %%{{init}}%% directives, no click handlers or links.
- 'source' holds only the diagram code: no markdown fences, no explanation."""


class DiagramSource(BaseModel):
    language: Literal["graphviz", "mermaid"]
    title: str
    source: str


class DiagramFix(BaseModel):
    source: str
    change: str


def kroki_base() -> Optional[str]:
    value = (os.getenv("TOOLER_KROKI_URL") or KROKI).strip().rstrip("/")
    return None if value.lower() in ("off", "none", "0", "false", "") else value


def normalize_language(value: str) -> Optional[str]:
    value = (value or "").strip().lower()
    value = LANGUAGE_ALIASES.get(value, value)
    return value if value in LANGUAGES else None


def detect_language(source: str) -> Optional[str]:
    text = re.sub(r"^\s*(//|#)[^\n]*\n", "", source.strip())
    if re.match(r"^\s*(strict\s+)?(di)?graph\b[^{\n]*\{", text, re.I):
        return "graphviz"
    if re.match(r"^\s*@start(uml|mindmap|gantt|wbs|json|yaml)\b", text):
        return "plantuml"
    if MERMAID_START.match(text):
        return "mermaid"
    return None


def strip_fences(source: str) -> str:
    match = re.search(r"```[\w-]*\n(.*?)```", source or "", re.S)
    return (match.group(1) if match else source or "").strip()


DOT_HEADER = re.compile(r'^\s*(strict\s+)?(di)?graph\s*("[^"]*"|[\w.]+)?\s*\{', re.I)
DOT_ATTRIBUTES_AS_HEADER = re.compile(r"^\s*(?:di)?graph\s*(\[[^\]]*\])\s*;?\s*\{", re.I)


def repair_dot(source: str) -> str:
    """Fix the commonest slip in model-written DOT before rendering: graph attributes where the graph header
    belongs ('graph [fontname="Helvetica"] {'), or statements with no 'digraph G { ... }' around them."""
    text = source.strip()
    kind = "digraph" if "->" in text or "--" not in text else "graph"
    match = DOT_ATTRIBUTES_AS_HEADER.match(text)
    if match:
        return f"{kind} G {{\n  graph {match.group(1)};{text[match.end():]}"
    body = re.sub(r"^(\s*(//|#)[^\n]*\n)+", "", text)
    if body and not DOT_HEADER.match(body) and re.search(r"->|--|\bnode\s*\[", body):
        return f"{kind} G {{\n{text}\n}}"
    return source


def sharpen(language: str, source: str) -> str:
    """Graphviz renders at 72 dpi by default, too small to read on screens; a later dpi in the source wins."""
    if language == "graphviz" and "dpi" not in source:
        return re.sub(r"\{", "{\n  graph [dpi=144];", source, count=1)
    return source


class RenderError(Exception):
    """The renderer rejected the source (``syntax`` True) or could not be reached."""

    def __init__(self, message: str, syntax: bool) -> None:
        super().__init__(message)
        self.syntax = syntax


def render_kroki(base: str, language: str, source: str, timeout: float,
                 session: Optional[requests.Session] = None) -> bytes:
    http = session or requests
    try:
        response = http.post(f"{base}/{language}/png", data=source.encode("utf-8"), timeout=max(3.0, timeout),
                             headers={"Content-Type": "text/plain", "User-Agent": USER_AGENT})
    except requests.RequestException as exc:
        raise RenderError(f"Kroki could not be reached: {type(exc).__name__}", syntax=False) from exc
    if response.status_code == 400:
        raise RenderError(response.text.strip()[:1500] or "the renderer rejected the source", syntax=True)
    if response.status_code != 200 or not response.content.startswith(PNG_MAGIC):
        raise RenderError(f"Kroki answered HTTP {response.status_code}", syntax=False)
    return response.content


class Diagram_Generator_Tool(BaseTool):
    tool_category = "Software engineering"
    require_llm_engine = True
    load_with_all = False

    def __init__(self, model_string: Optional[str] = None) -> None:
        super().__init__(
            tool_name="Diagram_Generator_Tool",
            tool_description=(
                "Draws software diagrams as PNG images: architecture and component diagrams, flowcharts, request "
                "and data flows, sequence, class, entity-relationship (database), state and dependency diagrams, "
                "mind maps and timelines. Describe the diagram in plain words (and pass code, a file list or notes "
                "as context), or give Graphviz/Mermaid/PlantUML/D2 source to render. Returns the image and its "
                "source code."),
            tool_version="1.0.0",
            input_types={
                "description": "str - What to draw, e.g. 'sequence diagram of the OAuth login flow' (optional if "
                               "source is given).",
                "context": "str - Code, a file list, a schema or notes the diagram must be based on (optional).",
                "source": "str - Diagram source to render as it is: Graphviz DOT, Mermaid, PlantUML or D2 (optional).",
                "language": "str - 'graphviz' or 'mermaid' to choose the language the diagram is written in "
                            "(optional).",
            },
            output_type=("dict - {'image': path of the PNG, 'title', 'language', 'source': the diagram code, "
                         "'renderer', 'notes'}."),
            demo_commands=[
                {"command": "execution = tool.execute(description='Architecture of a web app: React frontend, "
                            "FastAPI backend, PostgreSQL, Redis cache, Celery workers')",
                 "description": "An architecture diagram from a description."},
                {"command": "execution = tool.execute(description='ER diagram', context='users(id, email); "
                            "orders(id, user_id -> users.id, total)')",
                 "description": "A database diagram from a schema."},
                {"command": "execution = tool.execute(source='sequenceDiagram\\n  Browser->>API: POST /login\\n  "
                            "API-->>Browser: 200 + cookie')",
                 "description": "Render existing Mermaid source."},
            ],
            user_metadata={
                "limitations": [
                    "Diagrams are drawn from what it is given; it does not read repositories itself (pass the "
                    "relevant code or GitHub_Tool output as context).",
                    "Rendering uses the public Kroki service unless TOOLER_KROKI_URL says otherwise.",
                ],
                "best_practices": [
                    "Name the diagram type (sequence, ER, architecture...) and the parts that must appear.",
                    "Pass the actual code or schema as context for accurate diagrams.",
                ],
            },
            model_string=model_string,
        )

    # ------------------------------------------------------------------ #
    def execute(self, description: str = "", context: str = "", source: str = "",
                language: str = "") -> Dict[str, Any]:
        description, source = (description or "").strip(), strip_fences(source)
        if not description and not source:
            return {"error": "Describe the diagram in 'description' or give its code in 'source'."}
        wanted = normalize_language(language) if language else None
        if language and not wanted:
            return {"error": f"Unknown language '{language}'. Use one of: {', '.join(LANGUAGES)}."}
        if len(source) > MAX_SOURCE:
            return {"error": f"The diagram source is over {MAX_SOURCE // 1000} KB."}
        deadline = time.monotonic() + max(15.0, min(time_left(90.0) - 3.0, 90.0))
        remaining = lambda: deadline - time.monotonic()  # noqa: E731
        base = kroki_base()
        notes: List[str] = []
        if source:
            lang = detect_language(source) or wanted
            if not lang:
                return {"error": "Could not tell the diagram language; pass language='graphviz', 'mermaid', "
                                 "'plantuml' or 'd2'."}
            title = description or "Diagram"
        else:
            if not base and wanted not in (None, "graphviz"):
                notes.append(f"{wanted} needs Kroki, which is turned off here; the diagram is drawn with Graphviz.")
                wanted = "graphviz"
            try:
                spec = self._write(description, (context or "")[:MAX_CONTEXT], wanted if base else "graphviz")
            except Exception as exc:  # the model call failed
                return {"error": f"Could not write the diagram: {exc}"}
            source = strip_fences(spec.source)
            lang, title = detect_language(source) or spec.language, spec.title.strip() or "Diagram"
            if (context or "") and len(context) > MAX_CONTEXT:
                notes.append(f"Only the first {MAX_CONTEXT // 1000} KB of the context were used.")
        image, renderer, source, fix_notes = self._render(lang, source, base, remaining)
        notes += fix_notes
        result: Dict[str, Any] = {"title": title, "language": lang, "source": source}
        if image is None:
            result["error"] = renderer
            result["notes"] = notes + ["The source is included so it can be fixed or rendered elsewhere."]
            return result
        path = self._save(title, image)
        result.update({"image": path, "files": [path], "renderer": renderer})
        if notes:
            result["notes"] = notes
        return result

    # ------------------------------------------------------------------ #
    def _write(self, description: str, context: str, language: Optional[str]) -> DiagramSource:
        from ..engine import create_llm_engine

        if language == "graphviz":
            rule = ("Graphviz (DOT) only, never Mermaid, whatever the diagram type (for a sequence diagram, draw the "
                    "participants as nodes and the messages as numbered edges).")
        elif language == "mermaid":
            rule = "Mermaid."
        else:
            rule = ("Mermaid for sequence, class, ER, state, gantt, timeline, mind map and pie diagrams; Graphviz "
                    "(DOT) for architecture, flowcharts, data or request flows, dependency graphs and trees.")
        prompt = f"Diagram to draw:\n{description}"
        if context:
            prompt += f"\n\nContext (the diagram must match it):\n{context}"
        engine = create_llm_engine(self.model_string, is_multimodal=False)
        spec = engine(prompt, response_format=DiagramSource, system_prompt=WRITER_PROMPT.format(language_rule=rule))
        if not isinstance(spec, DiagramSource):
            text = strip_fences(str(spec))
            spec = DiagramSource(language=detect_language(text) or "graphviz", title="Diagram", source=text)
        if language in ("graphviz", "mermaid"):
            spec.language = language
        return spec

    def _fix(self, language: str, source: str, error: str) -> Optional[DiagramFix]:
        from ..engine import create_llm_engine

        prompt = (f"This {language} diagram does not render. Renderer error:\n{error}\n\nSource:\n{source}\n\n"
                  "Return the corrected source (same diagram, only the fix) and one line saying what changed.")
        try:
            fix = create_llm_engine(self.model_string, is_multimodal=False)(prompt, response_format=DiagramFix)
        except Exception:
            return None
        return fix if isinstance(fix, DiagramFix) and fix.source.strip() else None

    def _render(self, language: str, source: str, base: Optional[str],
                remaining) -> Tuple[Optional[bytes], str, str, List[str]]:
        """(png, renderer, final source, notes); on failure png is None and renderer holds the error."""
        notes: List[str] = []
        last_error = "nothing rendered"
        for attempt in range(FIX_ROUNDS + 1):
            if language == "graphviz" and repair_dot(source) != source:
                source = repair_dot(source)
                notes.append("Added the graph header the source was missing.")
            if base:
                try:
                    return (render_kroki(base, language, sharpen(language, source), min(20.0, remaining() - 2)),
                            "Kroki" if base == KROKI else f"Kroki ({base})", source, notes)
                except RenderError as exc:
                    last_error = str(exc)
                    if not exc.syntax:
                        base = None  # unreachable: try the sandbox below (Graphviz only)
                        notes.append(f"{last_error}.")
            if not base:
                if language != "graphviz":
                    return None, f"Could not render the {language} diagram: {last_error}", source, notes
                png, error = self._render_in_sandbox(sharpen(language, source), remaining)
                if png:
                    return png, "Graphviz in the OpenAI sandbox", source, notes
                last_error = error
                if not error.startswith("dot:") and "syntax error" not in error:
                    return None, f"Could not render the diagram: {error}", source, notes
            if attempt == FIX_ROUNDS or remaining() < 15:
                break
            fix = self._fix(language, source, last_error)
            if not fix or strip_fences(fix.source) == source:
                break
            source = strip_fences(fix.source)
            notes.append(f"The first source had an error ({last_error.splitlines()[0][:200]}); fixed: "
                         f"{fix.change.strip()[:200]}")
        return None, f"The diagram source does not render: {last_error}", source, notes

    def _render_in_sandbox(self, source: str, remaining) -> Tuple[Optional[bytes], str]:
        if remaining() < 15:
            return None, "not enough time left to render in the sandbox"
        try:
            client = sandbox.openai_client(max(10.0, remaining()))
            key = sandbox.container_key(self.output_dir)
            container = sandbox.ensure_container(client, key)
            token = uuid.uuid4().hex[:10]
            path = sandbox.upload(client, container, f"diagram_{token}.dot", source.encode("utf-8"))
            image = f"/mnt/data/diagram_{token}.png"
            code = ("import subprocess\n"
                    f"r = subprocess.run(['dot', '-Tpng', {path!r}, '-o', {image!r}], capture_output=True, text=True, "
                    "timeout=30)\n"
                    "print('exit', r.returncode)\nprint(r.stderr[-1500:])")
            run = sandbox.run_in_sandbox(client, key, sandbox.engineering_models(self.model_string), EXECUTOR,
                                         f"```python\n{code}\n```", container=container, done_marker="RESULT:",
                                         max_rounds=3, remaining=remaining)
            if run.error:
                return None, run.error
            output = next((o for o in reversed(run.outputs) if o.startswith("exit ")), "")
            if not output:
                return None, "the sandbox did not run the render command"
            if not output.startswith("exit 0"):
                error = output.split("\n", 1)[-1].strip().replace(path, "<input>")
                return None, f"dot: {error or 'failed'}"
            found = sandbox.find_container_file(client, run.container_id or container, re.escape(image) + "$")
            if not found:
                return None, "the sandbox did not produce an image"
            data = client.containers.files.content.retrieve(found[0], container_id=run.container_id or container)
            png = data.read()
            return (png, "") if png.startswith(PNG_MAGIC) else (None, "the sandbox returned a file that is not a PNG")
        except Exception as exc:
            return None, f"sandbox rendering failed: {type(exc).__name__}: {str(exc)[:200]}"

    def _save(self, title: str, png: bytes) -> str:
        folder = self.ensure_output_dir()
        stem = re.sub(r"[^a-z0-9]+", "_", title.lower()).strip("_")[:40] or "diagram"
        path = os.path.join(folder, f"{stem}.png")
        counter = 2
        while os.path.exists(path):
            path = os.path.join(folder, f"{stem}_{counter}.png")
            counter += 1
        with open(path, "wb") as handle:
            handle.write(png)
        return path


__all__ = ["Diagram_Generator_Tool", "detect_language", "render_kroki", "kroki_base", "RenderError"]
