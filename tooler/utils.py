"""Small helpers shared across modules."""

from __future__ import annotations

import os
from typing import Any, Dict, List, Optional, Union


def make_json_serializable_truncated(obj: Any, max_length: int = 20000) -> Any:
    """Convert tool output to JSON-safe data, truncating long strings."""
    if isinstance(obj, bool) or obj is None:
        return obj
    if isinstance(obj, (int, float)):
        text = str(obj)
        return obj if len(text) <= max_length else text[: max_length - 3] + "..."
    if isinstance(obj, str):
        return obj if len(obj) <= max_length else obj[: max_length - 3] + "..."
    if isinstance(obj, dict):
        return {str(make_json_serializable_truncated(k, max_length)): make_json_serializable_truncated(v, max_length)
                for k, v in obj.items()}
    if isinstance(obj, (list, tuple, set)):
        return [make_json_serializable_truncated(item, max_length) for item in obj]
    if hasattr(obj, "model_dump"):
        return make_json_serializable_truncated(obj.model_dump(), max_length)
    if hasattr(obj, "__dict__"):
        return make_json_serializable_truncated(vars(obj), max_length)
    text = str(obj)
    return text if len(text) <= max_length else text[: max_length - 3] + "..."


def get_image_info(image_path: Optional[str]) -> Dict[str, Any]:
    """Path and size of the query image, as shown to the planner."""
    info: Dict[str, Any] = {}
    if image_path and os.path.isfile(image_path):
        info["image_path"] = image_path
        try:
            from PIL import Image

            with Image.open(image_path) as img:
                info["width"], info["height"] = img.size
        except Exception as exc:  # pragma: no cover - corrupt image
            info["error"] = f"Error processing image file: {exc}"
    return info


def build_input(prompt: str, image_path: Optional[str]) -> Union[str, List[Union[str, bytes]]]:
    """Prompt alone, or ``[prompt, image_bytes]`` when an image file exists."""
    if image_path and os.path.isfile(image_path):
        with open(image_path, "rb") as handle:
            return [prompt, handle.read()]
    return prompt


def shorten(text: Any, limit: int = 600) -> str:
    text = str(text)
    return text if len(text) <= limit else text[: limit - 3] + "..."
