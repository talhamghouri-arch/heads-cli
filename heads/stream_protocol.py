"""Contract for the newline-delimited JSON events used by ``--stream-json``.

Schema version 1 is stable: events always include ``schema_version`` and
``type``. New fields may be added later, so consumers must ignore fields they
do not know. Event names and required fields do not change within version 1.
"""

from __future__ import annotations

from typing import Any

SCHEMA_VERSION = 1

EVENT_FIELDS: dict[str, tuple[str, ...]] = {
    "request_start": (),
    "text_delta": ("text",),
    "request_end": ("text",),
    "tool_begin": ("name", "args", "detail"),
    "tool_delta": ("name", "text"),
    "tool_result": ("name", "is_error", "display", "text"),
    "notice": ("level", "text"),
    "approval_denied": ("name", "reason"),
    "interrupted": (),
    "usage": ("input_tokens", "output_tokens"),
    "result": (
        "text",
        "session_id",
        "usage",
        "requests",
        "tool_calls",
        "duration",
        "interrupted",
        "error",
    ),
}


def validate_event(event: Any) -> list[str]:
    """Return human-readable contract errors for one decoded event."""
    if not isinstance(event, dict):
        return ["event is not a JSON object"]
    errors: list[str] = []
    if event.get("schema_version") != SCHEMA_VERSION:
        errors.append(f"schema_version must be {SCHEMA_VERSION}")
    kind = event.get("type")
    if kind not in EVENT_FIELDS:
        errors.append(f"unknown event type: {kind!r}")
        return errors
    for field in EVENT_FIELDS[kind]:
        if field not in event:
            errors.append(f"{kind} event is missing field {field!r}")
    if kind == "result" and isinstance(event.get("usage"), dict):
        for field in ("input_tokens", "output_tokens", "session_input_tokens", "session_output_tokens"):
            if field not in event["usage"]:
                errors.append(f"result.usage is missing field {field!r}")
    return errors


def validate_line(line: str) -> list[str]:
    """Validate one JSONL line."""
    import json

    try:
        event = json.loads(line)
    except (TypeError, ValueError) as exc:
        return [f"invalid JSON: {exc}"]
    return validate_event(event)
