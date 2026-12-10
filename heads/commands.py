"""Custom slash commands loaded from Markdown files.

Drop ``*.md`` files in ``.heads/commands`` (project) or ``~/.heads/commands``
(user). The filename is the command name. A small frontmatter block may set a
description; the body is the prompt template, with ``$ARGUMENTS`` replaced by
the text typed after the command. Project files override user files.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,48}$")
MAX_TEMPLATE = 60_000


@dataclass(frozen=True)
class CustomCommand:
    name: str
    description: str
    template: str
    source: Path


def _parse(path: Path) -> tuple[str, str]:
    text = path.read_text(encoding="utf-8", errors="replace")
    text = text.lstrip("\ufeff")
    description = ""
    if text.startswith("---"):
        end = text.find("\n---", 3)
        if end != -1:
            header = text[3:end]
            body = text[end + 4 :]
            for line in header.splitlines():
                key, _, value = line.partition(":")
                if key.strip().lower() == "description":
                    description = value.strip().strip('"').strip("'")
            text = body
    return description, text.strip()


def discover_commands(cwd: Path, home: Path) -> dict[str, CustomCommand]:
    found: dict[str, CustomCommand] = {}
    # User commands first so a project file with the same name wins.
    for folder in (home / "commands", cwd / ".heads" / "commands"):
        if not folder.is_dir():
            continue
        for path in sorted(folder.glob("*.md")):
            name = path.stem
            if not NAME_RE.match(name):
                continue
            try:
                description, template = _parse(path)
            except OSError:
                continue
            if not template:
                continue
            found[name] = CustomCommand(
                name=name,
                description=description or "custom command",
                template=template[:MAX_TEMPLATE],
                source=path,
            )
    return found


def expand_command(command: CustomCommand, arguments: str) -> str:
    args = arguments.strip()
    text = command.template
    if "$ARGUMENTS" in text:
        return text.replace("$ARGUMENTS", args)
    if args:
        return text + "\n\n" + args
    return text
