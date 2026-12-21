"""Default tool registry."""

from __future__ import annotations

from .background import BACKGROUND_TOOLS
from .base import Tool, ToolContext, ToolOutput, ToolRegistry, unified_diff
from .diagnostics import DIAGNOSTIC_TOOLS
from .files import TOOLS as FILE_TOOLS
from .media_tools import MEDIA_TOOLS
from .misc import MISC_TOOLS
from .repomap import REPO_MAP_TOOLS
from .shell import SHELL_TOOLS
from .skills import SKILL_TOOLS
from .system import SYSTEM_TOOLS
from .web import web_tools


def default_registry(config=None, include_task: bool = True, include_mcp: bool = True) -> ToolRegistry:
    tools: list[Tool] = [
        *FILE_TOOLS,
        *SHELL_TOOLS,
        *SYSTEM_TOOLS,
        *BACKGROUND_TOOLS,
        *DIAGNOSTIC_TOOLS,
        *MEDIA_TOOLS,
        *REPO_MAP_TOOLS,
        *SKILL_TOOLS,
    ]
    for tool in MISC_TOOLS:
        if tool.name == "task" and not include_task:
            continue
        tools.append(tool)
    if config is not None:
        tools.extend(web_tools(config))
        # MCP servers are opt-in; mcp_tools() returns [] when none are configured.
        if include_mcp:
            tools.extend(config.mcp_tools())
    return ToolRegistry(tools)


SUBAGENT_READ_TOOLS = {
    "read",
    "glob",
    "grep",
    "list_dir",
    "todo_write",
    "web_fetch",
    "web_search",
    "view_image",
    "repo_map",
    "skill",
}
SUBAGENT_EDIT_TOOLS = SUBAGENT_READ_TOOLS | {"write", "edit", "multi_edit", "notebook_edit", "delete", "move"}


def _subagent_registry(config, allowed: set[str]) -> ToolRegistry:
    """Subagents never get shell commands, nested tasks, or MCP side effects."""
    registry = default_registry(config, include_task=False, include_mcp=False)
    return registry.subset(allowed)


def read_only_registry(config=None) -> ToolRegistry:
    """Tools available to read-only subagents: no writes, no shell."""
    return _subagent_registry(config, SUBAGENT_READ_TOOLS)


def edit_registry(config=None) -> ToolRegistry:
    """Tools for a subagent that may change files but still cannot run shell."""
    return _subagent_registry(config, SUBAGENT_EDIT_TOOLS)


__all__ = [
    "Tool",
    "ToolContext",
    "ToolOutput",
    "ToolRegistry",
    "default_registry",
    "edit_registry",
    "read_only_registry",
    "unified_diff",
]
