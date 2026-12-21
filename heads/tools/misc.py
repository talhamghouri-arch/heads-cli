"""Planning (todo) and read-only subagent tools."""

from __future__ import annotations

from typing import Any

from ..util import truncate_middle
from .base import Tool, ToolContext, ToolOutput

STATUSES = ("pending", "in_progress", "completed")
STATUS_MARKS = {"pending": "[ ]", "in_progress": "[~]", "completed": "[x]"}
MAX_REPORT_CHARS = 12_000
MAX_REPORT_TOTAL = 40_000


def todo_tool(ctx: ToolContext, args: dict[str, Any]) -> ToolOutput:
    raw = args.get("todos")
    if not isinstance(raw, list):
        raise ValueError("todos must be an array")
    if len(raw) > 30:
        raise ValueError("keep the todo list to 30 items or fewer")
    todos: list[dict[str, str]] = []
    for index, item in enumerate(raw):
        if not isinstance(item, dict):
            raise ValueError(f"todos[{index}] must be an object")
        content = str(item.get("content") or "").strip()
        status = str(item.get("status") or "pending")
        if not content:
            raise ValueError(f"todos[{index}].content is required")
        if status not in STATUSES:
            raise ValueError(f"todos[{index}].status must be one of {', '.join(STATUSES)}")
        todos.append({"content": content[:500], "status": status})
    ctx.session.data["todos"] = todos
    ctx.session.save()
    lines = [f"{STATUS_MARKS[item['status']]} {item['content']}" for item in todos]
    body = "\n".join(lines) if lines else "(empty)"
    complete = sum(1 for item in todos if item["status"] == "completed")
    return ToolOutput(
        text=f"Todo list updated ({complete}/{len(todos)} complete):\n{body}",
        display=f"Plan updated ({complete}/{len(todos)})",
        detail=body,
        data={"todos": todos},
    )


def task_tool(ctx: ToolContext, args: dict[str, Any]) -> ToolOutput:
    if not ctx.subagent_runner:
        raise RuntimeError("subagents are unavailable in this context")
    max_tasks = max(1, min(int(ctx.config.agent.get("max_subagents", 6)), 12))
    items: list[tuple[str, str]] = []
    raw_tasks = args.get("tasks")
    if raw_tasks is not None:
        if not isinstance(raw_tasks, list):
            raise ValueError("tasks must be an array")
        for index, item in enumerate(raw_tasks):
            if not isinstance(item, dict):
                raise ValueError(f"tasks[{index}] must be an object")
            description = str(item.get("description") or "").strip()
            prompt = str(item.get("prompt") or "").strip()
            if not description or not prompt:
                raise ValueError(f"tasks[{index}] needs description and prompt")
            items.append((description, prompt))
    else:
        description = str(args.get("description") or "").strip()
        prompt = str(args.get("prompt") or "").strip()
        if not description:
            raise ValueError("description is required")
        if not prompt:
            raise ValueError("prompt is required")
        items.append((description, prompt))
    if not items:
        raise ValueError("provide a task or a non-empty tasks array")
    if len(items) > max_tasks:
        raise ValueError(f"too many subagents ({len(items)}); the limit is {max_tasks} per call")
    for index, (description, prompt) in enumerate(items):
        if len(description) > 200:
            raise ValueError(f"tasks[{index}].description is too long")
        if len(prompt) > 20_000:
            raise ValueError(f"tasks[{index}].prompt is too long")

    reports: list[str] = []
    failures = 0
    allow_edits = bool(args.get("allow_edits", False))
    for index, (description, prompt) in enumerate(items, start=1):
        ctx.emit_output(f"[subagent {index}/{len(items)}] {description}\n")
        try:
            report = ctx.subagent_runner(description, prompt, allow_edits).strip() or "(no report)"
        except KeyboardInterrupt:
            raise
        except Exception as exc:
            failures += 1
            report = f"Error: subagent failed: {type(exc).__name__}: {exc}"
        report = truncate_middle(report, MAX_REPORT_CHARS)
        reports.append(f"## {index}. {description}\n{report}")

    body = "\n\n".join(reports)
    body = truncate_middle(body, MAX_REPORT_TOTAL, marker="\n\n... [more subagent reports truncated] ...\n\n")
    if len(items) == 1:
        description, _ = items[0]
        _, _, single = body.partition("\n")
        return ToolOutput(
            text=f"Subagent report ({description}):\n{single}",
            display=f"Task: {description}" + (" (failed)" if failures else ""),
            detail=body,
            is_error=failures == len(items),
            data={"description": description, "failed": failures > 0},
        )
    display = f"Tasks: {len(items)} subagents"
    if failures:
        display += f" ({failures} failed)"
    return ToolOutput(
        text=f"Subagent reports ({len(items)} investigations):\n\n{body}",
        display=display,
        detail="\n".join(f"- {description}: {len(report)} chars" for (description, _), report in zip(items, reports, strict=True)),
        is_error=failures == len(items),
        data={"tasks": [description for description, _ in items], "failed": failures},
    )


def ask_user_tool(ctx: ToolContext, args: dict[str, Any]) -> ToolOutput:
    question = str(args.get("question") or "").strip()
    if not question:
        raise ValueError("question is required")
    raw_options = args.get("options")
    options: list[str] = []
    if raw_options is not None:
        if not isinstance(raw_options, list):
            raise ValueError("options must be an array")
        for item in raw_options:
            text = str(item).strip()
            if text:
                options.append(text[:200])
    if len(options) > 6:
        raise ValueError("at most 6 options")
    if ctx.ask_user is None:
        return ToolOutput(
            text="No interactive user is available to answer. Continue with your best judgment and say what you assumed.",
            display="ask_user unavailable",
        )
    answer = ctx.ask_user(question, options)
    if not answer.strip():
        return ToolOutput(
            text="The user did not answer. Continue with your best judgment and say what you assumed.",
            display="ask_user (no answer)",
        )
    answer = answer.strip()
    return ToolOutput(
        text=f"The user answered: {answer[:2000]}",
        display="ask_user answered",
        detail=answer,
        data={"answer": answer},
    )


def _preview_ask(ctx: ToolContext, args: dict[str, Any]) -> tuple[str, str]:
    options = args.get("options")
    body = str(args.get("question") or "")
    if isinstance(options, list) and options:
        body += "\n\nOptions:\n" + "\n".join(f"- {item}" for item in options)
    return "Ask the user a question", body


def _preview_task(ctx: ToolContext, args: dict[str, Any]) -> tuple[str, str]:
    kind = "editing" if args.get("allow_edits") else "read-only"
    raw_tasks = args.get("tasks")
    if isinstance(raw_tasks, list) and raw_tasks:
        lines = []
        for index, item in enumerate(raw_tasks, start=1):
            if not isinstance(item, dict):
                continue
            lines.append(f"{index}. {item.get('description', '')}\n   {str(item.get('prompt', ''))[:600]}")
        return f"Delegate {len(raw_tasks)} {kind} subagents", "\n".join(lines)
    return f"{kind.capitalize()} subagent: {args.get('description', '')}", str(args.get("prompt", ""))


MISC_TOOLS = [
    Tool(
        name="todo_write",
        description=(
            "Maintain a short task plan for the current session. Replaces the whole list each call. "
            "Use it for work with three or more steps; mark exactly one item in_progress at a time."
        ),
        parameters={
            "type": "object",
            "properties": {
                "todos": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "content": {"type": "string"},
                            "status": {"type": "string", "enum": list(STATUSES)},
                        },
                        "required": ["content", "status"],
                    },
                }
            },
            "required": ["todos"],
        },
        handler=todo_tool,
    ),
    Tool(
        name="ask_user",
        description=(
            "Ask the user a question and wait for the answer. Use it when a choice cannot be inferred from the code "
            "or the conversation. Give 2-4 short options when the answer is a choice; the user can also type a reply."
        ),
        parameters={
            "type": "object",
            "properties": {
                "question": {"type": "string", "description": "One clear question"},
                "options": {
                    "type": "array",
                    "maxItems": 6,
                    "items": {"type": "string"},
                    "description": "Optional choices",
                },
            },
            "required": ["question"],
        },
        handler=ask_user_tool,
        preview_handler=_preview_ask,
    ),
    Tool(
        name="task",
        description=(
            "Delegate independent work to fresh subagents. Use the tasks array to split independent, "
            "non-overlapping workstreams (up to six) in one call, or description/prompt for a single investigation. "
            "Each prompt must be self-contained and name the area to inspect and the deliverable. Subagents can read, "
            "glob, grep, and list files. With allow_edits=true they can also write, edit, multi_edit, and notebook_edit; "
            "they still cannot run shell commands. Ask for a concise report with exact paths and evidence."
        ),
        parameters={
            "type": "object",
            "properties": {
                "description": {"type": "string", "description": "Short label for a single investigation"},
                "prompt": {"type": "string", "description": "Self-contained task for a single investigation"},
                "allow_edits": {
                    "type": "boolean",
                    "description": "Let the subagents change files (default false: read-only)",
                },
                "tasks": {
                    "type": "array",
                    "maxItems": 6,
                    "items": {
                        "type": "object",
                        "properties": {
                            "description": {"type": "string"},
                            "prompt": {"type": "string"},
                        },
                        "required": ["description", "prompt"],
                    },
                    "description": "Independent investigations to run as separate read-only subagents",
                },
            },
            "required": [],
        },
        handler=task_tool,
        preview_handler=_preview_task,
    ),
]
