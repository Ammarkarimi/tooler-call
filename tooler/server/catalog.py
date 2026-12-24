"""Tool cards for the apps: summaries for the composer, full cards for the Tools page."""

from __future__ import annotations

import threading
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple, Type

from ..tools.base import BaseTool
from ..toolbox import registered_tools


DISABLED_REASON = "Turned off by the admin"


class ToolCatalog:
    """Reads (and caches) every registered tool's card; availability is checked live.

    ``disabled`` returns the tools the admin turned off for web runs; they are
    reported as unavailable unless ``respect_disabled=False`` (admin-only uses
    such as trying a tool or running a benchmark).
    """

    def __init__(self, disabled: Optional[Callable[[], Iterable[str]]] = None) -> None:
        self._disabled = disabled or (lambda: ())
        self._cards: Dict[Type[BaseTool], Tuple[Optional[Dict[str, Any]], Optional[str]]] = {}
        self._lock = threading.Lock()

    def _card(self, cls: Type[BaseTool]) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
        with self._lock:
            if cls not in self._cards:
                try:
                    tool = cls(model_string=None) if getattr(cls, "require_llm_engine", False) else cls()
                    self._cards[cls] = (tool.get_metadata(), None)
                except Exception as exc:  # a broken tool must not break the catalog
                    self._cards[cls] = (None, f"failed to initialize: {type(exc).__name__}: {exc}")
            return self._cards[cls]

    def is_disabled(self, name: str) -> bool:
        return name in set(self._disabled())

    def availability(self, name: str, respect_disabled: bool = True) -> Tuple[bool, Optional[str]]:
        cls = registered_tools().get(name)
        if cls is None:
            return False, "unknown tool"
        if respect_disabled and self.is_disabled(name):
            return False, DISABLED_REASON
        card, error = self._card(cls)
        if card is None:
            return False, error
        try:
            ok, reason = cls.check_available()
        except Exception as exc:
            return False, f"availability check failed: {exc}"
        return bool(ok), (None if ok else (reason or "unavailable"))

    def summary(self, name: str, cls: Type[BaseTool]) -> Dict[str, Any]:
        card, _ = self._card(cls)
        available, reason = self.availability(name)
        input_types = (card or {}).get("input_types") or {}
        return {
            "name": name,
            "description": (card or {}).get("tool_description") or (cls.__doc__ or "").strip(),
            "category": str(getattr(cls, "tool_category", "General") or "General"),
            "available": available,
            "unavailable_reason": reason,
            "load_with_all": bool(getattr(cls, "load_with_all", True)),
            "requires_llm": bool(getattr(cls, "require_llm_engine", False)),
            "accepts_image": isinstance(input_types, dict) and "image" in input_types,
            "disabled_by_admin": self.is_disabled(name),
        }

    def summaries(self) -> List[Dict[str, Any]]:
        return [self.summary(name, cls) for name, cls in registered_tools().items()]

    def cards(self, default_tools: List[str]) -> List[Dict[str, Any]]:
        result = []
        for name, cls in registered_tools().items():
            card, _ = self._card(cls)
            card = card or {}
            result.append({
                **self.summary(name, cls),
                "version": str(card.get("tool_version") or ""),
                "input_types": dict(card.get("input_types") or {}),
                "output_type": str(card.get("output_type") or ""),
                "demo_commands": [{"command": str(d.get("command", "")), "description": str(d.get("description", ""))}
                                  for d in card.get("demo_commands") or [] if isinstance(d, dict)],
                "user_metadata": card.get("user_metadata") or None,
                "enabled_by_default": name in default_tools,
            })
        return result

    def available_names(self, names: List[str]) -> List[str]:
        return [name for name in names if self.availability(name)[0]]
