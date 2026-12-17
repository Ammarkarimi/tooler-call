"""API keys the admin can manage: descriptions, masking, env export and the OpenAI key check."""

from __future__ import annotations

import os
import re
import time
from dataclasses import dataclass
from typing import Dict, List, Optional


@dataclass(frozen=True)
class SecretSpec:
    name: str
    label: str
    description: str
    required: bool
    docs_url: str


SECRET_SPECS: Dict[str, SecretSpec] = {
    "OPENAI_API_KEY": SecretSpec(
        "OPENAI_API_KEY", "OpenAI API key",
        "Required. Every agent and the LLM-backed tools call the OpenAI API with this key. "
        "Create one in the OpenAI dashboard (API keys).",
        True, "https://platform.openai.com/api-keys"),
    "NCBI_API_KEY": SecretSpec(
        "NCBI_API_KEY", "NCBI (PubMed) API key",
        "Optional and free. Raises the PubMed search rate limit from 3 to 10 requests per second. "
        "Create one in your NCBI account settings.",
        False, "https://www.ncbi.nlm.nih.gov/account/settings/"),
    "GITHUB_TOKEN": SecretSpec(
        "GITHUB_TOKEN", "GitHub token",
        "Optional and free. GitHub_Tool works without it at 60 GitHub API requests an hour per server; a token "
        "raises that to 5,000 and enables code search across GitHub. Use a fine-grained token with "
        "\"Public repositories\" read-only access and no other permissions.",
        False, "https://github.com/settings/personal-access-tokens/new"),
    "STACKEXCHANGE_KEY": SecretSpec(
        "STACKEXCHANGE_KEY", "Stack Exchange app key",
        "Optional and free. StackOverflow_Search_Tool works without it at 300 Stack Exchange requests a day per "
        "server (one search uses two); a key raises that to 10,000. Register an app on Stack Apps and copy its "
        "\"Key\" (not the client secret).",
        False, "https://stackapps.com/apps/oauth/register"),
}


def mask(value: Optional[str]) -> Optional[str]:
    """First 3 + "…" + last 4 characters; short values are fully hidden."""
    if not value:
        return None
    if len(value) < 12:
        return "…" + value[-2:] if len(value) >= 8 else "…"
    return f"{value[:3]}…{value[-4:]}"


# --------------------------------------------------------------------------- #
# Exporting stored keys to the process environment
# --------------------------------------------------------------------------- #
_EXPORTED: Dict[str, str] = {}
_BASELINE: Dict[str, Optional[str]] = {}


def env_original(name: str) -> Optional[str]:
    """The value ``name`` had in the environment before the server exported a stored key."""
    current = os.environ.get(name)
    if name in _EXPORTED and current == _EXPORTED[name]:
        return _BASELINE.get(name)
    return current


def export_env(name: str, value: Optional[str]) -> None:
    """Set ``name`` to ``value``, or restore the original environment value when ``value`` is None."""
    original = env_original(name)
    if value:
        _BASELINE[name] = original
        _EXPORTED[name] = value
        os.environ[name] = value
        return
    _EXPORTED.pop(name, None)
    _BASELINE.pop(name, None)
    if original is not None:
        os.environ[name] = original
    else:
        os.environ.pop(name, None)


# --------------------------------------------------------------------------- #
# OpenAI key check
# --------------------------------------------------------------------------- #
_CHAT_PREFIXES = ("gpt-", "o1", "o3", "o4", "chatgpt-")
_NON_CHAT_MARKERS = ("-audio", "-realtime", "-transcribe", "-tts", "-image", "embedding", "whisper", "dall-e",
                     "-instruct", "moderation", "-search-api")


def chat_models(model_ids: List[str]) -> List[str]:
    """Chat-capable model ids (gpt-*, o1/o3/o4*, chatgpt-*), sorted."""
    keep = []
    for model_id in model_ids:
        lower = model_id.lower()
        if lower.startswith(_CHAT_PREFIXES) and not any(marker in lower for marker in _NON_CHAT_MARKERS):
            keep.append(model_id)
    return sorted(set(keep))


@dataclass
class KeyCheck:
    ok: bool
    message: str
    latency_ms: int
    models: List[str]
    rejected: bool = False  # the key itself was refused (as opposed to a network problem)

    def public(self) -> dict:
        return {"ok": self.ok, "message": self.message, "latency_ms": self.latency_ms, "models": self.models}


def check_openai_key(value: str, timeout: float = 15.0) -> KeyCheck:
    """List models with ``value`` to see whether OpenAI accepts it. Never echoes the key."""
    import openai
    from openai import OpenAI

    start = time.monotonic()

    def elapsed() -> int:
        return int((time.monotonic() - start) * 1000)

    try:
        client = OpenAI(api_key=value, timeout=timeout, max_retries=0)
        models = chat_models([m.id for m in client.models.list()])
    except openai.AuthenticationError:
        return KeyCheck(False, "OpenAI rejected this key (HTTP 401). Check that it was copied completely.",
                        elapsed(), [], rejected=True)
    except openai.PermissionDeniedError:
        return KeyCheck(False, "OpenAI refused access with this key (HTTP 403). It may lack the models permission.",
                        elapsed(), [], rejected=True)
    except openai.RateLimitError:
        return KeyCheck(False, "OpenAI answered with HTTP 429 (rate limit or no remaining quota).", elapsed(), [])
    except openai.APITimeoutError:
        return KeyCheck(False, "The request to OpenAI timed out.", elapsed(), [])
    except openai.APIConnectionError:
        return KeyCheck(False, "Could not reach the OpenAI API (connection error).", elapsed(), [])
    except openai.APIStatusError as exc:
        return KeyCheck(False, f"OpenAI answered with HTTP {exc.status_code}.", elapsed(), [])
    except Exception as exc:  # pragma: no cover - unexpected client failure
        return KeyCheck(False, f"The key check failed ({type(exc).__name__}).", elapsed(), [])
    return KeyCheck(True, f"The key works. {len(models)} chat models available.", elapsed(), models)


def scrub(text: str, values: List[str]) -> str:
    """Replace any secret value (and obvious key-shaped strings) in ``text`` with a masked form."""
    for value in values:
        if value and len(value) >= 6 and value in text:
            text = text.replace(value, mask(value) or "…")
    return re.sub(r"\bsk-[A-Za-z0-9_\-]{16,}|\bgh[pousr]_[A-Za-z0-9]{30,}|\bgithub_pat_[A-Za-z0-9_]{30,}",
                  lambda m: mask(m.group(0)) or "…", text)
