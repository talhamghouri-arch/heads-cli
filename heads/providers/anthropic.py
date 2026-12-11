"""Anthropic Messages API adapter (native tool use + SSE streaming)."""

from __future__ import annotations

import json
from typing import Any

from ..config import ProviderSettings
from ..util import truncate_middle
from .base import LLMResponse, Provider, ProviderError, ToolCall, Usage
from .http import get_json, is_json_response, iter_sse, open_sse, read_json_response, sleep_before_retry

ANTHROPIC_VERSION = "2023-06-01"


def _text_block(text: str) -> dict[str, Any]:
    return {"type": "text", "text": text}


def _convert_messages(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Canonical OpenAI-ish history -> Anthropic content-block messages."""
    converted: list[dict[str, Any]] = []

    def add(role: str, blocks: list[dict[str, Any]]) -> None:
        if not blocks:
            return
        if converted and converted[-1]["role"] == role:
            converted[-1]["content"].extend(blocks)
        else:
            converted.append({"role": role, "content": blocks})

    for message in messages:
        role = message.get("role")
        content = str(message.get("content") or "")
        if role == "user":
            blocks: list[dict[str, Any]] = []
            if content:
                blocks.append(_text_block(content))
            for image in message.get("images") or []:
                blocks.append(
                    {
                        "type": "image",
                        "source": {
                            "type": "base64",
                            "media_type": str(image.get("media_type") or "image/png"),
                            "data": str(image.get("data") or ""),
                        },
                    }
                )
            if blocks:
                add("user", blocks)
        elif role == "assistant":
            blocks: list[dict[str, Any]] = []
            if content:
                blocks.append(_text_block(content))
            for call in message.get("tool_calls") or []:
                function = call.get("function") or {}
                call_id = str(call.get("id") or "")
                if not call_id:
                    call_id = f"toolu_{len(blocks)}_{len(converted)}"
                arguments = function.get("arguments")
                if isinstance(arguments, str):
                    try:
                        parsed = json.loads(arguments or "{}")
                        arguments = parsed if isinstance(parsed, dict) else {}
                    except json.JSONDecodeError:
                        arguments = {}
                if not isinstance(arguments, dict):
                    arguments = {}
                blocks.append(
                    {
                        "type": "tool_use",
                        "id": call_id,
                        "name": str(function.get("name") or "unknown"),
                        "input": arguments,
                    }
                )
            add("assistant", blocks)
        elif role == "tool":
            add(
                "user",
                [
                    {
                        "type": "tool_result",
                        "tool_use_id": str(message.get("tool_call_id") or ""),
                        "content": content,
                    }
                ],
            )
    return converted


def _convert_tools(tools: list[dict[str, Any]]) -> list[dict[str, Any]]:
    converted = []
    for tool in tools:
        function = tool.get("function") or {}
        converted.append(
            {
                "name": function.get("name", ""),
                "description": function.get("description", ""),
                "input_schema": function.get("parameters") or {"type": "object", "properties": {}},
            }
        )
    return converted


def _usage_from(payload: dict[str, Any] | None) -> Usage:
    if not isinstance(payload, dict):
        return Usage()
    try:
        return Usage(int(payload.get("input_tokens") or 0), int(payload.get("output_tokens") or 0))
    except (TypeError, ValueError):
        return Usage()


class AnthropicProvider(Provider):
    def __init__(self, settings: ProviderSettings, api_key: str | None):
        super().__init__(settings, api_key)
        base = settings.base_url.rstrip("/")
        if base.endswith("/messages"):
            self.endpoint = base
        elif base.endswith("/v1"):
            self.endpoint = base + "/messages"
        else:
            self.endpoint = base + "/v1/messages"

    def _headers(self) -> dict[str, str]:
        headers = dict(self.settings.headers)
        headers.setdefault("anthropic-version", ANTHROPIC_VERSION)
        if self.api_key:
            headers.setdefault("x-api-key", self.api_key)
        return headers

    def _payload(self, messages, tools, system) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "model": self.settings.model,
            "max_tokens": self.settings.max_tokens,
            "messages": _convert_messages(messages),
            "stream": True,
        }
        if system.strip():
            if self.settings.prompt_cache:
                # Cache the long, stable prefix so repeated turns only pay for
                # the new messages. Tools are marked below as well.
                payload["system"] = [
                    {"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}
                ]
            else:
                payload["system"] = system
        if tools:
            converted = _convert_tools(tools)
            if self.settings.prompt_cache and converted:
                converted[-1] = {**converted[-1], "cache_control": {"type": "ephemeral"}}
            payload["tools"] = converted
        if self.settings.temperature is not None:
            payload["temperature"] = min(1.0, max(0.0, self.settings.temperature))
        return payload

    def complete(self, messages, tools, system, on_text=None) -> LLMResponse:
        payload = self._payload(messages, tools, system)
        emitted = [False]
        retries = max(0, self.settings.max_retries)
        attempt = 0
        while True:
            try:
                return self._stream_once(payload, on_text, emitted)
            except ProviderError as exc:
                if exc.retryable and not emitted[0] and attempt < retries:
                    sleep_before_retry(attempt, exc.retry_after)
                    attempt += 1
                    emitted[0] = False
                    continue
                if emitted[0]:
                    raise ProviderError(
                        f"{exc.message} (stream interrupted after partial output)",
                        status=exc.status,
                    ) from None
                raise

    def _stream_once(self, payload: dict, on_text, emitted: list[bool]) -> LLMResponse:
        response = open_sse(
            self.endpoint,
            payload,
            self._headers(),
            self.settings.timeout,
            env_name=self.settings.api_key_env,
        )
        with response:
            if is_json_response(response):
                return self._from_message_response(read_json_response(response), on_text, emitted)

            text_parts: list[str] = []
            calls: dict[int, dict[str, Any]] = {}
            usage = Usage()
            stop_reason = ""
            for event, data in iter_sse(response):
                if not data:
                    continue
                try:
                    chunk = json.loads(data)
                except json.JSONDecodeError:
                    raise ProviderError(f"malformed event from server: {truncate_middle(data, 300)}") from None
                if not isinstance(chunk, dict):
                    continue
                kind = chunk.get("type") or event
                if kind == "error":
                    error = chunk.get("error") or {}
                    message = error.get("message") if isinstance(error, dict) else str(error)
                    error_type = error.get("type") if isinstance(error, dict) else ""
                    retryable = error_type in ("overloaded_error", "rate_limit_error", "api_error")
                    raise ProviderError(f"provider error: {message}", retryable=retryable)
                if kind == "message_start":
                    message = chunk.get("message") or {}
                    usage = _usage_from(message.get("usage") or {})
                elif kind == "content_block_start":
                    index = int(chunk.get("index") or 0)
                    block = chunk.get("content_block") or {}
                    if block.get("type") == "text" and block.get("text"):
                        text_parts.append(str(block["text"]))
                        emitted[0] = True
                        if on_text:
                            on_text(str(block["text"]))
                    elif block.get("type") == "tool_use":
                        initial = block.get("input")
                        calls[index] = {
                            "id": str(block.get("id") or f"toolu_{index}"),
                            "name": str(block.get("name") or "unknown"),
                            "arguments": "",
                            "initial": initial if isinstance(initial, dict) and initial else None,
                        }
                elif kind == "content_block_delta":
                    index = int(chunk.get("index") or 0)
                    delta = chunk.get("delta") or {}
                    delta_type = delta.get("type")
                    if delta_type == "text_delta":
                        text = str(delta.get("text") or "")
                        if text:
                            text_parts.append(text)
                            emitted[0] = True
                            if on_text:
                                on_text(text)
                    elif delta_type == "input_json_delta":
                        entry = calls.setdefault(
                            index, {"id": f"toolu_{index}", "name": "unknown", "arguments": "", "initial": None}
                        )
                        entry["arguments"] += str(delta.get("partial_json") or "")
                elif kind == "message_delta":
                    delta = chunk.get("delta") or {}
                    if delta.get("stop_reason"):
                        stop_reason = str(delta["stop_reason"])
                    new_usage = _usage_from(chunk.get("usage") or {})
                    if new_usage.output_tokens or not usage.output_tokens:
                        usage.output_tokens = new_usage.output_tokens or usage.output_tokens
                    if new_usage.input_tokens:
                        usage.input_tokens = new_usage.input_tokens
                elif kind == "message_stop":
                    break

        tool_calls: list[ToolCall] = []
        for index in sorted(calls):
            entry = calls[index]
            raw_args = entry["arguments"]
            if not raw_args and entry.get("initial"):
                raw_args = json.dumps(entry["initial"], ensure_ascii=False)
            arguments: dict[str, Any] = {}
            parse_error = None
            try:
                parsed = json.loads(raw_args or "{}")
                if isinstance(parsed, dict):
                    arguments = parsed
                else:
                    parse_error = "tool arguments must be a JSON object"
            except json.JSONDecodeError as exc:
                parse_error = f"invalid JSON in tool arguments: {exc}"
            tool_calls.append(
                ToolCall(
                    id=str(entry["id"]),
                    name=str(entry["name"]),
                    arguments=arguments,
                    raw_arguments=raw_args,
                    parse_error=parse_error,
                )
            )
        return LLMResponse(
            content="".join(text_parts),
            tool_calls=tool_calls,
            usage=usage,
            stop_reason=stop_reason or ("tool_use" if tool_calls else "end_turn"),
        )

    def _from_message_response(self, data: dict, on_text, emitted: list[bool]) -> LLMResponse:
        if data.get("type") == "error":
            error = data.get("error") or {}
            raise ProviderError(f"provider error: {error.get('message', 'unknown')}")
        text_parts: list[str] = []
        calls: list[ToolCall] = []
        for block in data.get("content") or []:
            if block.get("type") == "text":
                text = str(block.get("text") or "")
                text_parts.append(text)
                if text:
                    emitted[0] = True
                    if on_text:
                        on_text(text)
            elif block.get("type") == "tool_use":
                arguments = block.get("input") if isinstance(block.get("input"), dict) else {}
                raw_args = json.dumps(arguments, ensure_ascii=False)
                calls.append(
                    ToolCall(
                        id=str(block.get("id") or f"toolu_{len(calls)}"),
                        name=str(block.get("name") or "unknown"),
                        arguments=arguments,
                        raw_arguments=raw_args,
                    )
                )
        return LLMResponse(
            content="".join(text_parts),
            tool_calls=calls,
            usage=_usage_from(data.get("usage") or {}),
            stop_reason=str(data.get("stop_reason") or ""),
        )

    def list_models(self) -> list[str]:
        base = self.settings.base_url.rstrip("/")
        url = base + "/models" if base.endswith("/v1") else base + "/v1/models"
        data = get_json(url, self._headers(), self.settings.timeout, self.settings.api_key_env)
        models = []
        for row in data.get("data") or []:
            if isinstance(row, dict) and row.get("id"):
                models.append(str(row["id"]))
        return sorted(set(models))
