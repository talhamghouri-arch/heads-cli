"""Automatic provider and credential failover tests."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from heads.config import Config
from heads.providers import build_provider, build_routing_provider
from heads.providers.base import LLMResponse, Provider, ProviderError, Usage
from heads.providers.openai_compat import OpenAICompatibleProvider
from heads.providers.routing import Route, RoutingProvider
from tests.helpers import FakeOpenAIServer, make_settings, text_chunks


class FakeProvider(Provider):
    def __init__(self, settings, key, behavior):
        super().__init__(settings, key)
        self.behavior = behavior
        self.calls = 0

    def complete(self, messages, tools, system, on_text=None):
        self.calls += 1
        if isinstance(self.behavior, BaseException):
            raise self.behavior
        if callable(self.behavior):
            return self.behavior(on_text)
        return self.behavior


class RoutingTests(unittest.TestCase):
    def make_router(self, routes, behaviors, clock=None, **kwargs):
        seen: list[tuple[str, str | None]] = []
        providers: dict[tuple[str, str | None], FakeProvider] = {}

        def factory(settings, key):
            seen.append((settings.name, key))
            behavior = behaviors.get((settings.name, key), LLMResponse(content=f"ok-{settings.name}"))
            provider = FakeProvider(settings, key, behavior)
            providers[(settings.name, key)] = provider
            return provider

        router = RoutingProvider(
            routes,
            factory,
            clock=clock or (lambda: 0.0),
            cooldown=60,
            auth_cooldown=900,
            **kwargs,
        )
        return router, providers, seen

    def test_fails_over_on_auth_error_and_sticks(self):
        first = make_settings(name="first", model="m1")
        second = make_settings(name="second", model="m2")
        routes = [Route(first, "K1", "bad"), Route(second, "K2", "good")]
        notices: list[tuple[str, str]] = []
        router, providers, _ = self.make_router(
            routes,
            {
                ("first", "bad"): ProviderError("HTTP 401: invalid key", status=401),
                ("second", "good"): LLMResponse(content="from second"),
            },
            notify=lambda text, level: notices.append((text, level)),
        )

        response = router.complete([], [], "system")
        self.assertEqual(response.content, "from second")
        self.assertEqual(router.settings.name, "second")
        self.assertEqual(router.api_key, "good")
        self.assertTrue(any("Now using second" in text for text, _ in notices))

        response = router.complete([], [], "system")
        self.assertEqual(response.content, "from second")
        self.assertEqual(providers[("first", "bad")].calls, 1)
        self.assertEqual(providers[("second", "good")].calls, 2)

    def test_second_key_of_same_provider_takes_over(self):
        settings = make_settings(name="one", model="m")
        routes = [Route(settings, "K1", "bad"), Route(settings, "K2", "good")]
        router, providers, _ = self.make_router(
            routes,
            {
                ("one", "bad"): ProviderError("HTTP 403: forbidden", status=403),
            },
        )
        response = router.complete([], [], "system")
        self.assertEqual(response.content, "ok-one")
        self.assertEqual(providers[("one", "bad")].calls, 1)
        self.assertEqual(providers[("one", "good")].calls, 1)
        self.assertEqual(router.active_route.key, "good")
        self.assertTrue(any("cooling" in row and "credential rejected" in row for row in router.describe()))

    def test_no_failover_after_partial_output(self):
        first = make_settings(name="first")
        second = make_settings(name="second")

        def stream_then_fail(on_text):
            if on_text:
                on_text("partial answer")
            raise ProviderError("connection reset", retryable=True)

        chunks: list[str] = []
        router, providers, _ = self.make_router(
            [Route(first, "", "a"), Route(second, "", "b")],
            {("first", "a"): stream_then_fail},
        )
        with self.assertRaises(ProviderError) as raised:
            router.complete([], [], "system", chunks.append)
        self.assertIn("partial output", str(raised.exception))
        self.assertEqual(chunks, ["partial answer"])
        self.assertNotIn(("second", "b"), providers)

    def test_transient_failures_are_retried_on_the_next_turn(self):
        now = [0.0]
        first = make_settings(name="first")
        second = make_settings(name="second")
        mode = {"second": "fail"}

        def second_behavior(on_text):
            if mode["second"] == "fail":
                raise ProviderError("HTTP 500: outage", status=500, retryable=True)
            return LLMResponse(content="recovered")

        notices: list[tuple[str, str]] = []
        router, providers, _ = self.make_router(
            [Route(first, "", "a"), Route(second, "", "b")],
            {
                ("first", "a"): ProviderError("HTTP 401: invalid", status=401),
                ("second", "b"): second_behavior,
            },
            clock=lambda: now[0],
            notify=lambda text, level: notices.append((text, level)),
        )
        with self.assertRaises(ProviderError) as raised:
            router.complete([], [], "system")
        self.assertIn("every configured provider failed", str(raised.exception))

        # The transient cooldown was cleared, so the next user turn really
        # attempts the request instead of refusing until a timer expires.
        mode["second"] = "ok"
        now[0] = 1.0
        response = router.complete([], [], "system")
        self.assertEqual(response.content, "recovered")
        self.assertEqual(providers[("first", "a")].calls, 1)
        self.assertEqual(providers[("second", "b")].calls, 2)

    def test_hard_cooldown_prevents_pointless_retries(self):
        now = [0.0]
        first = make_settings(name="first")
        second = make_settings(name="second")
        router, providers, _ = self.make_router(
            [Route(first, "", "a"), Route(second, "", "b")],
            {
                ("first", "a"): ProviderError("HTTP 401: invalid", status=401),
                ("second", "b"): ProviderError("HTTP 403: forbidden", status=403),
            },
            clock=lambda: now[0],
        )
        for _ in range(2):
            with self.assertRaises(ProviderError):
                router.complete([], [], "system")
        self.assertEqual(providers[("first", "a")].calls, 1)
        self.assertEqual(providers[("second", "b")].calls, 1)

        now[0] = 1000.0
        with self.assertRaises(ProviderError):
            router.complete([], [], "system")
        self.assertEqual(providers[("first", "a")].calls, 2)

    def test_max_attempts_caps_the_cycle(self):
        routes = [
            Route(make_settings(name=f"p{i}"), "", f"k{i}")
            for i in range(4)
        ]
        router, providers, _ = self.make_router(
            routes,
            {("p0", "k0"): ProviderError("HTTP 500: down", status=500)},
            max_attempts=2,
        )
        response = router.complete([], [], "system")
        self.assertEqual(response.content, "ok-p1")
        self.assertNotIn(("p2", "k2"), providers)
        self.assertNotIn(("p3", "k3"), providers)

    def test_success_without_failover_keeps_quiet(self):
        settings = make_settings(name="only")
        notices: list[tuple[str, str]] = []
        router, _, _ = self.make_router(
            [Route(settings, "", "k")],
            {("only", "k"): LLMResponse(content="fine", usage=Usage(3, 4))},
            notify=lambda text, level: notices.append((text, level)),
        )
        response = router.complete([], [], "system")
        self.assertEqual(response.usage.output_tokens, 4)
        self.assertEqual(notices, [])

    def test_real_http_rejection_fails_over_to_second_endpoint(self):
        with FakeOpenAIServer([{"__status__": 401, "message": "invalid key"}]) as primary:
            with FakeOpenAIServer([text_chunks("from fallback")]) as fallback:
                routes = [
                    Route(
                        make_settings(name="primary", base_url=primary.base_url, max_retries=0),
                        "PRIMARY_KEY",
                        "bad",
                    ),
                    Route(
                        make_settings(name="fallback", base_url=fallback.base_url, max_retries=0),
                        "FALLBACK_KEY",
                        "good",
                    ),
                ]
                router = RoutingProvider(routes, build_provider, cooldown=60, auth_cooldown=900)
                response = router.complete([{"role": "user", "content": "hi"}], [], "sys")
        self.assertEqual(response.content, "from fallback")
        self.assertEqual(router.settings.name, "fallback")
        self.assertEqual(router.active_route.key, "good")


class BuildRoutingTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.cwd = self.root / "project"
        self.home = self.root / "home"
        self.cwd.mkdir()
        self.home.mkdir()
        self.env = patch.dict(os.environ, {"HEADS_HOME": str(self.home)}, clear=True)
        self.env.start()

    def tearDown(self):
        self.env.stop()
        self.tmp.cleanup()

    def test_auto_detects_second_provider(self):
        os.environ["OPENAI_API_KEY"] = "one"
        os.environ["ANTHROPIC_API_KEY"] = "two"
        config = Config.load(self.cwd)
        provider = build_routing_provider(config, config.provider("openai"), build_provider)
        self.assertIsInstance(provider, RoutingProvider)
        self.assertEqual([route.name for route in provider.routes], ["openai", "anthropic"])
        self.assertEqual(provider.active_route.key, "one")

    def test_single_credential_returns_plain_provider(self):
        os.environ["OPENAI_API_KEY"] = "only"
        config = Config.load(self.cwd)
        provider = build_routing_provider(config, config.provider("openai"), build_provider)
        self.assertIsInstance(provider, OpenAICompatibleProvider)

    def test_mixed_tool_protocols_do_not_route_together(self):
        os.environ["OPENAI_API_KEY"] = "one"
        self.home.joinpath("config.json").write_text(
            json.dumps({"routing": {"providers": ["ollama"]}}), encoding="utf-8"
        )
        config = Config.load(self.cwd)
        provider = build_routing_provider(config, config.provider("openai"), build_provider)
        self.assertNotIsInstance(provider, RoutingProvider)


if __name__ == "__main__":
    unittest.main()
