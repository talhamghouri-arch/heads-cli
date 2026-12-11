"""Token estimation and conversation compaction."""

from __future__ import annotations

import json
from typing import Any

from .util import estimate_tokens, truncate_middle
from .media import IMAGE_TOKEN_ESTIMATE

SUMMARY_SYSTEM = """You are the context compactor for Heads CLI, a coding agent.
Summarize the transcript below so another coding agent can continue the work without the raw history.

Preserve, with exact detail:
- the user's goals, constraints, preferences, and explicit rejections
- decisions made and why
- files inspected or changed, with exact paths
- commands run, test results, error messages, and fixes
- pending tasks and the most useful next step

Drop:
- chit-chat, repeated explanations, and raw file dumps
- large command output unless a specific line matters

Output 200-800 words of tight bullet points. No preamble. Do not invent facts."""


def estimate_message_tokens(message: dict[str, Any]) -> int:
    content = message.get("content")
    if isinstance(content, list):
        text = json.dumps(content, ensure_ascii=False)
    else:
        text = str(content or "")
    total = estimate_tokens(text)
    total += len(message.get("images") or []) * IMAGE_TOKEN_ESTIMATE
    for call in message.get("tool_calls") or []:
        function = call.get("function") or {}
        total += estimate_tokens(str(function.get("name", ""))) + estimate_tokens(str(function.get("arguments", "")))
    return total + 6


def estimate_history_tokens(messages: list[dict[str, Any]]) -> int:
    return sum(estimate_message_tokens(message) for message in messages)


def transcript_for_summary(messages: list[dict[str, Any]], max_chars: int = 90_000) -> str:
    chunks: list[str] = []
    for message in messages:
        role = message.get("role", "?")
        content = str(message.get("content") or "")
        if role == "tool":
            content = truncate_middle(content, 1_800)
        elif role == "assistant":
            content = truncate_middle(content, 3_000)
        else:
            content = truncate_middle(content, 6_000)
        images = message.get("images") or []
        if images:
            labels = ", ".join(str(item.get("name") or "image") for item in images)
            content = (content + f"\n[image attachments: {labels}]").strip()
        chunks.append(f"### {role}\n{content}".strip())
        for call in message.get("tool_calls") or []:
            function = call.get("function") or {}
            args = truncate_middle(str(function.get("arguments", "")), 1_000)
            chunks.append(f"### tool call: {function.get('name', '?')}\n{args}")
    text = "\n\n".join(chunks)
    return truncate_middle(text, max_chars)


def keep_index(messages: list[dict[str, Any]], keep_recent_turns: int) -> int:
    """Index where the last N user turns begin; never returns 0."""
    user_indexes = [index for index, message in enumerate(messages) if message.get("role") == "user"]
    if len(user_indexes) <= keep_recent_turns:
        return 0
    return user_indexes[-keep_recent_turns]


def compact(
    provider: Any,
    messages: list[dict[str, Any]],
    keep_recent_turns: int = 2,
    instructions: str = "",
) -> dict[str, Any] | None:
    """Replace older turns with a model-written summary. Returns None if nothing to do."""
    cut = keep_index(messages, max(1, keep_recent_turns))
    if cut <= 0:
        return None
    older = messages[:cut]
    if not older:
        return None
    prompt = "Conversation to compact:\n\n" + transcript_for_summary(older)
    if instructions.strip():
        prompt += "\n\nExtra compaction instructions from the user:\n" + instructions.strip()
    response = provider.complete(
        messages=[{"role": "user", "content": prompt}],
        tools=[],
        system=SUMMARY_SYSTEM,
        on_text=None,
    )
    summary = (response.content or "").strip()
    if not summary:
        return None
    before = estimate_history_tokens(messages)
    summary_message = {
        "role": "user",
        "content": (
            "[Earlier conversation, compacted by Heads. This is background context, not a new request.]\n\n" + summary
        ),
    }
    new_messages = [summary_message, *messages[cut:]]
    after = estimate_history_tokens(new_messages)
    return {
        "messages": new_messages,
        "summary": summary,
        "dropped": len(older),
        "tokens_before": before,
        "tokens_after": after,
        "usage": response.usage,
    }


def should_compact(history_tokens: int, system_text: str, context_window: int, ratio: float) -> bool:
    if context_window <= 0:
        return False
    ratio = min(max(ratio, 0.3), 0.98)
    return history_tokens + estimate_tokens(system_text) > int(context_window * ratio)
