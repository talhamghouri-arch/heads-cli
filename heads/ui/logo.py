"""Terminal rendition of the Heads infinity mark.

The SVG is the canonical logo; this is a compact half-block version for the
interactive banner. Each character covers two vertical pixels, which keeps the
curves readable in a monospaced cell grid.
"""

from __future__ import annotations

import sys

MARK_LINES = (
    "    ▄▄████▄▄      ▄▄████▄▄",
    "  ▄██████████▄  ▄██████████▄",
    " ▄███▀    ▀████████▀    ▀███▄",
    " ████       ██████       ████",
    " ▀███▄    ▄████████▄    ▄███▀",
    "  ▀██████████▀  ▀██████████▀",
    "    ▀▀████▀▀      ▀▀████▀▀",
)
MARK_WIDTH = max(len(line) for line in MARK_LINES)


def terminal_mark(encoding: str | None = None) -> list[str]:
    """Return equally padded mark lines, or [] when the terminal cannot draw them."""
    codec = encoding or getattr(sys.stdout, "encoding", None) or "utf-8"
    try:
        "▄▀█".encode(codec)
    except (LookupError, UnicodeEncodeError):
        return []
    return [line.ljust(MARK_WIDTH) for line in MARK_LINES]
