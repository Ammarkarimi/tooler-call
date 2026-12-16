"""Persistent server settings: admin-editable options, stored secrets and auth state.

Everything lives in ``<data dir>/settings.json`` (mode 0600)::

    {"config": {<only the options the admin changed>},
     "secrets": {"OPENAI_API_KEY": {"value": ..., "updated_at": ..., "last_test": {...}}},
     "admin": {"password_hash": ..., "version": 1},
     "access": {"code_hash": ..., "version": 1}}

Defaults are computed on read, so ``TOOLER_MODEL`` and newly registered tools
apply until the admin overrides them.
"""

from __future__ import annotations

import copy
import hashlib
import os
import threading
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from ..toolbox import registered_tools
from .errors import ApiError
from .secrets import SECRET_SPECS, env_original, export_env, mask, scrub
from .storage import now_iso, read_json, unique, write_json

DEFAULT_ALLOWED_MODELS = ["gpt-4o", "gpt-4o-mini", "gpt-4.1", "gpt-4.1-mini", "o4-mini"]

# USD per 1M tokens (input, output), editable by the admin.
DEFAULT_PRICING: Dict[str, Dict[str, float]] = {
    model: {"input_per_million": inp, "output_per_million": out}
    for model, inp, out in [
        ("gpt-4o", 2.50, 10.00), ("gpt-4o-mini", 0.15, 0.60), ("gpt-4.1", 2.00, 8.00),
        ("gpt-4.1-mini", 0.40, 1.60), ("gpt-4.1-nano", 0.10, 0.40), ("o4-mini", 1.10, 4.40),
        ("o3", 2.00, 8.00), ("gpt-5", 1.25, 10.00), ("gpt-5-mini", 0.25, 2.00), ("gpt-5-nano", 0.05, 0.40),
    ]
}

LIMIT_RANGES = {
    "max_steps_default": (1, 50), "max_steps_cap": (1, 50), "max_time_default": (10, 3600),
    "max_time_cap": (10, 3600), "tool_timeout": (5, 600), "max_concurrent_runs": (1, 16),
}

CONFIG_KEYS = ("app_name", "default_model", "allowed_models", "default_tools", "disabled_tools", "max_steps_default",
               "max_steps_cap",
               "max_time_default", "max_time_cap", "tool_timeout", "max_concurrent_runs", "share_verifier_feedback",
               "user_access", "pricing")


def default_tool_names() -> List[str]:
    return [name for name, cls in registered_tools().items() if getattr(cls, "load_with_all", True)]


# Off for web runs until the admin turns it on: it runs model-written code on the
# server, which can read any file the server can (including settings.json).
DEFAULT_DISABLED_TOOLS = ["Python_Code_Generator_Tool"]


def price_for(model: str, pricing: Dict[str, Dict[str, float]]) -> Optional[Dict[str, float]]:
    """Exact price, else the longest model-name prefix (``gpt-4o-mini-2024-07-18`` -> ``gpt-4o-mini``)."""
    if model in pricing:
        return pricing[model]
    matches = [key for key in pricing if key and model.startswith(key)]
    return pricing[max(matches, key=len)] if matches else None


def cost_usd(model: str, prompt_tokens: int, completion_tokens: int,
             pricing: Dict[str, Dict[str, float]]) -> float:
    price = price_for(model, pricing)
    if not price:
        return 0.0
    return (prompt_tokens * float(price.get("input_per_million", 0))
            + completion_tokens * float(price.get("output_per_million", 0))) / 1_000_000


class SettingsStore:
    """Thread-safe view of ``settings.json``."""

    def __init__(self, data_dir: Path) -> None:
        self.path = data_dir / "settings.json"
        self._lock = threading.RLock()
        self._data = self._load()
        self.on_change: List[Callable[[], None]] = []
        for name in SECRET_SPECS:
            stored = self._stored_secret(name)
            if stored:
                export_env(name, stored)

    # ------------------------------------------------------------------ storage
    def _load(self) -> Dict[str, Any]:
        data: Dict[str, Any] = {}
        if self.path.exists():
            loaded = read_json(self.path)
            if isinstance(loaded, dict):
                data = loaded
        for key in ("config", "secrets", "admin", "access"):
            if not isinstance(data.get(key), dict):
                data[key] = {}
        return data

    def _save(self) -> None:
        write_json(self.path, self._data, mode=0o600)

    # ------------------------------------------------------------------ options
    @staticmethod
    def defaults() -> Dict[str, Any]:
        default_model = os.getenv("TOOLER_MODEL") or "gpt-4o"
        return {
            "app_name": "Tooler",
            "default_model": default_model,
            "allowed_models": unique(DEFAULT_ALLOWED_MODELS + [default_model]),
            "default_tools": default_tool_names(),
            "disabled_tools": [t for t in DEFAULT_DISABLED_TOOLS if t in registered_tools()],
            "max_steps_default": 10,
            "max_steps_cap": 20,
            "max_time_default": 300,
            "max_time_cap": 1200,
            "tool_timeout": 120,
            "max_concurrent_runs": 2,
            "share_verifier_feedback": False,
            "user_access": "open",
            "pricing": copy.deepcopy(DEFAULT_PRICING),
        }

    def config(self) -> Dict[str, Any]:
        """Effective options (defaults overlaid with the admin's changes)."""
        with self._lock:
            merged = self.defaults()
            for key, value in self._data["config"].items():
                if key in merged:
                    merged[key] = copy.deepcopy(value)
            return merged

    def get(self, key: str) -> Any:
        return self.config()[key]

    def admin_view(self) -> Dict[str, Any]:
        """``AdminSettings``: every option plus the read-only ``access_code_set``."""
        cfg = self.config()
        view = {key: cfg[key] for key in CONFIG_KEYS if key != "pricing"}
        view["access_code_set"] = self.access_code_hash() is not None
        view["pricing"] = cfg["pricing"]
        return view

    def update(self, patch: Dict[str, Any], hash_access_code: Callable[[str], str]) -> Dict[str, Any]:
        """Validate and apply a partial update (``access_code`` is write-only)."""
        patch = {key: value for key, value in patch.items() if value is not None}
        access_code = patch.pop("access_code", None)
        with self._lock:
            merged = self.config()
            merged.update({k: v for k, v in patch.items() if k in CONFIG_KEYS})
            merged["allowed_models"] = unique(m.strip() for m in merged["allowed_models"] if m and m.strip())
            merged["default_model"] = str(merged["default_model"]).strip()
            merged["default_tools"] = unique(t.strip() for t in merged["default_tools"] if t and t.strip())
            merged["disabled_tools"] = unique(t.strip() for t in merged["disabled_tools"] if t and t.strip())
            merged["app_name"] = str(merged["app_name"]).strip()
            self._validate(merged, access_code)
            for key in CONFIG_KEYS:
                if key in patch:
                    self._data["config"][key] = merged[key]
            if access_code is not None:
                self._data["access"]["code_hash"] = hash_access_code(access_code)
                self._data["access"]["version"] = int(self._data["access"].get("version", 1)) + 1
            self._save()
        for callback in list(self.on_change):
            callback()
        return self.admin_view()

    def _validate(self, cfg: Dict[str, Any], access_code: Optional[str]) -> None:
        def invalid(message: str) -> ApiError:
            return ApiError(422, "validation_error", message)

        if not cfg["app_name"]:
            raise invalid("app_name must not be empty.")
        if not cfg["allowed_models"]:
            raise invalid("allowed_models must contain at least one model.")
        if cfg["default_model"] not in cfg["allowed_models"]:
            raise invalid(f"default_model '{cfg['default_model']}' must be one of allowed_models.")
        known = registered_tools()
        unknown = [t for t in cfg["default_tools"] + cfg["disabled_tools"] if t not in known]
        if unknown:
            raise ApiError(400, "unknown_tool", f"Unknown tool: {unknown[0]}")
        for key, (low, high) in LIMIT_RANGES.items():
            if not low <= int(cfg[key]) <= high:
                raise invalid(f"{key} must be between {low} and {high}.")
        if cfg["max_steps_default"] > cfg["max_steps_cap"]:
            raise invalid("max_steps_default must not exceed max_steps_cap.")
        if cfg["max_time_default"] > cfg["max_time_cap"]:
            raise invalid("max_time_default must not exceed max_time_cap.")
        if cfg["user_access"] not in ("open", "code"):
            raise invalid("user_access must be 'open' or 'code'.")
        if access_code is not None and len(access_code.strip()) < 4:
            raise invalid("access_code must have at least 4 characters.")
        if cfg["user_access"] == "code" and access_code is None and self.access_code_hash() is None:
            raise invalid("Set an access_code before switching user_access to 'code'.")
        for model, price in cfg["pricing"].items():
            if not model.strip():
                raise invalid("pricing model names must not be empty.")
            for field in ("input_per_million", "output_per_million"):
                value = price.get(field)
                if not isinstance(value, (int, float)) or value < 0:
                    raise invalid(f"pricing.{model}.{field} must be a non-negative number.")

    # ------------------------------------------------------------------ secrets
    def _stored_secret(self, name: str) -> Optional[str]:
        entry = self._data["secrets"].get(name) or {}
        value = entry.get("value")
        return value if isinstance(value, str) and value else None

    def secret_value(self, name: str) -> Optional[str]:
        """The active value: stored, else from the environment."""
        with self._lock:
            return self._stored_secret(name) or env_original(name) or None

    def api_key_configured(self) -> bool:
        return bool(self.secret_value("OPENAI_API_KEY"))

    def secret_status(self, name: str) -> Dict[str, Any]:
        spec = SECRET_SPECS[name]
        with self._lock:
            entry = self._data["secrets"].get(name) or {}
            stored = self._stored_secret(name)
            env_value = env_original(name) or None
            active = stored or env_value
            return {
                "name": spec.name,
                "label": spec.label,
                "description": spec.description,
                "required": spec.required,
                "configured": bool(active),
                "source": "settings" if stored else ("environment" if env_value else None),
                "masked": mask(active),
                "updated_at": entry.get("updated_at") if stored else None,
                "docs_url": spec.docs_url,
                "last_test": entry.get("last_test"),
            }

    def set_secret(self, name: str, value: str) -> None:
        with self._lock:
            entry = self._data["secrets"].setdefault(name, {})
            entry.update({"value": value, "updated_at": now_iso()})
            entry.pop("last_test", None)  # it described the previous key
            self._save()
            export_env(name, value)

    def delete_secret(self, name: str) -> None:
        with self._lock:
            entry = self._data["secrets"].get(name) or {}
            entry.pop("value", None)
            entry.pop("updated_at", None)
            entry.pop("last_test", None)
            self._data["secrets"][name] = entry
            self._save()
            export_env(name, None)

    def record_test(self, name: str, ok: bool, message: str) -> None:
        with self._lock:
            entry = self._data["secrets"].setdefault(name, {})
            entry["last_test"] = {"ok": ok, "message": message, "at": now_iso()}
            self._save()

    def scrub(self, text: str) -> str:
        """Mask every known secret value that appears in ``text``."""
        values = []
        with self._lock:
            for name in SECRET_SPECS:
                values += [self._stored_secret(name) or "", env_original(name) or "", os.environ.get(name, "")]
        return scrub(text, values)

    # ------------------------------------------------------------------ admin & access
    def password_hash(self) -> Optional[str]:
        with self._lock:
            return self._data["admin"].get("password_hash") or None

    def admin_version(self) -> int:
        with self._lock:
            return int(self._data["admin"].get("version", 1))

    def set_password_hash(self, password_hash: str) -> None:
        with self._lock:
            self._data["admin"]["password_hash"] = password_hash
            self._data["admin"]["version"] = self.admin_version() + 1
            self._save()

    def access_code_hash(self) -> Optional[str]:
        with self._lock:
            return self._data["access"].get("code_hash") or None

    def user_version(self) -> int:
        with self._lock:
            return int(self._data["access"].get("version", 1))


def env_password_fingerprint(password: str, secret: bytes) -> str:
    """Stable id of the env-provided admin password; changes when the password changes."""
    return hashlib.sha256(secret + password.encode("utf-8")).hexdigest()[:12]
