"""Request checks shared by the run, tool and job routes."""

from __future__ import annotations

from typing import Any, Dict, List, Optional

from .catalog import ToolCatalog
from .errors import ApiError
from .settings import SettingsStore
from .storage import unique


def clamp(value: Optional[float], default: int, low: int, high: int) -> int:
    number = default if value is None else int(round(float(value)))
    return max(low, min(high, number))


def require_api_key(store: SettingsStore) -> None:
    if not store.api_key_configured():
        raise ApiError(400, "no_api_key", "No OpenAI API key is configured. Ask the admin to add one.")


def resolve_model(model: Optional[str], cfg: Dict[str, Any]) -> str:
    model = (model or "").strip() or cfg["default_model"]
    if model not in cfg["allowed_models"]:
        raise ApiError(400, "unknown_model",
                       f"Model '{model}' is not allowed. Choose one of: {', '.join(cfg['allowed_models'])}.")
    return model


def resolve_tools(names: List[str], catalog: ToolCatalog, respect_disabled: bool = True) -> List[str]:
    """Every name must be a known, available tool (and not turned off by the admin, for web runs)."""
    tools = unique(name.strip() for name in names if isinstance(name, str) and name.strip())
    if not tools:
        raise ApiError(400, "bad_request", "Choose at least one tool.")
    for name in tools:
        available, reason = catalog.availability(name, respect_disabled)
        if not available:
            message = f"Unknown tool: {name}" if reason == "unknown tool" else f"{name} is not available: {reason}"
            raise ApiError(400, "unknown_tool", message)
    return tools
