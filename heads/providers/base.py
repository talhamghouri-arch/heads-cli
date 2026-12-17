"""Provider-agnostic types shared by the agent loop and model adapters."""

from __future__ import annotations

import json
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any, Callable

from ..config import ProviderSettings

TextCallback = Callable[[str], None] | None


@dataclass
class Usage:
    input_tokens: int = 0
    output_tokens: int = 0

    def __add__(self, other: "Usage") -> "Usage":
        return Usage(self.input_tokens + other.input_tokens, self.output_tokens + other.output_tokens)

    def as_dict(self) -> dict[str, int]:
        return {"input_tokens": self.input_tokens, "output_tokens": self.output_tokens}


@dataclass
class ToolCall:
    id: str
    name: str
    arguments: dict[str, Any] = field(default_factory=dict)
    raw_arguments: str = ""
    parse_error: str | None = None

    def message_block(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "type": "function",
            "function": {
                "name": self.name,
                "arguments": self.raw_arguments or json.dumps(self.arguments, ensure_ascii=False),
            },
        }


@dataclass
class LLMResponse:
    content: str = ""
    tool_calls: list[ToolCall] = field(default_factory=list)
    usage: Usage = field(default_factory=Usage)
    stop_reason: str = ""

    @property
    def has_tools(self) -> bool:
        return bool(self.tool_calls)


class ProviderError(Exception):
    def __init__(
        self,
        message: str,
        status: int | None = None,
        retryable: bool = False,
        retry_after: float | None = None,
    ):
        super().__init__(message)
        self.message = message
        self.status = status
        self.retryable = retryable
        # Seconds the provider asked us to wait (Retry-After), if it said.
        self.retry_after = retry_after


class Provider(ABC):
    def __init__(self, settings: ProviderSettings, api_key: str | None = None):
        self.settings = settings
        self.api_key = api_key

    @property
    def model(self) -> str:
        return self.settings.model

    @property
    def context_window(self) -> int:
        return self.settings.context_window

    @abstractmethod
    def complete(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        system: str,
        on_text: TextCallback = None,
    ) -> LLMResponse:
        """Stream one assistant turn and return the finished result."""

    def list_models(self) -> list[str]:
        raise ProviderError(f"{self.settings.name} does not expose a model list endpoint")

    def set_notifier(self, callback: Callable[[str, str], None] | None) -> None:
        """Attach a ``(text, level)`` sink for provider-level progress events."""
        return None

    def __repr__(self) -> str:
        return f"{type(self).__name__}({self.settings.name}:{self.settings.model})"
