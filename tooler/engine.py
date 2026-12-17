"""OpenAI LLM engine used by every agent and LLM-backed tool.

Mirrors the role of ``octotools/engine/openai.py`` in the official OctoTools
code: one callable that accepts either a text prompt or a list of prompt parts
(text and raw image bytes), optionally returns a Pydantic structured output,
and can cache responses on disk.

Only the OpenAI API is required. The key is read from ``OPENAI_API_KEY``.
"""

from __future__ import annotations

import base64
import hashlib
import io
import json
import os
import re
import threading
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import Any, Callable, List, Optional, Sequence, Type, Union

from pydantic import BaseModel

DEFAULT_MODEL = os.getenv("TOOLER_MODEL", "gpt-4o")
DEFAULT_SYSTEM_PROMPT = "You are a helpful, creative, and smart assistant."

ContentPart = Union[str, bytes]
Content = Union[str, Sequence[ContentPart]]


# --------------------------------------------------------------------------- #
# Token usage accounting (thread safe, process wide)
# --------------------------------------------------------------------------- #
class UsageTracker:
    """Accumulates prompt/completion tokens per model across all engines.

    ``with USAGE.track() as run_usage:`` additionally records every call made
    in that context (including tool threads started with a copied context)
    into ``run_usage``, so concurrent runs get exact per-run totals.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._usage: dict[str, dict[str, int]] = {}

    def _record(self, model: str, prompt_tokens: int, completion_tokens: int) -> None:
        with self._lock:
            entry = self._usage.setdefault(model, {"calls": 0, "prompt_tokens": 0, "completion_tokens": 0})
            entry["calls"] += 1
            entry["prompt_tokens"] += prompt_tokens or 0
            entry["completion_tokens"] += completion_tokens or 0

    def add(self, model: str, prompt_tokens: int, completion_tokens: int) -> None:
        self._record(model, prompt_tokens, completion_tokens)
        for scope in _USAGE_SCOPES.get():
            scope._record(model, prompt_tokens, completion_tokens)

    @contextmanager
    def track(self):
        """Collect the usage of every call made inside this context."""
        scope = UsageTracker()
        token = _USAGE_SCOPES.set(_USAGE_SCOPES.get() + (scope,))
        try:
            yield scope
        finally:
            _USAGE_SCOPES.reset(token)

    def snapshot(self) -> dict[str, dict[str, int]]:
        with self._lock:
            return json.loads(json.dumps(self._usage))

    def reset(self) -> None:
        with self._lock:
            self._usage.clear()


_USAGE_SCOPES: ContextVar[tuple] = ContextVar("tooler_usage_scopes", default=())
USAGE = UsageTracker()


def is_reasoning_model(model: str) -> bool:
    """Reasoning models reject ``temperature`` and spend tokens on hidden reasoning.

    The o-series, and every GPT generation from 5 on (gpt-5*, gpt-6-luna, gpt-6.1-sol, ...).
    """
    name = model.lower()
    if name.startswith(("o1", "o3", "o4")):
        return True
    match = re.match(r"gpt-(\d+)", name)
    return bool(match) and int(match.group(1)) >= 5


# Models that accept function tools on Chat Completions only with reasoning_effort="none"
# (the gpt-6 family, for example), learned from the API's error once per model.
_TOOLS_WITHOUT_REASONING: set = set()
_TOOLS_REASONING_ERROR = re.compile(r"function tools.{0,80}reasoning|reasoning_effort.{0,80}function tools",
                                    re.IGNORECASE | re.DOTALL)


def create_with_function_tools(client: Any, **kwargs: Any) -> Any:
    """``client.chat.completions.create`` for a request with function tools.

    Some reasoning models refuse function tools on Chat Completions unless ``reasoning_effort`` is
    ``"none"``. The first refusal is remembered and the request is sent again with that setting.
    """
    import openai

    model = str(kwargs.get("model", ""))
    if model in _TOOLS_WITHOUT_REASONING and "reasoning_effort" not in kwargs:
        kwargs["reasoning_effort"] = "none"
    try:
        return client.chat.completions.create(**kwargs)
    except openai.BadRequestError as exc:
        if "reasoning_effort" in kwargs or not _TOOLS_REASONING_ERROR.search(str(exc)):
            raise
        _TOOLS_WITHOUT_REASONING.add(model)
        return client.chat.completions.create(**kwargs, reasoning_effort="none")


def image_bytes_to_data_url(data: bytes) -> str:
    """Encode raw image bytes as a data URL, detecting the format with Pillow."""
    mime = "image/png"
    try:
        from PIL import Image

        with Image.open(io.BytesIO(data)) as img:
            fmt = (img.format or "PNG").lower()
        mime = {"jpg": "image/jpeg", "jpeg": "image/jpeg", "png": "image/png",
                "gif": "image/gif", "webp": "image/webp"}.get(fmt, "image/png")
        if mime == "image/png" and fmt not in ("png",):
            # Formats OpenAI does not accept (bmp, tiff, ...) are converted to PNG.
            with Image.open(io.BytesIO(data)) as img:
                buf = io.BytesIO()
                img.convert("RGB").save(buf, format="PNG")
                data = buf.getvalue()
    except Exception:
        pass
    return f"data:{mime};base64,{base64.b64encode(data).decode('ascii')}"


class OpenAIEngine:
    """Callable wrapper around the OpenAI Chat Completions API.

    ``engine(prompt)`` returns a string. ``engine([prompt, image_bytes])`` sends
    a multimodal message. ``engine(prompt, response_format=SomeModel)`` returns
    an instance of ``SomeModel`` (OpenAI structured outputs).
    """

    def __init__(
        self,
        model_string: str = DEFAULT_MODEL,
        system_prompt: str = DEFAULT_SYSTEM_PROMPT,
        is_multimodal: bool = True,
        temperature: float = 0.0,
        use_cache: Optional[bool] = None,
        cache_dir: Optional[str] = None,
        client: Any = None,
    ) -> None:
        self.model_string = model_string
        self.system_prompt = system_prompt
        self.is_multimodal = is_multimodal
        self.temperature = temperature
        if use_cache is None:
            use_cache = os.getenv("TOOLER_CACHE", "0") == "1"
        self.use_cache = use_cache
        self.cache_dir = Path(cache_dir or os.getenv("TOOLER_CACHE_DIR", ".tooler_cache/llm"))
        if client is None:
            from openai import OpenAI

            # The SDK retries 429/5xx responses with exponential backoff.
            client = OpenAI(max_retries=6, timeout=180)
        self.client = client

    # ------------------------------------------------------------------ #
    def __call__(self, content: Content, response_format: Optional[Type[BaseModel]] = None,
                 max_tokens: int = 4000, system_prompt: Optional[str] = None) -> Any:
        return self.generate(content, response_format=response_format,
                             max_tokens=max_tokens, system_prompt=system_prompt)

    def generate(self, content: Content, response_format: Optional[Type[BaseModel]] = None,
                 max_tokens: int = 4000, system_prompt: Optional[str] = None) -> Any:
        messages = self._build_messages(content, system_prompt or self.system_prompt)

        cache_key = None
        if self.use_cache:
            cache_key = self._cache_key(messages, response_format, max_tokens)
            cached = self._read_cache(cache_key, response_format)
            if cached is not None:
                return cached

        kwargs: dict[str, Any] = {"model": self.model_string, "messages": messages}
        if is_reasoning_model(self.model_string):
            # Hidden reasoning consumes completion tokens: leave generous room.
            kwargs["max_completion_tokens"] = max(max_tokens, 16000)
        else:
            kwargs["max_completion_tokens"] = max_tokens
            kwargs["temperature"] = self.temperature

        if response_format is not None:
            import openai

            try:
                completion = self.client.chat.completions.parse(response_format=response_format, **kwargs)
                message = completion.choices[0].message
                result: Any = message.parsed
                if result is None:  # refusal or unparsable output: fall back to text
                    result = message.content or (message.refusal or "")
            except (openai.LengthFinishReasonError, openai.ContentFilterFinishReasonError) as exc:
                # Output was cut off; hand back the partial text so the agents' text parsers can try it.
                completion = getattr(exc, "completion", None)
                result = (completion.choices[0].message.content or "") if completion is not None else ""
        else:
            completion = self.client.chat.completions.create(**kwargs)
            result = completion.choices[0].message.content or ""

        usage = getattr(completion, "usage", None)
        if usage is not None:
            USAGE.add(self.model_string, getattr(usage, "prompt_tokens", 0), getattr(usage, "completion_tokens", 0))

        if cache_key is not None:
            self._write_cache(cache_key, result)
        return result

    # ------------------------------------------------------------------ #
    def _build_messages(self, content: Content, system_prompt: str) -> List[dict]:
        if isinstance(content, str):
            user_content: Any = content
        else:
            parts: List[dict] = []
            for part in content:
                if isinstance(part, (bytes, bytearray)):
                    if not self.is_multimodal:
                        raise ValueError("This engine was created as text-only but received image bytes.")
                    parts.append({"type": "image_url", "image_url": {"url": image_bytes_to_data_url(bytes(part))}})
                elif isinstance(part, str):
                    parts.append({"type": "text", "text": part})
                else:
                    raise TypeError(f"Unsupported content part: {type(part).__name__}")
            user_content = parts
        role = "developer" if is_reasoning_model(self.model_string) else "system"
        return [{"role": role, "content": system_prompt}, {"role": "user", "content": user_content}]

    def _cache_key(self, messages: List[dict], response_format: Optional[Type[BaseModel]], max_tokens: int) -> str:
        schema = response_format.model_json_schema() if response_format is not None else None
        blob = json.dumps({"model": self.model_string, "messages": messages, "schema": schema,
                           "temperature": self.temperature, "max_tokens": max_tokens}, sort_keys=True)
        return hashlib.sha256(blob.encode("utf-8")).hexdigest()

    def _read_cache(self, key: str, response_format: Optional[Type[BaseModel]]) -> Any:
        path = self.cache_dir / f"{key}.json"
        if not path.exists():
            return None
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
            if record.get("kind") == "model" and response_format is not None:
                return response_format.model_validate(record["value"])
            return record["value"]
        except Exception:
            return None

    def _write_cache(self, key: str, value: Any) -> None:
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        if isinstance(value, BaseModel):
            record = {"kind": "model", "value": value.model_dump()}
        else:
            record = {"kind": "text", "value": value}
        tmp = self.cache_dir / f"{key}.{threading.get_ident()}.tmp"
        tmp.write_text(json.dumps(record), encoding="utf-8")
        os.replace(tmp, self.cache_dir / f"{key}.json")


# --------------------------------------------------------------------------- #
# Factory (overridable so tests can inject a fake engine)
# --------------------------------------------------------------------------- #
EngineFactory = Callable[..., Any]
_engine_factory: Optional[EngineFactory] = None


def set_engine_factory(factory: Optional[EngineFactory]) -> None:
    """Replace how engines are built (pass ``None`` to restore the default)."""
    global _engine_factory
    _engine_factory = factory


def create_llm_engine(model_string: Optional[str] = None, is_multimodal: bool = True, **kwargs: Any) -> Any:
    model_string = model_string or DEFAULT_MODEL
    if _engine_factory is not None:
        return _engine_factory(model_string=model_string, is_multimodal=is_multimodal, **kwargs)
    return OpenAIEngine(model_string=model_string, is_multimodal=is_multimodal, **kwargs)
