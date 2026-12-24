"""Toolbox loading (the paper's planner initialization, ``Initializer`` in the code).

Loads the enabled tool cards, drops tools whose requirements are missing, and
exposes ``available_tools`` (names) and ``toolbox_metadata`` (name -> card).
"""

from __future__ import annotations

from typing import Dict, Iterable, List, Optional, Type

from .tools.base import BaseTool

_REGISTRY: Dict[str, Type[BaseTool]] = {}


def register_tool(cls: Type[BaseTool]) -> Type[BaseTool]:
    """Register a tool class under its class name (usable as a decorator)."""
    _REGISTRY[cls.__name__] = cls
    return cls


def registered_tools() -> Dict[str, Type[BaseTool]]:
    """Built-in tools first, then any registered custom tools."""
    from .tools import BUILTIN_TOOLS

    registry = {cls.__name__: cls for cls in BUILTIN_TOOLS}
    registry.update(_REGISTRY)
    return registry


def normalize_tool_names(enabled_tools: Iterable[str] | str) -> List[str]:
    if isinstance(enabled_tools, str):
        enabled_tools = [t for t in enabled_tools.split(",")]
    return [t.strip() for t in enabled_tools if t and t.strip()]


class Toolbox:
    """Resolves enabled tool names to tool classes and their tool cards."""

    def __init__(self, enabled_tools: Iterable[str] | str = ("all",), model_string: Optional[str] = None,
                 extra_tools: Iterable[Type[BaseTool]] = (), verbose: bool = False) -> None:
        for cls in extra_tools:
            register_tool(cls)
        self.model_string = model_string
        self.verbose = verbose
        self.enabled_tools = normalize_tool_names(enabled_tools)
        self.tool_classes: Dict[str, Type[BaseTool]] = {}
        self.toolbox_metadata: Dict[str, dict] = {}
        self.categories: Dict[str, str] = {}
        self.unavailable: Dict[str, str] = {}
        self._load()

    @property
    def available_tools(self) -> List[str]:
        return list(self.tool_classes)

    def _requested(self) -> List[str]:
        registry = registered_tools()
        requested: List[str] = []
        for name in self.enabled_tools:
            if name.lower() == "all":
                requested += [n for n, cls in registry.items() if getattr(cls, "load_with_all", True)]
            else:
                requested.append(name)
        seen: set = set()
        return [n for n in requested if not (n in seen or seen.add(n))]

    def _load(self) -> None:
        registry = registered_tools()
        for name in self._requested():
            cls = registry.get(name)
            if cls is None:
                self.unavailable[name] = "unknown tool name"
                continue
            ok, reason = cls.check_available()
            if not ok:
                self.unavailable[name] = reason
                continue
            try:
                tool = self.instantiate(cls)
            except Exception as exc:
                self.unavailable[name] = f"failed to initialize: {exc}"
                continue
            self.tool_classes[name] = cls
            self.toolbox_metadata[name] = tool.get_metadata()
            self.categories[name] = getattr(cls, "tool_category", "General")
        if self.verbose:
            print(f"==> Toolbox ready: {self.available_tools}")
            for name, reason in self.unavailable.items():
                print(f"    skipped {name}: {reason}")

    def instantiate(self, cls: Type[BaseTool]) -> BaseTool:
        if getattr(cls, "require_llm_engine", False):
            return cls(model_string=self.model_string)
        return cls()

    def create(self, tool_name: str) -> BaseTool:
        return self.instantiate(self.tool_classes[tool_name])
