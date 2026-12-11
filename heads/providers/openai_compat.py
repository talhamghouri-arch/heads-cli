"""OpenAI-compatible /chat/completions adapter.

Works with OpenAI, OpenRouter, Ollama, llama.cpp server, LM Studio, vLLM,
DeepSeek, Groq, and anything else that implements the same wire format.
"""

from __future__ import annotations

import json
import socket
from typing import Any
from urllib.parse import urlsplit

from ..config import ProviderSettings
from ..media import data_url
from ..util import truncate_middle
from .base import LLMResponse, Provider, ProviderError, ToolCall, Usage
from .http import get_json, is_json_response, iter_sse, models_url, open_sse, read_json_response, sleep_before_retry


def _text_from_content(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for part in content:
            if isinstance(part, dict) and part.get("type") in (None, "text", "output_text"):
                parts.append(str(part.get("text", "")))
        return "".join(parts)
    return ""


def _usage_from(payload: dict[str, Any] | None) -> Usage:
    if not isinstance(payload, dict):
        return Usage()
    input_tokens = payload.get("prompt_tokens", payload.get("input_tokens", 0)) or 0
    output_tokens = payload.get("completion_tokens", payload.get("output_tokens", 0)) or 0
    try:
        return Usage(int(input_tokens), int(output_tokens))
    except (TypeError, ValueError):
        return Usage()


def _parse_tool_calls(raw_calls: list[dict[str, Any]]) -> list[ToolCall]:
    calls: list[ToolCall] = []
    for index, raw in enumerate(raw_calls):
        function = raw.get("function") or {}
        raw_args = function.get("arguments", "")
        if not isinstance(raw_args, str):
            raw_args = json.dumps(raw_args, ensure_ascii=False)
        parse_error = None
        arguments: dict[str, Any] = {}
        try:
            parsed = json.loads(raw_args or "{}")
            if isinstance(parsed, dict):
                arguments = parsed
            else:
                parse_error = "tool arguments must be a JSON object"
        except json.JSONDecodeError as exc:
            parse_error = f"invalid JSON in tool arguments: {exc}"
        calls.append(
            ToolCall(
                id=str(raw.get("id") or f"call_{index}"),
                name=str(function.get("name") or "unknown"),
                arguments=arguments,
                raw_arguments=raw_args,
                parse_error=parse_error,
            )
        )
    return calls


class OpenAICompatibleProvider(Provider):
    def __init__(self, settings: ProviderSettings, api_key: str | None):
        super().__init__(settings, api_key)
        base = settings.base_url.rstrip("/")
        if base.endswith("/chat/completions"):
            self.endpoint = base
        elif urlsplit(base).path.rstrip("/"):
            # The base URL already names an API root (for example /v1,
            # /api/v1, /openai/v1, or Google's /v1beta/openai).
            self.endpoint = base + "/chat/completions"
        else:
            self.endpoint = base + "/v1/chat/completions"

    def _resolve_local_model(self) -> None:
        """Pick the server's first model when the configured one is a placeholder."""
        models = self.list_models()
        if not models:
            raise ProviderError(
                f"{self.settings.name} reported no models; load a model in the local server first"
            )
        self.settings.model = models[0]

    def _headers(self) -> dict[str, str]:
        headers = dict(self.settings.headers)
        if self.api_key:
            headers.setdefault("Authorization", f"Bearer {self.api_key}")
        return headers

    def _payload(self, messages, tools, system, stream: bool = True) -> dict[str, Any]:
        wire: list[dict[str, Any]] = []
        if system.strip():
            wire.append({"role": "system", "content": system})
        for message in messages:
            role = message.get("role")
            if role == "user":
                images = message.get("images") or []
                if images:
                    parts: list[dict[str, Any]] = []
                    text = str(message.get("content") or "")
                    if text:
                        parts.append({"type": "text", "text": text})
                    for image in images:
                        parts.append(
                            {
                                "type": "image_url",
                                "image_url": {"url": data_url(image)},
                            }
                        )
                    wire.append({"role": "user", "content": parts})
                else:
                    wire.append({"role": "user", "content": message.get("content") or ""})
            elif role == "assistant":
                entry: dict[str, Any] = {"role": "assistant"}
                content = message.get("content") or ""
                calls = message.get("tool_calls") or []
                entry["content"] = content if content else None
                if calls:
                    entry["tool_calls"] = calls
                if entry["content"] or calls:
                    wire.append(entry)
            elif role == "tool":
                wire.append(
                    {
                        "role": "tool",
                        "tool_call_id": message.get("tool_call_id", ""),
                        "content": message.get("content") or "",
                    }
                )
        payload: dict[str, Any] = {
            "model": self.settings.model,
            "messages": wire,
            "stream": stream,
        }
        if tools:
            payload["tools"] = tools
        if self.settings.max_tokens:
            payload[self.settings.max_tokens_field] = self.settings.max_tokens
        if self.settings.temperature is not None:
            payload["temperature"] = self.settings.temperature
        if stream and self.settings.stream_usage:
            payload["stream_options"] = {"include_usage": True}
        return payload

    def complete(self, messages, tools, system, on_text=None) -> LLMResponse:
        if self.settings.is_local and self.settings.model.strip() in ("", "local-model"):
            self._resolve_local_model()
        payload = self._payload(messages, tools, system, stream=True)
        emitted = [False]
        retries = max(0, self.settings.max_retries)
        attempt = 0
        while True:
            try:
                return self._stream_once(payload, on_text, emitted)
            except ProviderError as exc:
                if (
                    exc.status == 400
                    and "stream_options" in payload
                    and "stream_options" in exc.message.lower()
                ):
                    payload.pop("stream_options", None)
                    emitted[0] = False
                    continue
                if exc.retryable and not emitted[0] and attempt < retries:
                    sleep_before_retry(attempt, exc.retry_after)
                    attempt += 1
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
                data = read_json_response(response)
                return self._from_message_response(data, on_text, emitted)

            text_parts: list[str] = []
            calls: dict[int, dict[str, str]] = {}
            last_index = 0
            stop_reason = ""
            usage = Usage()
            finished = False
            for event, data in iter_sse(response):
                if not data:
                    continue
                data = data.strip()
                if data == "[DONE]":
                    finished = True
                    break
                try:
                    chunk = json.loads(data)
                except json.JSONDecodeError:
                    if data.startswith("{"):
                        raise ProviderError(f"malformed event from server: {truncate_middle(data, 300)}") from None
                    continue
                if not isinstance(chunk, dict):
                    continue
                if chunk.get("error"):
                    error = chunk["error"]
                    message = error.get("message") if isinstance(error, dict) else str(error)
                    raise ProviderError(f"provider error: {message}")
                chunk_usage = chunk.get("usage")
                if chunk_usage:
                    parsed_usage = _usage_from(chunk_usage)
                    if parsed_usage.input_tokens or parsed_usage.output_tokens:
                        usage = parsed_usage
                choices = chunk.get("choices") or []
                if not choices:
                    continue
                choice = choices[0] if isinstance(choices[0], dict) else {}
                delta = choice.get("delta") or choice.get("message") or {}
                if choice.get("finish_reason"):
                    stop_reason = str(choice["finish_reason"])
                content = _text_from_content(delta.get("content"))
                if content:
                    text_parts.append(content)
                    emitted[0] = True
                    if on_text:
                        on_text(content)
                elif delta.get("reasoning_content") and not text_parts:
                    # Reasoning is intentionally not shown or persisted; it is not
                    # portable across providers and wastes context.
                    pass
                for raw_call in delta.get("tool_calls") or []:
                    if not isinstance(raw_call, dict):
                        continue
                    function = raw_call.get("function") or {}
                    index = raw_call.get("index")
                    if not isinstance(index, int):
                        new_id = raw_call.get("id")
                        if new_id and new_id not in {item.get("id") for item in calls.values()}:
                            index = (max(calls) + 1) if calls else 0
                        else:
                            index = last_index
                    last_index = index
                    entry = calls.setdefault(index, {"id": "", "name": "", "arguments": ""})
                    if raw_call.get("id"):
                        entry["id"] = str(raw_call["id"])
                    if function.get("name"):
                        entry["name"] = str(function["name"])
                    args = function.get("arguments")
                    if isinstance(args, str):
                        entry["arguments"] += args
                    elif args is not None:
                        entry["arguments"] += json.dumps(args, ensure_ascii=False)
                if not finished and choice.get("finish_reason") == "stop":
                    finished = True
        if not finished and not text_parts and not calls:
            raise ProviderError("provider returned an empty stream", retryable=True)
        raw_calls = [
            {
                "index": index,
                "id": calls[index]["id"],
                "type": "function",
                "function": {
                    "name": calls[index]["name"],
                    "arguments": calls[index]["arguments"],
                },
            }
            for index in sorted(calls)
        ]
        return LLMResponse(
            content="".join(text_parts),
            tool_calls=_parse_tool_calls(raw_calls),
            usage=usage,
            stop_reason=stop_reason or ("tool_calls" if raw_calls else "stop"),
        )

    def _from_message_response(self, data: dict, on_text, emitted: list[bool]) -> LLMResponse:
        if data.get("error"):
            error = data["error"]
            message = error.get("message") if isinstance(error, dict) else str(error)
            raise ProviderError(f"provider error: {message}")
        choices = data.get("choices") or []
        if not choices:
            raise ProviderError("provider response contained no choices")
        message = choices[0].get("message") or {}
        content = _text_from_content(message.get("content"))
        if content:
            emitted[0] = True
            if on_text:
                on_text(content)
        return LLMResponse(
            content=content,
            tool_calls=_parse_tool_calls(message.get("tool_calls") or []),
            usage=_usage_from(data.get("usage")),
            stop_reason=str(choices[0].get("finish_reason") or ""),
        )

    def list_models(self) -> list[str]:
        data = get_json(models_url(self.settings.base_url), self._headers(), self.settings.timeout, self.settings.api_key_env)
        rows = data.get("data", data.get("models", []))
        models: list[str] = []
        for row in rows:
            if isinstance(row, dict):
                name = row.get("id") or row.get("name")
                if name:
                    models.append(str(name))
            elif isinstance(row, str):
                models.append(row)
        return sorted(set(models))
