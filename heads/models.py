"""Enumerate selectable models across every configured provider.

``/models`` should answer "what can I run right now", so it queries each
provider independently instead of only the active one. One rejected key or
missing endpoint must not hide the others, so failures are collected per
provider and returned alongside the successful lists.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field, replace

from .config import Config, ConfigError, ProviderSettings
from .providers import build_provider
from .providers.base import ProviderError

PROBE_TIMEOUT = 8.0
PER_PROVIDER_LIMIT = 200

Choice = tuple[str, str]
Failure = tuple[str, str]

# Model families that exist on the same endpoint but cannot answer a chat
# request. Groq, for example, lists Whisper and PlayAI TTS next to its chat
# models. Showing those as selectable would only produce a 400 later.
NON_CHAT_MARKERS = (
    "whisper",
    "transcribe",
    "tts",
    "orpheus",
    "prompt-guard",
    "safeguard",
    "embed",
    "rerank",
    "moderation",
    "dall-e",
    "imagen",
    "stable-diffusion",
    "flux",
    "sora",
    "veo",
)


@dataclass
class ModelCatalog:
    """Everything one ``/models`` query learned."""

    choices: list[Choice] = field(default_factory=list)
    failures: list[Failure] = field(default_factory=list)
    skipped: list[Failure] = field(default_factory=list)


def is_chat_model(model: str) -> bool:
    lowered = model.lower()
    return not any(marker in lowered for marker in NON_CHAT_MARKERS)


def provider_names(config: Config, primary: str | None) -> list[str]:
    """Active provider first, then routing order, then anything configured."""
    names: list[str] = []

    def add(name: str) -> None:
        canonical = config.canonical_provider_name(name)
        if canonical and canonical not in names:
            names.append(canonical)

    if primary:
        add(primary)
    try:
        for name in config.routing_order(primary or ""):
            add(name)
    except ConfigError:
        # A malformed routing.providers list should not break model discovery.
        pass
    providers = config.raw.get("providers")
    if isinstance(providers, dict):
        for name in providers:
            add(str(name))
    return names


def collect_models(
    config: Config,
    primary: str | None = None,
    timeout: float = PROBE_TIMEOUT,
) -> ModelCatalog:
    """Query every provider that could serve a request right now."""
    names = provider_names(config, primary)
    routing = config.routing_config()
    listed = routing.get("providers") if isinstance(routing.get("providers"), list) else []
    listed_names = {config.canonical_provider_name(str(item)) for item in listed}
    targets: list[tuple[str, ProviderSettings, str | None]] = []
    catalog = ModelCatalog()

    for name in names:
        try:
            settings = config.provider(name=name, inherit_model=False, inherit_base=False, inherit_key=False)
        except ConfigError:
            continue
        # Do not fill the list with connection errors from local servers that
        # are not running. Query them only when they are active or explicitly
        # listed, matching how failover treats local endpoints.
        if settings.is_local and name != primary and name not in listed_names:
            continue
        key = config.api_key(settings)
        if settings.api_key_env and not key and not settings.is_local:
            # A cloud provider that declares a credential cannot list anything
            # useful without it. Say so instead of omitting it silently: the
            # user usually wants to know why one provider is missing.
            catalog.skipped.append((name, "no API key"))
            continue
        targets.append((name, settings, key))

    results: dict[str, tuple[bool, list[str] | str]] = {}
    if len(targets) == 1:
        name, settings, key = targets[0]
        results[name] = _fetch(settings, key, timeout)
    elif targets:
        with ThreadPoolExecutor(max_workers=min(4, len(targets))) as pool:
            futures = {
                pool.submit(_fetch, settings, key, timeout): name
                for name, settings, key in targets
            }
            for future in as_completed(futures):
                name = futures[future]
                try:
                    results[name] = future.result()
                except Exception as exc:  # one provider must not break the list
                    results[name] = (False, str(exc))

    for name in names:
        if name not in results:
            continue
        ok, value = results[name]
        if ok:
            models = value if isinstance(value, list) else []
            count = 0
            for model in models:
                if not is_chat_model(model):
                    continue
                if count >= PER_PROVIDER_LIMIT:
                    break
                catalog.choices.append((name, model))
                count += 1
        else:
            catalog.failures.append((name, str(value)))
    return catalog


def _fetch(settings: ProviderSettings, key: str | None, timeout: float) -> tuple[bool, list[str] | str]:
    settings = replace(settings, timeout=min(float(settings.timeout), timeout), max_retries=0)
    provider = build_provider(settings, key)
    try:
        return True, provider.list_models()
    except ProviderError as exc:
        message = " ".join(str(exc.message).split())
        return False, message[:200] if message else "request failed"
