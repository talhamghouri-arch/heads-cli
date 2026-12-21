"""Skill tool: load the full instructions for a named skill."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from ..skills import discover_skills, find_skill
from .base import Tool, ToolContext, ToolOutput


def skill_tool(ctx: ToolContext, args: dict[str, Any]) -> ToolOutput:
    query = str(args.get("name") or "").strip()
    if not query:
        raise ValueError("name is required")
    skills = discover_skills(ctx.config.cwd, ctx.config.home, trust_project=ctx.config.project_trusted)
    skill = find_skill(skills, query)
    if skill is None:
        names = ", ".join(item.name for item in skills.values()) or "(none)"
        raise ValueError(f"unknown skill {query!r}; available skills: {names}")
    folder = ""
    if skill.source and skill.source != "built-in":
        folder = str(Path(skill.source).parent)
    lines = [f"Skill: {skill.name}", f"Description: {skill.description}", f"Source: {skill.source}"]
    if folder:
        lines.append(f"Skill folder: {folder}")
    text = "\n".join(lines) + "\n\n" + skill.body
    return ToolOutput(
        text=text,
        display=f"Loaded skill: {skill.name}",
        detail=skill.description,
        data={"name": skill.name, "source": skill.source, "folder": folder, "builtin": skill.builtin},
    )


SKILL_TOOLS = [
    Tool(
        name="skill",
        description=(
            "Load the full instructions for an available skill. Call this before starting any task "
            "that matches a skill listed in the Skills section (for example, Web Dev for web project work). "
            "Returns the skill's complete guidance."
        ),
        parameters={
            "type": "object",
            "properties": {
                "name": {
                    "type": "string",
                    "description": "Skill name exactly as listed, for example 'Web Dev'",
                }
            },
            "required": ["name"],
        },
        handler=skill_tool,
    ),
]
