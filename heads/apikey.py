"""Paste-a-key onboarding: identify the issuer, verify it, and save it.

Heads normally reads credentials from the environment. ``/api`` offers the
alternative path: paste a key once, let Heads work out which service issued it
from the key format, confirm it with a cheap request, and store it in the user
config. The key is never echoed, never passed through the line editor, and so
never lands in command history.
"""

from __future__ import annotations

import os
import re
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import replace
from pathlib import Path
from typing import Callable

from .config import Config, ConfigError
from .providers import build_provider
from .providers.base import ProviderError
from .util import ensure_parent, read_json, write_json

# Order used when the key format does not identify a service.
HOSTED_ORDER = ("openai", "anthropic", "grok", "openrouter", "groq", "google", "qwen", "glm")

# Specific prefixes first: ``sk-or-`` and ``sk-ant-`` also start with ``sk-``.
KEY_PREFIXES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("anthropic", ("sk-ant-",)),
    ("openrouter", ("sk-or-v1-", "sk-or-")),
    ("groq", ("gsk_",)),
    ("grok", ("xai-",)),
    ("google", ("AIza",)),
    ("openai", ("sk-proj-", "sk-svcacct-", "sk-admin-")),
)

# Z.AI / Zhipu keys look like ``<id>.<secret>`` with no alphabetic prefix.
GLM_KEY_RE = re.compile(r"^[0-9a-fA-F]{16,}\.[A-Za-z0-9]{8,}$")


def candidate_providers(key: str) -> list[str]:
    """Providers that could have issued ``key``, best guess first."""
    value = key.strip()
    for name, prefixes in KEY_PREFIXES:
        if value.startswith(prefixes):
            return [name]
    if value.startswith("sk-"):
        # OpenAI and DashScope both issue bare ``sk-`` keys. There is no
        # reliable way to tell them apart offline, so verify both.
        return ["openai", "qwen"]
    if GLM_KEY_RE.match(value):
        return ["glm"]
    return list(HOSTED_ORDER)


Probe = Callable[[Config, str, str, float], "tuple[bool, str]"]


def detect_provider(
    config: Config,
    key: str,
    preferred: str | None = None,
    names: list[str] | None = None,
    timeout: float = 12.0,
    probe: Probe | None = None,
) -> tuple[str | None, list[tuple[str, bool, str]]]:
    """Return the first provider that accepts ``key`` and per-provider results.

    Probes run in parallel because an unknown key may need all endpoints. The
    result order follows the candidate order, not completion order.
    """
    probe = probe or probe_provider
    if preferred:
        names = [preferred]
    elif names is None:
        names = candidate_providers(key)
    available = _usable(config, names)
    if not available:
        return None, []

    results: dict[str, tuple[bool, str]] = {}
    if len(available) == 1:
        results[available[0]] = probe(config, available[0], key, timeout)
    else:
        with ThreadPoolExecutor(max_workers=min(4, len(available))) as pool:
            futures = {pool.submit(probe, config, name, key, timeout): name for name in available}
            for future in as_completed(futures):
                name = futures[future]
                try:
                    results[name] = future.result()
                except Exception as exc:  # one broken probe must not hide the rest
                    results[name] = (False, str(exc))

    attempts = [(name, *results[name]) for name in available]
    for name, ok, _ in attempts:
        if ok:
            return name, attempts
    return None, attempts


def probe_provider(config: Config, name: str, key: str, timeout: float = 12.0) -> tuple[bool, str]:
    """Check one provider without spending meaningful tokens."""
    settings = config.provider(name=name, inherit_model=False, inherit_base=False, inherit_key=False)
    settings = replace(settings, timeout=timeout, max_retries=0, max_tokens=1)
    provider = build_provider(settings, key)
    if name == "openrouter":
        # ``/models`` on OpenRouter is public, so a successful list would say
        # nothing about the key. A one-token completion does.
        try:
            provider.complete([{"role": "user", "content": "Say OK"}], [], "Reply with OK.")
        except ProviderError as exc:
            return False, _short_error(exc)
        return True, "accepted"
    try:
        models = provider.list_models()
    except ProviderError as exc:
        return False, _short_error(exc)
    return True, f"{len(models)} models" if models else "accepted"


def save_api_key(config: Config, name: str, key: str) -> Path:
    """Merge a credential into the user config and keep it owner-readable only."""
    path = config.user_path
    data = read_json(path) if path.exists() else {}
    providers = data.get("providers")
    if not isinstance(providers, dict):
        providers = data["providers"] = {}
    entry = providers.get(name)
    if not isinstance(entry, dict):
        entry = providers[name] = {}
    entry["api_key"] = key.strip()
    ensure_parent(path)
    write_json(path, data)
    if os.name != "nt":
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
    return path


def _usable(config: Config, names: list[str]) -> list[str]:
    usable: list[str] = []
    for name in names:
        try:
            settings = config.provider(name=name, inherit_model=False, inherit_base=False, inherit_key=False)
        except ConfigError:
            continue
        # Local servers such as Ollama need no credential. A local endpoint
        # that does declare a key env (a gateway, a proxy) is still worth
        # probing, which is why this checks the env rather than is_local alone.
        if settings.is_local and not settings.api_key_env:
            continue
        if settings.name not in usable:
            usable.append(settings.name)
    return usable


def _short_error(exc: ProviderError) -> str:
    text = " ".join(str(exc.message).split())
    return text[:160] if text else f"HTTP {exc.status}" if exc.status else "rejected"
