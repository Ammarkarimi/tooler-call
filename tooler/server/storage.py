"""Small filesystem and time helpers shared by the server modules."""

from __future__ import annotations

import json
import os
import secrets
import tempfile
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any, Iterable, List, Optional
from urllib.parse import quote

IMAGE_EXTENSIONS = (".png", ".jpg", ".jpeg", ".gif", ".webp")
CONTENT_TYPES = {
    ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".gif": "image/gif",
    ".webp": "image/webp", ".bmp": "image/bmp", ".json": "application/json", ".txt": "text/plain; charset=utf-8",
    ".md": "text/markdown; charset=utf-8", ".csv": "text/csv; charset=utf-8",
}


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def iso(dt: Optional[datetime]) -> Optional[str]:
    """``2026-12-16T10:00:00Z`` (UTC, second precision)."""
    if dt is None:
        return None
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def now_iso() -> str:
    return iso(utc_now())  # type: ignore[return-value]


def parse_iso(value: Optional[str]) -> Optional[datetime]:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(timezone.utc)
    except ValueError:
        return None


def new_id(nbytes: int = 8) -> str:
    """Random hex id (16 characters by default)."""
    return secrets.token_hex(nbytes)


def is_hex_id(value: str, length: int = 16) -> bool:
    return len(value) == length and all(c in "0123456789abcdef" for c in value)


def ensure_dir(path: Path, mode: int = 0o700) -> Path:
    path.mkdir(parents=True, exist_ok=True, mode=mode)
    return path


def write_atomic(path: Path, data: bytes, mode: int = 0o600) -> None:
    """Write ``data`` to ``path`` via a temp file and rename, with ``mode`` permissions."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        os.fchmod(fd, mode)
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def write_json(path: Path, value: Any, mode: int = 0o600) -> None:
    write_atomic(path, json.dumps(value, indent=2, ensure_ascii=False, default=str).encode("utf-8"), mode)


def read_json(path: Path) -> Any:
    with open(path, encoding="utf-8") as handle:
        return json.load(handle)


def safe_relpath(relpath: str) -> Optional[str]:
    """``relpath`` if it is a plain relative POSIX path (no ``..``, ``.``, empty parts or backslashes)."""
    if not relpath or "\x00" in relpath or "\\" in relpath:
        return None
    if PurePosixPath(relpath).is_absolute() or any(part in ("..", ".", "") for part in relpath.split("/")):
        return None
    return relpath


def safe_join(base: Path, relpath: str) -> Optional[Path]:
    """Resolve ``relpath`` inside ``base``; ``None`` if it escapes, is odd, or is not a file."""
    if safe_relpath(relpath) is None:
        return None
    pure = PurePosixPath(relpath)
    try:
        root = base.resolve(strict=True)
        candidate = (root / pure).resolve(strict=True)
    except (OSError, RuntimeError):
        return None
    if not candidate.is_relative_to(root) or not candidate.is_file():
        return None
    return candidate


def content_type_for(path: Path) -> str:
    return CONTENT_TYPES.get(path.suffix.lower(), "application/octet-stream")


def find_images(base: Path) -> List[Path]:
    """Image files under ``base`` (recursively), sorted; symlinks are skipped."""
    if not base.is_dir():
        return []
    found: List[Path] = []
    for root, dirs, files in os.walk(base):
        dirs[:] = [d for d in dirs if not os.path.islink(os.path.join(root, d))]
        for name in files:
            full = Path(root) / name
            if full.suffix.lower() in IMAGE_EXTENSIONS and not full.is_symlink():
                found.append(full)
    return sorted(found)


def file_url(prefix: str, base: Path, path: Path) -> str:
    """``prefix/<url-quoted path relative to base>``."""
    rel = path.relative_to(base).as_posix()
    return f"{prefix}/{quote(rel, safe='/')}"


def preview(text: Optional[str], limit: int = 300, tail: bool = False) -> Optional[str]:
    """The first ``limit`` characters, or the last ones with ``tail`` (where a final answer usually is)."""
    if not text:
        return None
    text = str(text).strip()
    if not text:
        return None
    if len(text) <= limit:
        return text
    return "…" + text[-(limit - 1):].lstrip() if tail else text[: limit - 1].rstrip() + "…"


def unique(items: Iterable[str]) -> List[str]:
    seen: set = set()
    return [x for x in items if not (x in seen or seen.add(x))]
