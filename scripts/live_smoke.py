#!/usr/bin/env python3
"""Optional live-provider smoke test.

This makes one small real model request and uses a few tokens. It checks auth,
model, streaming, and one tool call. It only runs when you start it; normal
``heads --doctor`` stays offline.

Usage:
    python scripts/live_smoke.py [--provider NAME] [--model NAME] [--cwd DIR] [--json]
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from heads.cli import main  # noqa: E402


def run(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    return main(["--doctor", "--live", *args])


if __name__ == "__main__":
    raise SystemExit(run())
