"""Default tool registry."""

from __future__ import annotations

from .base import Tool, ToolContext, ToolOutput, ToolRegistry, unified_diff
from .files import TOOLS as FILE_TOOLS
from .misc import MISC_TOOLS
from .shell import SHELL_TOOLS
from .web import web_tools


def default_registry(config=None, include_task: bool = True, include_mcp: bool = True) -> ToolRegistry:
    tools: list[Tool] = [*FILE_TOOLS, *SHELL_TOOLS]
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


def read_only_registry(config=None) -> ToolRegistry:
    """Tools available to subagents: no writes, no shell, no MCP side effects."""
    allowed = {"read", "glob", "grep", "list_dir", "todo_write", "web_fetch", "web_search"}
    registry = default_registry(config, include_task=False, include_mcp=False)
    return registry.subset(allowed)



__all__ = [
    "Tool",
    "ToolContext",
    "ToolOutput",
    "ToolRegistry",
    "default_registry",
    "read_only_registry",
    "unified_diff",
]
