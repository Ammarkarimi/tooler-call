"""Baselines from the paper's experiments (§3.2, §3.3).

* ``zero_shot``    - the base LLM answers directly.
* ``cot``          - the base LLM is prompted to think step by step.
* ``gpt_functions``- OpenAI function calling over the *same* tool
  implementations, with the same step budget (the paper's GPT-Functions).
"""

from __future__ import annotations

import inspect
import json
import time
from typing import Any, Dict, Iterable, List, Optional, Tuple

from .agents.executor import CommandExecutor
from .engine import (USAGE, create_llm_engine, create_with_function_tools, image_bytes_to_data_url,
                     is_reasoning_model)
from .toolbox import Toolbox
from .utils import build_input, make_json_serializable_truncated

COT_SUFFIX = "\n\nLet's think step by step."


def zero_shot(question: str, image: Optional[str], model: str, max_tokens: int = 4000) -> str:
    return create_llm_engine(model, is_multimodal=True)(build_input(question, image), max_tokens=max_tokens)


def chain_of_thought(question: str, image: Optional[str], model: str, max_tokens: int = 4000) -> str:
    return create_llm_engine(model, is_multimodal=True)(build_input(question + COT_SUFFIX, image),
                                                        max_tokens=max_tokens)


# --------------------------------------------------------------------------- #
_JSON_TYPES = {"str": "string", "int": "integer", "float": "number", "bool": "boolean", "list": "array",
               "dict": "object"}


def _json_type(description: str) -> Dict[str, Any]:
    prefix = description.split("-", 1)[0].strip().lower()
    base = prefix.split("[", 1)[0].strip()
    json_type = _JSON_TYPES.get(base, "string")
    schema: Dict[str, Any] = {"type": json_type}
    if json_type == "array":
        schema["items"] = {"type": "string"}
    return schema


def tool_function_schema(name: str, metadata: Dict[str, Any], tool_cls: type) -> Dict[str, Any]:
    """Turn a tool card into an OpenAI function definition."""
    signature = inspect.signature(tool_cls.execute)
    properties: Dict[str, Any] = {}
    required: List[str] = []
    for pname, param in signature.parameters.items():
        if pname == "self" or param.kind in (param.VAR_POSITIONAL, param.VAR_KEYWORD):
            continue
        description = metadata.get("input_types", {}).get(pname, "")
        properties[pname] = {**_json_type(description), "description": description}
        if param.default is inspect.Parameter.empty:
            required.append(pname)
    description = metadata.get("tool_description", "")
    limitations = metadata.get("user_metadata")
    if limitations:
        description += f"\nNotes: {json.dumps(limitations)[:1500]}"
    return {"type": "function", "function": {"name": name, "description": description,
                                             "parameters": {"type": "object", "properties": properties,
                                                            "required": required}}}


def gpt_functions(question: str, image: Optional[str], model: str, enabled_tools: Iterable[str] | str,
                  max_steps: int = 10, max_time: int = 300) -> Tuple[str, List[Dict[str, Any]]]:
    """Run OpenAI function calling with the same tools; returns (answer, tool trace)."""
    from openai import OpenAI

    toolbox = Toolbox(enabled_tools, model_string=model)
    executor = CommandExecutor(toolbox)
    tools = [tool_function_schema(n, toolbox.toolbox_metadata[n], toolbox.tool_classes[n])
             for n in toolbox.available_tools]
    client = OpenAI(max_retries=6, timeout=180)
    cache_dir = executor.new_query_cache_dir()

    text = question + (f"\n\nImage path (pass it to tools that take an image): {image}" if image else "")
    user_content: Any = text
    if image:
        with open(image, "rb") as handle:
            user_content = [{"type": "text", "text": text},
                            {"type": "image_url", "image_url": {"url": image_bytes_to_data_url(handle.read())}}]
    messages: List[Dict[str, Any]] = [
        {"role": "system", "content": "You are a helpful assistant. Use the available tools when they help you "
                                      "answer accurately, then give a final answer."},
        {"role": "user", "content": user_content},
    ]
    extra = {} if is_reasoning_model(model) else {"temperature": 0}
    trace: List[Dict[str, Any]] = []
    start = time.time()
    for _ in range(max_steps):
        if time.time() - start > max_time:
            break
        response = create_with_function_tools(client, model=model, messages=messages, tools=tools, **extra)
        USAGE.add(model, response.usage.prompt_tokens, response.usage.completion_tokens)
        message = response.choices[0].message
        if not message.tool_calls:
            return message.content or "", trace
        messages.append({"role": "assistant", "content": message.content,
                         "tool_calls": [call.model_dump() for call in message.tool_calls]})
        for call in message.tool_calls:
            try:
                arguments = json.loads(call.function.arguments or "{}")
            except json.JSONDecodeError as exc:
                arguments, result = None, f"Invalid JSON arguments: {exc}"
            if arguments is not None:
                result = executor.execute_tool_command(call.function.name, json.dumps([arguments]), cache_dir)
            result = make_json_serializable_truncated(result)
            trace.append({"tool": call.function.name, "arguments": arguments, "result": result})
            messages.append({"role": "tool", "tool_call_id": call.id,
                             "content": json.dumps(result, ensure_ascii=False, default=str)[:20000]})
    # Budget exhausted: ask for a final answer without tools.
    messages.append({"role": "user", "content": "Give your final answer now."})
    response = client.chat.completions.create(model=model, messages=messages, **extra)
    USAGE.add(model, response.usage.prompt_tokens, response.usage.completion_tokens)
    return response.choices[0].message.content or "", trace
