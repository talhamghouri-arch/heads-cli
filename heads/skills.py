"""Agent skills loaded from SKILL.md files and built-ins.

A skill is a Markdown document with a small frontmatter block::

    ---
    name: Web Dev
    description: One line about when to use it.
    ---
    Full instructions...

Built-in skills ship with Heads (the first one is Web Dev). User skills live
in ``~/.heads/skills`` and project skills in ``.heads/skills``; a later layer
with the same skill name replaces an earlier one. Each folder may hold either
``<name>.md`` or ``<name>/SKILL.md``.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

from .builtin_skills import BUILTIN_SKILLS

MAX_SKILL_CHARS = 60_000


@dataclass(frozen=True)
class Skill:
    name: str
    description: str
    body: str
    source: str
    builtin: bool = False


def skill_key(name: str) -> str:
    """Normalize a skill name so 'Web Dev', 'web-dev', and 'web_dev' match."""
    text = str(name or "").strip().lower()
    return re.sub(r"[\s_-]+", " ", text).strip()


def _fold_block(lines: list[str]) -> str:
    """Join a YAML folded scalar (``>``/``>-``) into one line per paragraph."""
    paragraphs: list[str] = []
    current: list[str] = []
    for line in lines:
        if line.strip():
            current.append(line.strip())
        elif current:
            paragraphs.append(" ".join(current))
            current = []
    if current:
        paragraphs.append(" ".join(current))
    return "\n".join(paragraphs)


def _split_frontmatter(text: str) -> tuple[dict[str, str], str]:
    text = text.lstrip("\ufeff").replace("\r\n", "\n").replace("\r", "\n")
    meta: dict[str, str] = {}
    if text.startswith("---\n"):
        end = text.find("\n---", 4)
        if end != -1:
            header = text[4:end]
            body = text[end + 4 :]
            lines = header.splitlines()
            index = 0
            while index < len(lines):
                line = lines[index]
                index += 1
                # Only top-level keys count; nested blocks (for example hooks) are ignored.
                if not line or line[0].isspace():
                    continue
                key, sep, value = line.partition(":")
                if not sep:
                    continue
                name = key.strip().lower()
                value = value.strip()
                if value[:1] in (">", "|"):
                    style = value[0]
                    block: list[str] = []
                    while index < len(lines) and (not lines[index].strip() or lines[index][:1].isspace()):
                        block.append(lines[index])
                        index += 1
                    if style == ">":
                        value = _fold_block(block)
                    else:
                        value = "\n".join(item.strip() for item in block).strip()
                if name in ("name", "description"):
                    meta[name] = value.strip().strip('"').strip("'")
            return meta, body.strip()
    return meta, text.strip()


def parse_skill_text(text: str, fallback_name: str, source: str, builtin: bool = False) -> Skill | None:
    meta, body = _split_frontmatter(text)
    if not body:
        return None
    name = (meta.get("name") or fallback_name).strip()
    if not name:
        return None
    description = (meta.get("description") or "").strip() or "custom skill"
    return Skill(
        name=name,
        description=description,
        body=body[:MAX_SKILL_CHARS],
        source=source,
        builtin=builtin,
    )


def _load_path(path: Path, fallback_name: str) -> Skill | None:
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    return parse_skill_text(text, fallback_name, str(path))


def _project_skill_files(cwd: Path) -> list[Path]:
    """Skill files that live inside the repository itself."""
    folder = Path(cwd) / ".heads" / "skills"
    if not folder.is_dir():
        return []
    files = sorted(folder.glob("*.md"))
    files.extend(sorted(folder.glob("*/SKILL.md")))
    return files


def project_skill_count(cwd: Path) -> int:
    return len(_project_skill_files(cwd))


def project_skills_note(cwd: Path, trusted: bool) -> str:
    """Warning for skills a repository ships but the user has not trusted."""
    if trusted:
        return ""
    count = project_skill_count(cwd)
    if not count:
        return ""
    return (
        f"Project skill file(s) in .heads/skills were not loaded ({count}). "
        "Run with --trust-project to load skills from this repository."
    )


def discover_skills(cwd: Path, home: Path, trust_project: bool = True) -> dict[str, Skill]:
    """Return skills keyed by normalized name. Built-ins come first.

    A project is untrusted by default. When ``trust_project`` is false, files in
    ``.heads/skills`` are skipped: a cloned repository must not be able to put
    its own instructions into the system prompt without an explicit opt-in.
    """
    found: dict[str, Skill] = {}
    for key, text in BUILTIN_SKILLS.items():
        skill = parse_skill_text(text, key, "built-in", builtin=True)
        if skill is not None:
            found[skill_key(skill.name)] = skill
    folders = [Path(home) / "skills"]
    if trust_project:
        folders.append(Path(cwd) / ".heads" / "skills")
    # User skills first so a project file with the same name wins.
    for folder in folders:
        if not folder.is_dir():
            continue
        candidates: list[tuple[Path, str]] = [(path, path.stem) for path in sorted(folder.glob("*.md"))]
        candidates.extend((path, path.parent.name) for path in sorted(folder.glob("*/SKILL.md")))
        for path, fallback_name in candidates:
            skill = _load_path(path, fallback_name)
            if skill is not None and skill_key(skill.name):
                found[skill_key(skill.name)] = skill
    return found


def find_skill(skills: dict[str, Skill], query: str) -> Skill | None:
    return skills.get(skill_key(query))


def skills_prompt_block(skills: dict[str, Skill], note: str = "") -> str:
    """System-prompt section that lists skills and how to load them."""
    if not skills:
        return ""
    note = str(note or "").strip()
    lines = [
        "# Skills",
        "",
        "Skills hold extra instructions for specific kinds of work. When a task matches a skill, "
        "call the skill tool with the skill name before starting, then follow those instructions. "
        "Skills do not override safety, permission, or user instructions.",
        "",
    ]
    for skill in skills.values():
        lines.append(f"- {skill.name}: {skill.description}")
    if note:
        lines.append("")
        lines.append(note)
    return "\n".join(lines)
