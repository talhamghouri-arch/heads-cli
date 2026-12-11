"""Image reading tool: let the model look at a local image."""

from __future__ import annotations

from typing import Any

from ..media import ImageError, describe, load_image
from .base import Tool, ToolContext, ToolOutput


def view_image_tool(ctx: ToolContext, args: dict[str, Any]) -> ToolOutput:
    raw = str(args.get("path") or "").strip()
    if not raw:
        raise ValueError("path is required")
    path = ctx.path(raw)
    if not path.exists():
        raise FileNotFoundError(f"no such image: {raw}")
    if path.is_dir():
        raise IsADirectoryError(f"{raw} is a directory")
    try:
        attachment = load_image(path, ctx.cwd)
    except ImageError as exc:
        raise ValueError(str(exc)) from None
    # The agent adds this image to the conversation as a user message, so the
    # model sees the pixels on the next request.
    return ToolOutput(
        text=(
            f"Attached {describe(attachment)} from {ctx.relative(path)}.\n"
            "The image is now in the conversation."
        ),
        display=f"View image {ctx.relative(path)}",
        detail=describe(attachment),
        data={"image": attachment, "path": ctx.relative(path)},
    )


def _preview(ctx: ToolContext, args: dict[str, Any]) -> tuple[str, str]:
    return f"View image {args.get('path', '')}", "Attach the local image to the conversation"


MEDIA_TOOLS = [
    Tool(
        name="view_image",
        description=(
            "Open a local image (PNG, JPEG, GIF, WebP) so you can see it. Use it for screenshots, "
            "diagrams, and UI mockups in the workspace."
        ),
        parameters={
            "type": "object",
            "properties": {"path": {"type": "string", "description": "Workspace-relative image path"}},
            "required": ["path"],
        },
        handler=view_image_tool,
        preview_handler=_preview,
    )
]
