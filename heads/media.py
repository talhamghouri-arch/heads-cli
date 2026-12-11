"""Image attachments: load, validate, and normalize.

Terminal and editor clients send images as base64 with a media type. The model
providers use different wire formats, so messages store a neutral attachment
dict and each adapter converts it at request time. Base64 stays out of
summaries, titles, and context estimates.
"""

from __future__ import annotations

import base64
import binascii
import re
from pathlib import Path
from typing import Any

MAX_IMAGE_BYTES = 4_000_000
MAX_TOTAL_BYTES = 12_000_000
MAX_IMAGES = 6
MAX_NAME_CHARS = 120
# A conservative estimate for a high-detail image. Used only for the context
# meter; providers report real usage after the request.
IMAGE_TOKEN_ESTIMATE = 1600

_EXTENSIONS = {".png", ".jpg", ".jpeg", ".gif", ".webp"}
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f-\x9f]")
_DATA_URL_RE = re.compile(r"^data:(image/[a-z0-9.+-]+);base64,", re.IGNORECASE)


class ImageError(ValueError):
    """An attachment is missing, too large, or not a supported image."""


def _sniff(data: bytes) -> str | None:
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if len(data) >= 12 and data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        return "image/webp"
    return None


def _clean_name(name: str, fallback: str) -> str:
    text = _CONTROL_RE.sub("", str(name or "")).strip()
    # Keep only the final path component; names are display labels, not paths.
    text = text.replace("\\", "/").rsplit("/", 1)[-1]
    if not text:
        text = fallback
    return text[:MAX_NAME_CHARS]


def attachment_from_bytes(data: bytes, name: str = "image") -> dict[str, Any]:
    """Validate raw bytes and return a session-safe attachment dict.

    The bytes decide the media type; a declared type is never trusted.
    """
    if not isinstance(data, (bytes, bytearray)) or not data:
        raise ImageError("image is empty")
    if len(data) > MAX_IMAGE_BYTES:
        raise ImageError(f"image is larger than {MAX_IMAGE_BYTES // 1_000_000} MB")
    kind = _sniff(bytes(data[:16]))
    if kind is None:
        raise ImageError("that file is not a supported image (use PNG, JPEG, GIF, or WebP)")
    encoded = base64.b64encode(bytes(data)).decode("ascii")
    return {
        "name": _clean_name(name, "image"),
        "media_type": kind,
        "data": encoded,
        "bytes": len(data),
    }


def load_image(path: str | Path, cwd: Path | None = None) -> dict[str, Any]:
    """Read an image from disk. The caller already chose this path."""
    raw = str(path or "").strip()
    if not raw or "\x00" in raw or "\n" in raw:
        raise ImageError("image path must be a single line")
    if len(raw) >= 2 and raw[0] == raw[-1] and raw[0] in ("'", '"'):
        raw = raw[1:-1]
    candidate = Path(raw).expanduser()
    if not candidate.is_absolute() and cwd is not None:
        candidate = Path(cwd) / candidate
    try:
        resolved = candidate.resolve()
    except (OSError, RuntimeError) as exc:
        raise ImageError(f"cannot resolve image path: {exc}") from exc
    if not resolved.exists():
        raise ImageError(f"image not found: {raw}")
    if not resolved.is_file():
        raise ImageError(f"not a file: {raw}")
    try:
        size = resolved.stat().st_size
    except OSError as exc:
        raise ImageError(f"cannot read image: {exc}") from exc
    if size > MAX_IMAGE_BYTES:
        raise ImageError(f"image is larger than {MAX_IMAGE_BYTES // 1_000_000} MB: {resolved.name}")
    try:
        data = resolved.read_bytes()
    except OSError as exc:
        raise ImageError(f"cannot read image: {exc}") from exc
    return attachment_from_bytes(data, resolved.name)


def image_path_from_text(text: str, cwd: Path | None = None) -> Path | None:
    """Return a path when the whole line is a dropped/typed image file.

    Terminals paste a dragged file as a path, often quoted. Only exact file
    paths are treated this way, so ordinary prompts are never misread.
    """
    raw = text.strip()
    if not raw or "\n" in raw or len(raw) > 4096:
        return None
    if len(raw) >= 2 and raw[0] == raw[-1] and raw[0] in ("'", '"'):
        raw = raw[1:-1]
    candidate = Path(raw).expanduser()
    if not candidate.is_absolute() and cwd is not None:
        candidate = Path(cwd) / candidate
    try:
        resolved = candidate.resolve()
    except (OSError, RuntimeError):
        return None
    if not resolved.is_file() or resolved.suffix.lower() not in _EXTENSIONS:
        return None
    try:
        with resolved.open("rb") as handle:
            head = handle.read(16)
    except OSError:
        return None
    return resolved if _sniff(head) else None


def decode_base64(value: str) -> bytes:
    text = str(value or "").strip()
    match = _DATA_URL_RE.match(text)
    if match:
        text = text[match.end() :]
    if not text:
        raise ImageError("image data is empty")
    # Reject before decoding: base64 inflates bytes by roughly 4/3.
    if len(text) > (MAX_IMAGE_BYTES * 4 // 3) + 16:
        raise ImageError(f"image is larger than {MAX_IMAGE_BYTES // 1_000_000} MB")
    try:
        return base64.b64decode(text, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise ImageError("image data is not valid base64") from exc


def normalize_images(items: Any) -> list[dict[str, Any]]:
    """Validate a list of client attachments and enforce per-message limits."""
    if not items:
        return []
    if not isinstance(items, list):
        raise ImageError("images must be an array")
    if len(items) > MAX_IMAGES:
        raise ImageError(f"at most {MAX_IMAGES} images per message")
    result: list[dict[str, Any]] = []
    total = 0
    for index, item in enumerate(items):
        if not isinstance(item, dict):
            raise ImageError("each image must be an object")
        data = decode_base64(str(item.get("data") or ""))
        name = str(item.get("name") or f"image-{index + 1}")
        attachment = attachment_from_bytes(data, name)
        total += int(attachment["bytes"])
        if total > MAX_TOTAL_BYTES:
            raise ImageError(f"images exceed {MAX_TOTAL_BYTES // 1_000_000} MB per message")
        result.append(attachment)
    return result


def data_url(attachment: dict[str, Any]) -> str:
    return f"data:{attachment.get('media_type', 'image/png')};base64,{attachment.get('data', '')}"


def describe(attachment: dict[str, Any]) -> str:
    name = str(attachment.get("name") or "image")
    kind = str(attachment.get("media_type") or "image").replace("image/", "").upper()
    size = int(attachment.get("bytes") or 0)
    if size >= 1_000_000:
        amount = f"{size / 1_000_000:.1f} MB"
    elif size >= 1000:
        amount = f"{size / 1000:.0f} KB"
    else:
        amount = f"{size} B"
    return f"{name} ({kind}, {amount})"
