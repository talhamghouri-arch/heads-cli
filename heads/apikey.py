"""Paste-a-key onboarding: identify the issuer, verify it, and save it.

Heads normally reads credentials from the environment. ``/api`` offers the
alternative path: paste a key once, let Heads work out which service issued it
from the key format, confirm it with a cheap request, and store it in the user
config. The key is never echoed, never passed through the line editor, and so
never lands in command history.
"""

from __future__ import annotations

import re
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import replace
from typing import Callable

from .config import Config, ConfigError
from .credentials import delete_secret, load_secret, save_secret
from .providers import build_provider
from .providers.base import ProviderError
from .util import ensure_parent, read_json, restrict_file, write_json

# Order used when the key format does not identify a service.
HOSTED_ORDER = (
    "openai",
    "anthropic",
    "grok",
    "openrouter",
    "groq",
    "google",
    "qwen",
    "glm",
    "deepseek",
    "mistral",
    "together",
    "fireworks",
    "perplexity",
    "cerebras",
    "nvidia",
    "moonshot",
    "deepinfra",
    "sambanova",
)

# Human-readable names used in /api, /remove, and the menu options.
PROVIDER_LABELS = {
    "openai": "OpenAI",
    "anthropic": "Anthropic",
    "grok": "Grok",
    "openrouter": "OpenRouter",
    "groq": "Groq",
    "google": "Google AI Studio",
    "qwen": "Qwen",
    "glm": "GLM",
    "deepseek": "DeepSeek",
    "mistral": "Mistral",
    "together": "Together AI",
    "fireworks": "Fireworks AI",
    "perplexity": "Perplexity",
    "cerebras": "Cerebras",
    "nvidia": "NVIDIA NIM",
    "moonshot": "Moonshot (Kimi)",
    "deepinfra": "DeepInfra",
    "sambanova": "SambaNova",
    "ollama": "Ollama",
    "lmstudio": "LM Studio",
    "llamacpp": "llama.cpp",
}

# Specific prefixes first: ``sk-or-`` and ``sk-ant-`` also start with ``sk-``.
KEY_PREFIXES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("anthropic", ("sk-ant-",)),
    ("openrouter", ("sk-or-v1-", "sk-or-")),
    ("groq", ("gsk_",)),
    ("grok", ("xai-",)),
    ("together", ("tgp_v1_",)),
    ("fireworks", ("fw_",)),
    ("perplexity", ("pplx-",)),
    ("cerebras", ("csk-",)),
    ("nvidia", ("nvapi-",)),
    # AI Studio now issues auth keys with the ``AQ.`` prefix; older keys use ``AIza``.
    ("google", ("AIza", "AQ.")),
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
        # OpenAI, DashScope, DeepSeek, and Moonshot issue bare ``sk-`` keys.
        # Never broadcast one secret to every issuer; ask the user to name it.
        return []
    if GLM_KEY_RE.match(value):
        return ["glm"]
    return []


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
        with ThreadPoolExecutor(max_workers=min(8, len(available))) as pool:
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
    if name in ("openrouter", "perplexity"):
        # ``/models`` on OpenRouter is public (and Perplexity's lists another
        # API's models), so a successful list would not prove the key works.
        # A one-token completion does.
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


def save_api_key(config: Config, name: str, key: str) -> str:
    """Save a credential in the OS store, or fall back to the user config file.

    Returns a printable location label. When the OS store accepts the key,
    the user config is updated to remove any old plaintext key for that
    provider while keeping all other settings.
    """
    value = key.strip()
    stored = save_secret(config.home, name, value)
    path = config.user_path
    if stored:
        if path.exists():
            try:
                data = read_json(path)
            except ValueError:
                data = {}
            providers = data.get("providers")
            if isinstance(providers, dict) and isinstance(providers.get(name), dict):
                providers[name].pop("api_key", None)
                write_json(path, data)
                restrict_file(path)
        config.invalidate_credentials(name)
        return stored
    data = read_json(path) if path.exists() else {}
    providers = data.get("providers")
    if not isinstance(providers, dict):
        providers = data["providers"] = {}
    entry = providers.get(name)
    if not isinstance(entry, dict):
        entry = providers[name] = {}
    entry["api_key"] = value
    ensure_parent(path)
    write_json(path, data)
    restrict_file(path)
    config.invalidate_credentials(name)
    return str(path)


def provider_label(name: str) -> str:
    """Return the display name used in menus and notices."""
    return PROVIDER_LABELS.get(name, name)


def _saved_user_keys(config: Config) -> set[str]:
    """Provider names with a literal key in the user config file."""
    path = config.user_path
    try:
        data = read_json(path) if path.exists() else {}
    except (OSError, ValueError):
        return set()
    providers = data.get("providers") if isinstance(data, dict) else None
    names: set[str] = set()
    if isinstance(providers, dict):
        for name, entry in providers.items():
            if not isinstance(entry, dict):
                continue
            if str(entry.get("api_key") or "").strip():
                names.add(str(name))
            keys = entry.get("api_keys")
            if isinstance(keys, list) and any(str(item).strip() for item in keys if item is not None):
                names.add(str(name))
    return names


def saved_key_providers(config: Config) -> list[str]:
    """Providers that have a key saved by Heads, in catalog order.

    Checks both the OS credential store and literal keys in the user config.
    Environment variables are not listed because Heads cannot remove them.
    """
    providers = config.raw.get("providers")
    if not isinstance(providers, dict):
        return []
    stored = _saved_user_keys(config)
    found: list[str] = []
    for name in providers:
        if not isinstance(name, str) or name in found:
            continue
        if load_secret(config.home, name) or name in stored:
            found.append(name)
    return found


def remove_api_key(config: Config, name: str) -> bool:
    """Delete a saved key from the OS store and the user config.

    Other provider settings such as model, base_url, and headers stay.
    Returns True when at least one saved key was removed.
    """
    removed = False
    if delete_secret(config.home, name):
        removed = True
    path = config.user_path
    if path.exists():
        try:
            data = read_json(path)
        except ValueError:
            data = {}
        if isinstance(data, dict):
            providers = data.get("providers")
            if isinstance(providers, dict) and isinstance(providers.get(name), dict):
                entry = providers[name]
                changed = False
                for key in ("api_key", "api_keys"):
                    if key in entry:
                        entry.pop(key, None)
                        changed = True
                if changed:
                    if not entry:
                        providers.pop(name, None)
                    ensure_parent(path)
                    write_json(path, data)
                    restrict_file(path)
                    removed = True
    entry = config.raw.get("providers")
    if isinstance(entry, dict) and isinstance(entry.get(name), dict):
        entry[name].pop("api_key", None)
        entry[name].pop("api_keys", None)
    config.invalidate_credentials(name)
    return removed


def remove_all_api_keys(config: Config) -> list[str]:
    """Remove every saved key and return the provider names that changed."""
    providers = config.raw.get("providers")
    names = list(providers) if isinstance(providers, dict) else []
    removed: list[str] = []
    for name in names:
        if remove_api_key(config, name):
            removed.append(name)
    return removed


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
