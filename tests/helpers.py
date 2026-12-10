"""Test helpers: scripted provider and a fake OpenAI-compatible server."""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from heads.config import ProviderSettings
from heads.providers.base import LLMResponse, Provider, ToolCall, Usage


def make_settings(**overrides) -> ProviderSettings:
    data = dict(
        name="fake",
        kind="openai",
        base_url="http://127.0.0.1:9/v1",
        model="fake-model",
        api_key_env="",
        api_key=None,
        headers={},
        timeout=10,
        max_retries=0,
        context_window=128000,
        max_tokens=4096,
        temperature=0.0,
        max_tokens_field="max_tokens",
        stream_usage=True,
        tool_protocol="native",
    )
    data.update(overrides)
    return ProviderSettings(**data)


class ScriptedProvider(Provider):
    def __init__(self, responses: list[Any], settings: ProviderSettings | None = None):
        super().__init__(settings or make_settings(), None)
        self.responses = list(responses)
        self.calls: list[list[dict[str, Any]]] = []
        self.systems: list[str] = []
        self.tool_sets: list[list[dict[str, Any]]] = []

    def complete(self, messages, tools, system, on_text=None) -> LLMResponse:
        self.calls.append([dict(message) for message in messages])
        self.systems.append(system)
        self.tool_sets.append(tools)
        if not self.responses:
            raise AssertionError("ScriptedProvider ran out of responses")
        item = self.responses.pop(0)
        if callable(item):
            item = item(messages, tools, system)
        if isinstance(item, LLMResponse):
            response = item
        elif isinstance(item, str):
            response = LLMResponse(content=item, usage=Usage(10, 5), stop_reason="stop")
        elif isinstance(item, dict):
            calls = []
            for index, raw in enumerate(item.get("tool_calls") or []):
                if isinstance(raw, ToolCall):
                    calls.append(raw)
                else:
                    calls.append(
                        ToolCall(
                            id=raw.get("id", f"call_{index}"),
                            name=raw["name"],
                            arguments=raw.get("arguments") or {},
                            raw_arguments=json.dumps(raw.get("arguments") or {}),
                        )
                    )
            usage = item.get("usage") or {}
            response = LLMResponse(
                content=item.get("content", ""),
                tool_calls=calls,
                usage=Usage(usage.get("input", 10), usage.get("output", 5)),
                stop_reason=item.get("stop_reason", "tool_calls" if calls else "stop"),
            )
        else:
            raise TypeError(f"unsupported scripted response: {item!r}")
        if on_text and response.content:
            midpoint = max(1, len(response.content) // 2)
            on_text(response.content[:midpoint])
            on_text(response.content[midpoint:])
        return response


def text_chunks(text: str, usage: tuple[int, int] = (10, 5)) -> list[dict[str, Any]]:
    chunks: list[dict[str, Any]] = []
    for piece in (text[: len(text) // 2], text[len(text) // 2 :]):
        if piece:
            chunks.append({"choices": [{"index": 0, "delta": {"content": piece}}]})
    chunks.append(
        {
            "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": usage[0], "completion_tokens": usage[1]},
        }
    )
    return chunks


def tool_chunks(name: str, arguments: dict[str, Any], call_id: str = "call_1") -> list[dict[str, Any]]:
    raw = json.dumps(arguments)
    return [
        {
            "choices": [
                {
                    "index": 0,
                    "delta": {
                        "role": "assistant",
                        "tool_calls": [
                            {
                                "index": 0,
                                "id": call_id,
                                "type": "function",
                                "function": {"name": name, "arguments": ""},
                            }
                        ],
                    },
                }
            ]
        },
        {
            "choices": [
                {
                    "index": 0,
                    "delta": {
                        "tool_calls": [
                            {"index": 0, "function": {"arguments": raw[: len(raw) // 2]}}
                        ]
                    },
                }
            ]
        },
        {
            "choices": [
                {
                    "index": 0,
                    "delta": {
                        "tool_calls": [{"index": 0, "function": {"arguments": raw[len(raw) // 2 :]}}]
                    },
                }
            ]
        },
        {
            "choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}],
            "usage": {"prompt_tokens": 50, "completion_tokens": 10},
        },
    ]


class _Handler(BaseHTTPRequestHandler):
    server_version = "FakeOpenAI/1.0"

    def log_message(self, format, *args):  # noqa: A002
        pass

    def _json(self, payload: dict) -> None:
        body = json.dumps(payload).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        status = getattr(self.server, "get_status", None)
        if status:
            body = json.dumps({"error": {"message": "models unavailable"}}).encode()
            self.send_response(int(status))
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if self.path.rstrip("/").endswith("/models"):
            models = getattr(self.server, "models", None) or ["fake-model", "other-model"]
            self._json({"object": "list", "data": [{"id": name} for name in models]})
            return
        self.send_error(404)

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length)
        try:
            request = json.loads(body)
        except json.JSONDecodeError:
            self.send_error(400, "bad json")
            return
        with self.server.lock:  # type: ignore[attr-defined]
            self.server.requests.append(request)  # type: ignore[attr-defined]
            scripts = self.server.scripts  # type: ignore[attr-defined]
            if not scripts:
                self.send_error(500, "no scripted response")
                return
            script = scripts.pop(0)
        if callable(script):
            script = script(request)
        if isinstance(script, dict) and "__status__" in script:
            status = int(script["__status__"])
            payload = script.get("__json__") or {"error": {"message": script.get("message", "error")}}
            body = json.dumps(payload).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if isinstance(script, dict) and "__json__" in script:
            self._json(script["__json__"])
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        for chunk in script:
            if chunk == "[DONE]":
                data = "[DONE]"
            else:
                data = json.dumps(chunk)
            self.wfile.write(f"data: {data}\n\n".encode())
            self.wfile.flush()
        self.wfile.write(b"data: [DONE]\n\n")
        self.wfile.flush()


class FakeOpenAIServer:
    def __init__(
        self,
        scripts: list[list[Any]],
        get_status: int | None = None,
        models: list[str] | None = None,
    ):
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self.httpd.scripts = list(scripts)  # type: ignore[attr-defined]
        self.httpd.requests = []  # type: ignore[attr-defined]
        self.httpd.lock = threading.Lock()  # type: ignore[attr-defined]
        self.httpd.get_status = get_status  # type: ignore[attr-defined]
        self.httpd.models = models  # type: ignore[attr-defined]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    @property
    def base_url(self) -> str:
        host, port = self.httpd.server_address[:2]
        return f"http://{host}:{port}/v1"

    @property
    def requests(self) -> list[dict[str, Any]]:
        return self.httpd.requests  # type: ignore[attr-defined]

    def __enter__(self) -> "FakeOpenAIServer":
        self.thread.start()
        return self

    def __exit__(self, exc_type, exc, tb):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=2)
