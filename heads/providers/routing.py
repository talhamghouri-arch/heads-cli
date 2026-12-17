"""Provider failover across credentials and endpoints.

A request is attempted with the active provider, its other keys, then every
configured fallback provider. Failures before the first streamed token are
retryable; after that a second attempt would duplicate visible output, so the
original error is raised instead.

The router is deliberately conservative:

* a dead credential is parked for a long cooldown, not retried on every turn
* a transient failure is parked briefly so a healthy provider can take over
* the provider that worked last stays active for the rest of the session
* when everything fails, every candidate is retried on the next user turn
  instead of refusing to make a request until a timer expires
"""

from __future__ import annotations

import time
import unicodedata
from dataclasses import dataclass
from typing import Any, Callable

from ..config import Config, ConfigError, ProviderSettings
from .base import LLMResponse, Provider, ProviderError

AUTH_STATUSES = (401, 403)
HARD_COOLDOWN = 900.0


@dataclass(frozen=True)
class Route:
    """One credential/endpoint pair the router may use."""

    settings: ProviderSettings
    key_label: str = ""
    key: str | None = None

    @property
    def name(self) -> str:
        return self.settings.name

    @property
    def label(self) -> str:
        return f"{self.settings.name} ({self.key_label})" if self.key_label else self.settings.name


@dataclass
class _Attempt:
    route: Route
    error: ProviderError
    hard: bool


class RoutingProvider(Provider):
    """A Provider that fails over before any output has been streamed."""

    def __init__(
        self,
        routes: list[Route],
        factory: Callable[[ProviderSettings, str | None], Provider],
        notify: Callable[[str, str], None] | None = None,
        clock: Callable[[], float] = time.monotonic,
        cooldown: float = 120.0,
        auth_cooldown: float = HARD_COOLDOWN,
        max_attempts: int = 8,
    ):
        if not routes:
            raise ConfigError("routing needs at least one provider")
        self.routes = list(routes)
        self._factory = factory
        self._notify_callback = notify
        self._clock = clock
        self._cooldown = max(0.0, float(cooldown))
        self._auth_cooldown = max(self._cooldown, float(auth_cooldown))
        self._max_attempts = max(1, int(max_attempts))
        self._instances: dict[int, Provider] = {}
        self._cooling: dict[int, float] = {}
        self._hard: set[int] = set()
        self._last_failures: dict[int, ProviderError] = {}
        self._active = 0
        self.last_error: ProviderError | None = None
        provider = self._instance(0)
        super().__init__(provider.settings, provider.api_key)

    # ---- Provider API ---------------------------------------------------------

    @property
    def active_route(self) -> Route:
        return self.routes[self._active]

    def set_notifier(self, callback: Callable[[str, str], None] | None) -> None:
        self._notify_callback = callback

    def complete(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        system: str,
        on_text=None,
    ) -> LLMResponse:
        attempts: list[_Attempt] = []
        now = self._clock()
        order = self._attempt_order()
        limit = min(self._max_attempts, len(order))
        soft_failure = False

        for position, index in enumerate(order[:limit]):
            if self._is_cooling(index, now):
                continue
            route = self.routes[index]
            emitted = [False]

            def stream(chunk: str, _index=index, _emitted=emitted) -> None:
                _emitted[0] = True
                if on_text:
                    on_text(chunk)

            try:
                provider = self._instance(index)
                response = provider.complete(messages, tools, system, stream)
            except ProviderError as exc:
                if emitted[0]:
                    # The user already saw part of this answer. Switching now
                    # would interleave two models, so report the real failure.
                    raise ProviderError(
                        f"{route.label}: {exc.message} (stream interrupted after partial output)",
                        status=exc.status,
                    ) from None
                hard = exc.status in AUTH_STATUSES
                soft_failure = soft_failure or not hard
                self._park(index, exc, now)
                self._last_failures[index] = exc
                self.last_error = exc
                attempts.append(_Attempt(route, exc, hard))
                remaining = [
                    candidate
                    for candidate in order[position + 1 : limit]
                    if not self._is_cooling(candidate, now)
                ]
                if remaining:
                    self._notify(
                        f"{route.label} failed: {_short(exc.message)}. Trying the next configured provider.",
                        "warning",
                    )
                continue

            self._cooling.pop(index, None)
            self._hard.discard(index)
            self._last_failures.pop(index, None)
            if index != self._active:
                self._promote(index, route)
            return response

        # Every usable route failed. Preserve hard (bad credential) cooldowns,
        # but let the next user turn retry transient failures immediately.
        if soft_failure or not attempts:
            self._cooling = {i: until for i, until in self._cooling.items() if i in self._hard}
        if not attempts:
            # Everything was cooling from an earlier turn and max_attempts
            # filtered it out. Explain that instead of pretending a call ran.
            detail = "; ".join(
                f"{self.routes[i].label}: "
                f"{_short(self._last_failures[i].message) if i in self._last_failures else 'in cooldown'}"
                for i in order
            )
            raise ProviderError(f"no provider is currently available ({detail})")
        summary = "\n".join(f"  - {item.route.label}: {_short(item.error.message)}" for item in attempts)
        raise ProviderError(f"every configured provider failed:\n{summary}")

    def list_models(self) -> list[str]:
        last: ProviderError | None = None
        for index in self._attempt_order():
            try:
                return self._instance(index).list_models()
            except ProviderError as exc:
                last = exc
                continue
        if last is not None:
            raise last
        return []

    # ---- status ---------------------------------------------------------------

    def describe(self) -> list[str]:
        """Human-readable routing state for /provider."""
        now = self._clock()
        rows = []
        for index, route in enumerate(self.routes):
            marker = "*" if index == self._active else " "
            until = self._cooling.get(index)
            state = ""
            if until is not None and until > now:
                state = f"  cooling {int(until - now)}s"
                if index in self._hard:
                    state += " (credential rejected)"
            key = f"  key: {route.key_label}" if route.key_label else ""
            rows.append(f"  {marker} {sanitize_label(route.name)}  {sanitize_label(route.settings.model)}{key}{state}")
        return rows

    # ---- internals ------------------------------------------------------------

    def _instance(self, index: int) -> Provider:
        provider = self._instances.get(index)
        if provider is None:
            route = self.routes[index]
            provider = self._factory(route.settings, route.key)
            self._instances[index] = provider
        return provider

    def _attempt_order(self) -> list[int]:
        total = len(self.routes)
        return [(self._active + offset) % total for offset in range(total)]

    def _is_cooling(self, index: int, now: float) -> bool:
        until = self._cooling.get(index)
        return until is not None and until > now

    def _park(self, index: int, error: ProviderError, now: float) -> None:
        hard = error.status in AUTH_STATUSES
        seconds = self._auth_cooldown if hard else self._cooldown
        if seconds > 0:
            self._cooling[index] = now + seconds
        if hard:
            self._hard.add(index)

    def _promote(self, index: int, route: Route) -> None:
        self._active = index
        self.settings = route.settings
        self.api_key = route.key
        self._notify(f"Now using {route.label}.", "info")

    def _notify(self, text: str, level: str) -> None:
        if self._notify_callback:
            try:
                self._notify_callback(text, level)
            except Exception:
                # Progress display must never break a model request.
                pass


def sanitize_label(value: Any) -> str:
    """Keep provider/model labels on one line and free of control or bidi text."""
    text = str(value)
    return "".join(
        ch
        for ch in text
        if ch not in "\r\n" and not unicodedata.category(ch).startswith("C")
    )


def _short(message: str, limit: int = 220) -> str:
    cleaned = " ".join(str(message).split())
    return cleaned if len(cleaned) <= limit else cleaned[: limit - 1] + "..."


def build_routing_provider(
    config: Config,
    settings: ProviderSettings,
    factory: Callable[[ProviderSettings, str | None], Provider],
    notify: Callable[[str, str], None] | None = None,
) -> Provider:
    """Wrap the primary provider with every usable configured fallback.

    The returned object is a plain provider when no fallback exists, which
    keeps single-provider behavior and reprs unchanged.
    """
    routing = config.routing_config()
    if routing.get("enabled") is False:
        return factory(settings, config.api_key(settings))

    routes: list[Route] = []
    listed = routing.get("providers")
    explicit = {config.canonical_provider_name(str(item)) for item in listed} if isinstance(listed, list) else set()

    def routes_for(
        route_settings: ProviderSettings,
        include_generic: bool,
        allow_keyless: bool = False,
    ) -> list[Route]:
        found: list[Route] = []
        keys = config.api_keys(route_settings, include_generic=include_generic)
        if keys:
            for label, key in keys:
                found.append(Route(route_settings, label, key))
        elif allow_keyless or route_settings.is_local or route_settings.api_key_env == "":
            # Local servers and endpoints that declare no credential may need
            # no key. Keep them rather than failing routing with a config error.
            found.append(Route(route_settings, "", None))
        return found

    primary = routes_for(settings, True, allow_keyless=settings.is_local)
    fallbacks: list[Route] = []
    order = config.routing_order(settings.name)
    for name in order:
        if name == settings.name:
            continue
        try:
            route_settings = config.provider(
                name=name,
                inherit_model=False,
                inherit_base=False,
                inherit_key=False,
            )
        except ConfigError:
            continue
        # Mixing native and prompted protocols inside one request is unsafe:
        # the system prompt and stream parser were chosen for the primary.
        # Providers grouped by protocol fail over only with their own kind.
        if route_settings.tool_protocol != settings.tool_protocol:
            continue
        fallbacks.extend(
            routes_for(route_settings, True, allow_keyless=route_settings.name in explicit)
        )

    if primary:
        routes = primary + fallbacks
    elif fallbacks and settings.api_key_env and not settings.is_local:
        # The active provider has no credential, so the first request is a
        # guaranteed 401. Start on a provider that can actually answer instead
        # of showing a misleading authentication failure. The banner already
        # reports that the preferred provider is missing its key.
        routes = fallbacks
    else:
        routes = primary + fallbacks

    if len(routes) <= 1:
        k = routes[0].key if routes else None
        return factory(routes[0].settings if routes else settings, k)

    try:
        max_attempts = int(routing.get("max_attempts", 8))
        cooldown = float(routing.get("cooldown", 120))
        auth_cooldown = float(routing.get("auth_cooldown", HARD_COOLDOWN))
    except (TypeError, ValueError):
        max_attempts, cooldown, auth_cooldown = 8, 120.0, HARD_COOLDOWN
    return RoutingProvider(
        routes,
        factory,
        notify=notify,
        cooldown=cooldown,
        auth_cooldown=auth_cooldown,
        max_attempts=max_attempts,
    )
