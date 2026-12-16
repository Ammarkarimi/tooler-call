"""Uploaded images, the bundled example gallery, and image-id resolution."""

from __future__ import annotations

import io
import json
import os
import re
import warnings
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from .cloud import Remote
from .errors import ApiError
from .storage import ensure_dir, is_hex_id, new_id, now_iso, read_json, write_atomic, write_json

MAX_UPLOAD_BYTES = 10 * 1024 * 1024
EXAMPLES_DIR = Path(__file__).resolve().parent / "examples"
FORMAT_EXTENSIONS = {"PNG": ".png", "JPEG": ".jpg", "GIF": ".gif", "WEBP": ".webp", "BMP": ".bmp"}

# Example images bundled with the package (from the OctoTools repository, see THIRD_PARTY_NOTICES.md).
EXAMPLE_IMAGES = {"example-baseball": "baseball.png", "example-car": "car.png"}

EXAMPLES: List[Dict[str, Any]] = [
    {"id": "baseball", "title": "Count the baseballs", "category": "Vision",
     "question": "How many baseballs are there?", "image_id": "example-baseball",
     "tools": ["Object_Detector_Tool", "Image_Captioner_Tool"]},
    {"id": "game-of-24", "title": "Game of 24", "category": "Math",
     "question": "Using the numbers [1, 1, 6, 9], create an expression that equals 24 using +, -, *, / and "
                 "parentheses. Use each number exactly once.",
     "image_id": None, "tools": ["Python_Code_Generator_Tool", "Generalist_Solution_Generator_Tool"]},
    {"id": "octotools-paper", "title": "Find a research paper", "category": "Research",
     "question": "Find the arXiv paper that introduced OctoTools. How many benchmarks was it evaluated on, and "
                 "what average accuracy gain over GPT-4o did the authors report?",
     "image_id": None,
     "tools": ["ArXiv_Paper_Searcher_Tool", "Wikipedia_Knowledge_Searcher_Tool", "URL_Text_Extractor_Tool",
               "Generalist_Solution_Generator_Tool"]},
    {"id": "medical", "title": "Medical knowledge", "category": "Medicine",
     "question": "Which enzyme does low-dose aspirin inhibit to prevent platelet aggregation, and why does the "
                 "effect last for the platelet's whole lifespan?",
     "image_id": None, "tools": ["Pubmed_Search_Tool", "Generalist_Solution_Generator_Tool"]},
    {"id": "calculation", "title": "Quick calculation", "category": "Math",
     "question": "What is the sum of all prime numbers below 10,000?",
     "image_id": None, "tools": ["Python_Code_Generator_Tool", "Generalist_Solution_Generator_Tool"]},
    {"id": "car-color", "title": "Describe a photo", "category": "Vision",
     "question": "What is the color of the car, and what kind of car is it?", "image_id": "example-car",
     "tools": None},
]


def example_list(usable: Optional[Callable[[str], bool]] = None) -> List[Dict[str, Any]]:
    """The examples; suggested tools the server cannot use right now (``usable`` false) are left out."""
    result = []
    for example in EXAMPLES:
        image_id = example["image_id"]
        tools = [t for t in example["tools"] or [] if usable is None or usable(t)]
        result.append({
            "id": example["id"], "title": example["title"], "question": example["question"],
            "category": example["category"], "image_id": image_id,
            "image_url": f"/api/examples/{image_id}/image" if image_id else None,
            "tools": tools or None,
        })
    return result


def example_image_path(image_id: str) -> Optional[Path]:
    name = EXAMPLE_IMAGES.get(image_id)
    if not name:
        return None
    path = EXAMPLES_DIR / name
    return path if path.is_file() else None


class UploadStore:
    """Images stored as ``uploads/<id>.<ext>`` with ``uploads/<id>.json`` metadata.

    With a shared ``remote`` store each upload is also saved there, and an
    instance that does not have it yet fetches it on first use.
    """

    def __init__(self, data_dir: Path, remote: Optional[Remote] = None) -> None:
        self.dir = ensure_dir(data_dir / "uploads")
        self.remote = remote

    def save(self, data: bytes, filename: Optional[str]) -> Dict[str, Any]:
        if len(data) > MAX_UPLOAD_BYTES:
            raise ApiError(413, "too_large", "Images must be at most 10 MB.")
        width, height, fmt = verify_image(data)
        upload_id = new_id()
        ext = FORMAT_EXTENSIONS[fmt]
        write_atomic(self.dir / f"{upload_id}{ext}", data, mode=0o600)
        meta = {"id": upload_id, "filename": clean_filename(filename, ext), "width": width, "height": height,
                "size_bytes": len(data), "format": fmt, "ext": ext, "created_at": now_iso()}
        write_json(self.dir / f"{upload_id}.json", meta)
        if self.remote is not None:
            self.remote.put(f"uploads/{upload_id}{ext}", data, content_type=f"image/{fmt.lower()}")
            self.remote.put(f"uploads/{upload_id}.json", json.dumps(meta).encode("utf-8"),
                            content_type="application/json")
        return self.public(meta)

    def _fetch(self, upload_id: str) -> None:
        """Copy an upload from the shared store into the local folder (if it is there)."""
        if self.remote is None:
            return
        raw = self.remote.get(f"uploads/{upload_id}.json")
        if not raw:
            return
        try:
            meta = json.loads(raw)
        except ValueError:
            return
        ext = meta.get("ext") if isinstance(meta, dict) else None
        if ext not in FORMAT_EXTENSIONS.values() or meta.get("id") != upload_id:
            return
        data = self.remote.get(f"uploads/{upload_id}{ext}")
        if data is None:
            return
        write_atomic(self.dir / f"{upload_id}{ext}", data, mode=0o600)
        write_json(self.dir / f"{upload_id}.json", meta)

    @staticmethod
    def public(meta: Dict[str, Any]) -> Dict[str, Any]:
        return {"id": meta["id"], "filename": meta["filename"], "url": f"/api/uploads/{meta['id']}",
                "width": meta["width"], "height": meta["height"], "size_bytes": meta["size_bytes"]}

    def meta(self, upload_id: str) -> Optional[Dict[str, Any]]:
        if not is_hex_id(upload_id):
            return None
        path = self.dir / f"{upload_id}.json"
        if not path.is_file():
            self._fetch(upload_id)
        if not path.is_file():
            return None
        try:
            return read_json(path)
        except (OSError, ValueError):
            return None

    def path(self, upload_id: str) -> Optional[Path]:
        meta = self.meta(upload_id)
        if not meta or meta.get("ext") not in FORMAT_EXTENSIONS.values():
            return None
        path = self.dir / f"{upload_id}{meta['ext']}"
        return path if path.is_file() and not path.is_symlink() else None

    def resolve_image(self, image_id: Optional[str]) -> Optional[Path]:
        """Path of an upload id or an ``example-...`` id; ``None`` if unknown."""
        if not image_id:
            return None
        if image_id.startswith("example-"):
            return example_image_path(image_id)
        return self.path(image_id)


def image_url(image_id: Optional[str]) -> Optional[str]:
    if not image_id:
        return None
    if image_id.startswith("example-"):
        return f"/api/examples/{image_id}/image"
    return f"/api/uploads/{image_id}"


def verify_image(data: bytes) -> tuple[int, int, str]:
    """(width, height, format) of a PNG/JPEG/GIF/WEBP/BMP image, else 400 ``invalid_image``."""
    from PIL import Image

    invalid = ApiError(400, "invalid_image", "The file is not a supported image (PNG, JPEG, GIF, WEBP or BMP).")
    if not data:
        raise invalid
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(io.BytesIO(data)) as img:
                fmt = img.format
                if fmt not in FORMAT_EXTENSIONS:
                    raise invalid
                img.verify()
            with Image.open(io.BytesIO(data)) as img:
                width, height = img.size
                img.load()
    except ApiError:
        raise
    except Exception:
        raise invalid from None
    return int(width), int(height), str(fmt)


def clean_filename(filename: Optional[str], ext: str) -> str:
    name = os.path.basename((filename or "").replace("\\", "/")).strip()
    name = re.sub(r"[^\w.\- ()]+", "_", name)[:120].strip(" .")
    return name or f"image{ext}"
