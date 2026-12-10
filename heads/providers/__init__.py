"""Provider factory and failover wiring."""

from __future__ import annotations

from typing import Callable

from ..config import Config, ConfigError, ProviderSettings
from .anthropic import AnthropicProvider
from .base import LLMResponse, Provider, ProviderError, ToolCall, Usage
from .openai_compat import OpenAICompatibleProvider
from .routing import Route, RoutingProvider, build_routing_provider


def build_provider(settings: ProviderSettings, api_key: str | None) -> Provider:
    if settings.kind == "anthropic":
        return AnthropicProvider(settings, api_key)
    if settings.kind == "openai":
        return OpenAICompatibleProvider(settings, api_key)
    raise ConfigError(f"unsupported provider type: {settings.kind}")


def provider_from_config(
    config: Config,
    notify: Callable[[str, str], None] | None = None,
    **overrides,
) -> Provider:
    """Build the configured provider with automatic failover when possible."""
    settings = config.provider(**overrides)
    return build_routing_provider(config, settings, build_provider, notify=notify)


__all__ = [
    "LLMResponse",
    "Provider",
    "ProviderError",
    "Route",
    "RoutingProvider",
    "ToolCall",
    "Usage",
    "build_provider",
    "build_routing_provider",
    "provider_from_config",
]
