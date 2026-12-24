"""Tool cards: the standard wrapper every tool implements (paper §2.2).

A tool card is a tool ``execute`` function plus metadata that the planner and
executor read: name, description, version, input types, output type, demo
commands, and optional user metadata such as limitations and best practices.

To add a tool, subclass :class:`BaseTool`, fill in the metadata in
``__init__``, implement ``execute``, and register it (see ``tooler/tools/__init__.py``
or :func:`tooler.toolbox.register_tool`). Nothing else in the framework changes.
"""

from __future__ import annotations

import os
import time
from contextvars import ContextVar
from typing import Any, Dict, List, Optional, Tuple

# When the current tool call must finish (time.monotonic()), set by the command executor.
_DEADLINE: ContextVar[Optional[float]] = ContextVar("tooler_tool_deadline", default=None)


def set_tool_deadline(deadline: Optional[float]) -> None:
    """Called by the executor (inside the tool call's context) before ``execute`` runs."""
    _DEADLINE.set(deadline)


def time_left(default: float) -> float:
    """Seconds the current tool call has left: the executor's timeout, else ``default``.

    Slow tools use it to finish with what they have instead of being cut off.
    """
    deadline = _DEADLINE.get()
    if deadline is None:
        return default
    return deadline - time.monotonic()


class BaseTool:
    # Tools that call an LLM receive the solver's model in ``model_string``.
    require_llm_engine: bool = False
    # Tools with load_with_all = False load only when named explicitly.
    load_with_all: bool = True
    # Shown in the apps' tool picker and used by the tool router (see tooler/tools/extra/_common.py CATEGORIES).
    tool_category: str = "General"

    def __init__(self, tool_name: str = "", tool_description: str = "", tool_version: str = "1.0.0",
                 input_types: Optional[Dict[str, str]] = None, output_type: str = "",
                 demo_commands: Optional[List[Dict[str, str]]] = None, output_dir: Optional[str] = None,
                 user_metadata: Optional[Dict[str, Any]] = None, model_string: Optional[str] = None) -> None:
        self.tool_name = tool_name
        self.tool_description = tool_description
        self.tool_version = tool_version
        self.input_types = input_types or {}
        self.output_type = output_type
        self.demo_commands = demo_commands or []
        self.output_dir = output_dir or os.path.join(".tooler_cache", "tool_outputs")
        self.user_metadata = user_metadata or {}
        self.model_string = model_string

    # ------------------------------------------------------------------ #
    def get_metadata(self) -> Dict[str, Any]:
        """The tool card the planner and executor see."""
        metadata: Dict[str, Any] = {
            "tool_name": self.tool_name,
            "tool_description": self.tool_description,
            "tool_version": self.tool_version,
            "input_types": self.input_types,
            "output_type": self.output_type,
            "demo_commands": self.demo_commands,
            "require_llm_engine": self.require_llm_engine,
        }
        if self.user_metadata:
            metadata["user_metadata"] = self.user_metadata
        return metadata

    def set_custom_output_dir(self, output_dir: str) -> None:
        self.output_dir = output_dir

    def set_llm_engine(self, model_string: str) -> None:
        self.model_string = model_string

    @classmethod
    def check_available(cls) -> Tuple[bool, str]:
        """Override to report missing keys or packages; unavailable tools are skipped."""
        return True, ""

    def execute(self, *args: Any, **kwargs: Any) -> Any:
        raise NotImplementedError("Subclasses must implement the execute method.")

    # Helpers ----------------------------------------------------------- #
    def ensure_output_dir(self) -> str:
        os.makedirs(self.output_dir, exist_ok=True)
        return self.output_dir
