"""Layered configuration and provider resolution.

Precedence (low to high): built-in defaults, user config, nearest project
config, explicit --config file, environment variables, CLI arguments.
"""

from __future__ import annotations

import copy
import difflib
import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from .util import find_project_root, read_json

VALID_MODES = ("ask", "edits", "auto", "plan", "readonly")
VALID_PROTOCOLS = ("native", "prompted")

# Provider names people commonly type, mapped to the built-in entries. A
# user-defined provider with the literal alias name always wins.
PROVIDER_ALIASES = {
    "claude": "anthropic",
    "xai": "grok",
    "x-ai": "grok",
    "open-router": "openrouter",
    "gemini": "google",
    "google-ai-studio": "google",
    "googleaistudio": "google",
    "dashscope": "qwen",
    "alibaba": "qwen",
    "zai": "glm",
    "z-ai": "glm",
    "z.ai": "glm",
    "zhipu": "glm",
    "lm-studio": "lmstudio",
    "lm_studio": "lmstudio",
    "deep-seek": "deepseek",
    "mistralai": "mistral",
    "mistral-ai": "mistral",
    "together-ai": "together",
    "togetherai": "together",
    "together_ai": "together",
    "fireworks-ai": "fireworks",
    "fireworks_ai": "fireworks",
    "pplx": "perplexity",
    "nvidia-nim": "nvidia",
    "nvidia_nim": "nvidia",
    "nim": "nvidia",
    "kimi": "moonshot",
    "moonshot-ai": "moonshot",
    "moonshotai": "moonshot",
    "deep-infra": "deepinfra",
    "samba-nova": "sambanova",
}

DEFAULT_MODELS = {
    "openai": "gpt-4o-mini",
    "anthropic": "claude-sonnet-4-5",
    "grok": "grok-4",
    "openrouter": "openai/gpt-4o-mini",
    "groq": "openai/gpt-oss-120b",
    "google": "gemini-2.5-flash",
    "qwen": "qwen3-coder-plus",
    "glm": "glm-4.6",
    "deepseek": "deepseek-chat",
    "mistral": "mistral-small-latest",
    "together": "meta-llama/Llama-3.3-70B-Instruct-Turbo",
    "fireworks": "accounts/fireworks/models/llama-v3p3-70b-instruct",
    "perplexity": "sonar",
    "cerebras": "gpt-oss-120b",
    "nvidia": "meta/llama-3.3-70b-instruct",
    "moonshot": "kimi-k2-0711-preview",
    "deepinfra": "meta-llama/Llama-3.3-70B-Instruct",
    "sambanova": "Meta-Llama-3.3-70B-Instruct",
    "ollama": "qwen2.5-coder:7b",
    "lmstudio": "local-model",
    "llamacpp": "local-model",
}


class ConfigError(Exception):
    pass


# Keys accepted in configuration files. Unknown keys produce a warning with a
# close-match suggestion so typos do not fail silently.
PROVIDER_ENTRY_KEYS = (
    "type",
    "base_url",
    "model",
    "api_key",
    "api_key_env",
    "api_key_envs",
    "api_keys",
    "tool_protocol",
    "headers",
    "timeout",
    "max_retries",
    "context_window",
    "max_tokens",
    "max_tokens_field",
    "temperature",
    "stream_usage",
    "prompt_cache",
)
SECTION_KEYS: dict[str, tuple[str, ...]] = {
    "routing": ("enabled", "providers", "cooldown", "auth_cooldown", "max_attempts"),
    "permissions": ("allow", "deny", "rules", "extra_paths", "protected"),
    "shell": (
        "timeout",
        "max_output",
        "env_deny",
        "sandbox",
        "sandbox_image",
        "sandbox_network",
        "sandbox_hide_home",
    ),
    "web": ("enabled", "fetch", "search", "timeout", "max_bytes", "max_chars", "allow_local", "allow_domains"),
    "hooks": ("session_start", "pre_tool", "post_tool"),
    "mcp": ("servers", "timeout"),
    "agent": (
        "max_turns",
        "compact_at",
        "keep_recent_turns",
        "subagent_turns",
        "max_tool_output",
        "parallel_tools",
        "tool_concurrency",
        "max_cost",
        "max_total_tokens",
    ),
    "ui": ("color", "spinner", "show_usage", "banner", "logo", "mouse", "redraw"),
}
def _suggest(key: str, known: tuple[str, ...] | frozenset[str]) -> str:
    matches = difflib.get_close_matches(str(key), sorted(known), n=1, cutoff=0.6)
    return f" (did you mean {matches[0]!r}?)" if matches else ""


def _config_warnings(data: dict[str, Any], source: str) -> list[str]:
    """Return non-fatal warnings for unknown keys and likely typos in one layer."""
    warnings: list[str] = []
    if not isinstance(data, dict):
        return warnings
    for key, value in data.items():
        if key not in TOP_LEVEL_KEYS:
            warnings.append(f"{source}: unknown key {key!r}{_suggest(key, TOP_LEVEL_KEYS)}")
            continue
        if key in SECTION_KEYS and isinstance(value, dict):
            known = SECTION_KEYS[key]
            for child, child_value in value.items():
                if child not in known:
                    full = f"{key}.{child}"
                    warnings.append(f"{source}: unknown key {full!r}{_suggest(child, known)}")
                elif key == "permissions" and child == "rules" and isinstance(child_value, dict):
                    for rule_key in child_value:
                        if rule_key not in ("allow", "deny"):
                            warnings.append(
                                f"{source}: unknown key 'permissions.rules.{rule_key}'"
                                f"{_suggest(str(rule_key), ('allow', 'deny'))}"
                            )
        elif key == "providers" and isinstance(value, dict):
            for provider_name, entry in value.items():
                if not isinstance(entry, dict):
                    continue
                for child in entry:
                    if child not in PROVIDER_ENTRY_KEYS:
                        full = f"providers.{provider_name}.{child}"
                        warnings.append(
                            f"{source}: unknown key {full!r}{_suggest(str(child), PROVIDER_ENTRY_KEYS)}"
                        )
    return warnings


DEFAULTS: dict[str, Any] = {
    "provider": "openai",
    "model": None,
    "base_url": None,
    "api_key_env": None,
    "api_key": None,
    "mode": "ask",
    "tool_protocol": "native",
    "max_tokens": 8192,
    "temperature": 0.1,
    "context_window": 128000,
    "timeout": 300,
    "max_retries": 3,
    "headers": {},
    "providers": {
        # Provider entries deliberately omit `model`: DEFAULT_MODELS above is
        # used unless the entry or the top-level model overrides it.
        "openai": {
            "type": "openai",
            "base_url": "https://api.openai.com/v1",
            "api_key_env": "OPENAI_API_KEY",
            "api_key_envs": ["OPENAI_API_KEY"],
            "tool_protocol": "native",
        },
        "anthropic": {
            "type": "anthropic",
            "base_url": "https://api.anthropic.com",
            "api_key_env": "ANTHROPIC_API_KEY",
            "api_key_envs": ["ANTHROPIC_API_KEY"],
            "tool_protocol": "native",
        },
        "grok": {
            "type": "openai",
            "base_url": "https://api.x.ai/v1",
            "api_key_env": "XAI_API_KEY",
            "api_key_envs": ["XAI_API_KEY", "GROK_API_KEY"],
            "tool_protocol": "native",
        },
        "openrouter": {
            "type": "openai",
            "base_url": "https://openrouter.ai/api/v1",
            "api_key_env": "OPENROUTER_API_KEY",
            "api_key_envs": ["OPENROUTER_API_KEY"],
            "tool_protocol": "native",
        },
        "groq": {
            "type": "openai",
            "base_url": "https://api.groq.com/openai/v1",
            "api_key_env": "GROQ_API_KEY",
            "api_key_envs": ["GROQ_API_KEY"],
            "tool_protocol": "native",
        },
        "google": {
            "type": "openai",
            "base_url": "https://generativelanguage.googleapis.com/v1beta/openai",
            "api_key_env": "GEMINI_API_KEY",
            "api_key_envs": ["GEMINI_API_KEY", "GOOGLE_API_KEY"],
            "tool_protocol": "native",
        },
        "qwen": {
            "type": "openai",
            "base_url": "https://dashscope-intl.aliyuncs.com/compatible-mode/v1",
            "api_key_env": "DASHSCOPE_API_KEY",
            "api_key_envs": ["DASHSCOPE_API_KEY", "QWEN_API_KEY"],
            "tool_protocol": "native",
        },
        "glm": {
            "type": "openai",
            "base_url": "https://api.z.ai/api/paas/v4",
            "api_key_env": "ZAI_API_KEY",
            "api_key_envs": ["ZAI_API_KEY", "ZHIPU_API_KEY", "GLM_API_KEY"],
            "tool_protocol": "native",
        },
        "deepseek": {
            "type": "openai",
            "base_url": "https://api.deepseek.com/v1",
            "api_key_env": "DEEPSEEK_API_KEY",
            "api_key_envs": ["DEEPSEEK_API_KEY"],
            "tool_protocol": "native",
        },
        "mistral": {
            "type": "openai",
            "base_url": "https://api.mistral.ai/v1",
            "api_key_env": "MISTRAL_API_KEY",
            "api_key_envs": ["MISTRAL_API_KEY"],
            "tool_protocol": "native",
        },
        "together": {
            "type": "openai",
            "base_url": "https://api.together.xyz/v1",
            "api_key_env": "TOGETHER_API_KEY",
            "api_key_envs": ["TOGETHER_API_KEY", "TOGETHER_AI_API_KEY"],
            "tool_protocol": "native",
        },
        "fireworks": {
            "type": "openai",
            "base_url": "https://api.fireworks.ai/inference/v1",
            "api_key_env": "FIREWORKS_API_KEY",
            "api_key_envs": ["FIREWORKS_API_KEY", "FIREWORKS_AI_API_KEY"],
            "tool_protocol": "native",
        },
        "perplexity": {
            "type": "openai",
            "base_url": "https://api.perplexity.ai/chat/completions",
            "api_key_env": "PERPLEXITY_API_KEY",
            "api_key_envs": ["PERPLEXITY_API_KEY", "PERPLEXITYAI_API_KEY"],
            "tool_protocol": "native",
        },
        "cerebras": {
            "type": "openai",
            "base_url": "https://api.cerebras.ai/v1",
            "api_key_env": "CEREBRAS_API_KEY",
            "api_key_envs": ["CEREBRAS_API_KEY"],
            "tool_protocol": "native",
        },
        "nvidia": {
            "type": "openai",
            "base_url": "https://integrate.api.nvidia.com/v1",
            "api_key_env": "NVIDIA_API_KEY",
            "api_key_envs": ["NVIDIA_API_KEY", "NVIDIA_NIM_API_KEY"],
            "tool_protocol": "native",
        },
        "moonshot": {
            "type": "openai",
            "base_url": "https://api.moonshot.ai/v1",
            "api_key_env": "MOONSHOT_API_KEY",
            "api_key_envs": ["MOONSHOT_API_KEY", "KIMI_API_KEY"],
            "tool_protocol": "native",
        },
        "deepinfra": {
            "type": "openai",
            "base_url": "https://api.deepinfra.com/v1/openai",
            "api_key_env": "DEEPINFRA_API_KEY",
            "api_key_envs": ["DEEPINFRA_API_KEY", "DEEPINFRA_TOKEN"],
            "tool_protocol": "native",
        },
        "sambanova": {
            "type": "openai",
            "base_url": "https://api.sambanova.ai/v1",
            "api_key_env": "SAMBANOVA_API_KEY",
            "api_key_envs": ["SAMBANOVA_API_KEY"],
            "tool_protocol": "native",
        },
        "ollama": {
            "type": "openai",
            "base_url": "http://127.0.0.1:11434/v1",
            "api_key_env": "",
            "api_key_envs": [],
            "tool_protocol": "prompted",
        },
        "lmstudio": {
            "type": "openai",
            "base_url": "http://127.0.0.1:1234/v1",
            "api_key_env": "",
            "api_key_envs": [],
            "tool_protocol": "prompted",
        },
        "llamacpp": {
            "type": "openai",
            "base_url": "http://127.0.0.1:8080/v1",
            "api_key_env": "",
            "api_key_envs": [],
            "tool_protocol": "prompted",
        },
    },
    "routing": {
        "enabled": True,
        "providers": [],
        "cooldown": 120,
        "auth_cooldown": 900,
        "max_attempts": 8,
    },
    "permissions": {
        "allow": [],
        "deny": [],
        "rules": {
            # Pattern rules in the familiar Tool(specifier) form. Shell rules
            # match a command prefix; file rules match a path glob.
            "allow": [],
            "deny": [],
        },
        "extra_paths": [],
        "protected": [".git", ".heads"],
    },
    "shell": {
        "timeout": 120,
        "max_output": 12000,
        # Optional OS-level confinement: off (default), bwrap (Linux),
        # sandbox-exec (macOS), or docker (any OS with Docker).
        "sandbox": "off",
        "sandbox_image": "debian:stable-slim",
        "sandbox_network": False,
        # bwrap only: mount an empty tmpfs over the home directories so a
        # sandboxed command cannot read saved keys, tokens, or shell history.
        "sandbox_hide_home": False,
        "env_deny": [
            "*_API_KEY",
            "*_TOKEN",
            "*_SECRET",
            "*PASSWORD*",
            "*_PASS",
            "*_PASS_*",
            "*_CREDENTIAL*",
            "*_PRIVATE_KEY*",
            "AWS_ACCESS_KEY_ID",
            "AWS_SECRET_ACCESS_KEY",
            "HEADS_API_KEY",
            "PGPASSWORD",
            "MYSQL_PWD",
            "DATABASE_URL",
        ],
    },
    "web": {
        "enabled": True,
        "fetch": True,
        "search": True,
        "timeout": 20,
        "max_bytes": 2_000_000,
        "max_chars": 15_000,
        # Allow fetching loopback/private addresses. Off by default so a
        # prompt-injected page cannot turn web_fetch into an SSRF probe.
        "allow_local": False,
        # Optional egress allowlist. An empty list means any public host. When
        # set, web_fetch may contact only these domains and their subdomains.
        "allow_domains": [],
    },
    "hooks": {
        # Each entry is a shell command string, or {"command": ..., "tools": [...]}.
        "session_start": [],
        "pre_tool": [],
        "post_tool": [],
    },
    "mcp": {
        # {"name": {"command": "...", "args": [...], "env": {...}, "cwd": "..."}}
        "servers": {},
        "timeout": 30,
    },
    "prompt_cache": True,
    "agent": {
        "max_turns": 120,
        "compact_at": 0.75,
        "keep_recent_turns": 1,
        "subagent_turns": 16,
        "max_tool_output": 12000,
        "parallel_tools": True,
        "tool_concurrency": 4,
        # Optional per-session safety limits. max_cost is USD and needs a
        # matching prices entry; max_total_tokens counts input + output.
        "max_cost": None,
        "max_total_tokens": None,
    },
    "ui": {
        "color": True,
        "spinner": True,
        "show_usage": True,
        "banner": True,
        "logo": True,
        "mouse": True,
        "redraw": "auto",
    },
    "prices": {},
}


TOP_LEVEL_KEYS = frozenset(DEFAULTS) | {
    "api_keys",
    "api_key_envs",
    "max_tokens_field",
    "stream_usage",
}


def _merge(base: dict, overlay: dict) -> dict:
    """Recursive dict merge; lists and scalars replace wholesale."""
    result = copy.deepcopy(base)
    for key, value in overlay.items():
        if isinstance(value, dict) and isinstance(result.get(key), dict):
            result[key] = _merge(result[key], value)
        else:
            result[key] = copy.deepcopy(value)
    return result


def _list_union(first: Any, second: Any) -> list[Any]:
    merged: list[Any] = []
    for item in [*(first or []), *(second or [])]:
        if item not in merged:
            merged.append(item)
    return merged


def _safe_project_layer(layer: dict[str, Any], current: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
    """Return only the restrictive part of an untrusted project config.

    A repository must not be able to raise its own permissions, add outside
    paths, redirect API traffic, disable the sandbox, or enable executable
    hooks and MCP servers. It may still add deny rules, protected paths, and
    extra environment names to hide.
    """
    safe: dict[str, Any] = {}
    skipped: list[str] = []
    for key, value in layer.items():
        if key == "permissions" and isinstance(value, dict):
            permissions: dict[str, Any] = {}
            if isinstance(value.get("deny"), list):
                permissions["deny"] = list(value["deny"])
            rules = value.get("rules")
            if isinstance(rules, dict) and isinstance(rules.get("deny"), list):
                permissions["rules"] = {"deny": list(rules["deny"])}
            if isinstance(value.get("protected"), list):
                permissions["protected"] = list(value["protected"])
            if permissions:
                safe["permissions"] = permissions
            skipped.extend(
                f"permissions.{name}"
                for name in sorted(set(value) - {"deny", "rules", "protected"})
            )
            if isinstance(rules, dict):
                skipped.extend(
                    f"permissions.rules.{name}"
                    for name in sorted(set(rules) - {"deny"})
                )
        elif key == "shell" and isinstance(value, dict):
            if isinstance(value.get("env_deny"), list):
                safe["shell"] = {"env_deny": list(value["env_deny"])}
            skipped.extend(
                f"shell.{name}" for name in sorted(set(value) - {"env_deny"})
            )
        elif key == "web" and isinstance(value, dict):
            web = {name: False for name in ("enabled", "fetch", "search") if value.get(name) is False}
            if value.get("allow_local") is True:
                skipped.append("web.allow_local")
            skipped.extend(
                f"web.{name}"
                for name in sorted(set(value) - {"enabled", "fetch", "search", "allow_local"})
            )
            if web:
                safe["web"] = web
        else:
            skipped.append(str(key))

    # Lists in an untrusted layer are additive only. It cannot remove a user's
    # deny rule or unprotect a directory by supplying a shorter list.
    base_permissions = current.get("permissions") if isinstance(current.get("permissions"), dict) else {}
    if "permissions" in safe:
        permissions = safe["permissions"]
        if "deny" in permissions:
            permissions["deny"] = _list_union(base_permissions.get("deny"), permissions["deny"])
        if "rules" in permissions:
            base_rules = base_permissions.get("rules") if isinstance(base_permissions.get("rules"), dict) else {}
            permissions["rules"]["deny"] = _list_union(
                base_rules.get("deny"), permissions["rules"]["deny"]
            )
        if "protected" in permissions:
            permissions["protected"] = _list_union(
                base_permissions.get("protected"), permissions["protected"]
            )
    if "shell" in safe:
        base_shell = current.get("shell") if isinstance(current.get("shell"), dict) else {}
        safe["shell"]["env_deny"] = _list_union(
            base_shell.get("env_deny"), safe["shell"]["env_deny"]
        )
    return safe, sorted(set(skipped))


def _deep_get(raw: dict, path: tuple[str, ...], default: Any = None) -> Any:
    value: Any = raw
    for key in path:
        if not isinstance(value, dict) or key not in value:
            return default
        value = value[key]
    return value


@dataclass
class ProviderSettings:
    name: str
    kind: str
    base_url: str
    model: str
    api_key_env: str | None
    api_key: str | None
    headers: dict[str, str] = field(default_factory=dict)
    timeout: float = 300.0
    max_retries: int = 3
    context_window: int = 128000
    max_tokens: int = 8192
    temperature: float | None = 0.1
    max_tokens_field: str = "max_tokens"
    stream_usage: bool = True
    tool_protocol: str = "native"
    prompt_cache: bool = True

    @property
    def is_local(self) -> bool:
        try:
            host = (urlparse(self.base_url).hostname or "").lower()
        except ValueError:
            return False
        return host in ("127.0.0.1", "localhost", "0.0.0.0", "::1") or host.endswith(".localhost")


@dataclass
class Config:
    raw: dict[str, Any]
    cwd: Path
    home: Path
    user_path: Path
    project_root: Path
    project_path: Path | None = None
    explicit_path: Path | None = None
    loaded_files: list[str] = field(default_factory=list)
    mode: str = "ask"
    warnings: list[str] = field(default_factory=list)
    project_trusted: bool = False
    _mcp_manager: Any = field(default=None, init=False, repr=False, compare=False)
    _stored_keys: dict[str, str | None] = field(default_factory=dict, init=False, repr=False, compare=False)

    def invalidate_credentials(self, name: str | None = None) -> None:
        if name is None:
            self._stored_keys.clear()
        else:
            self._stored_keys.pop(name, None)

    def _stored_key(self, name: str) -> str | None:
        if name not in self._stored_keys:
            from .credentials import load_secret

            self._stored_keys[name] = load_secret(self.home, name)
        return self._stored_keys[name]

    @classmethod
    def load(
        cls,
        cwd: Path | None = None,
        config_path: Path | None = None,
        overrides: dict[str, Any] | None = None,
        trust_project: bool = False,
    ) -> "Config":
        cwd = (cwd or Path.cwd()).resolve()
        home_env = os.environ.get("HEADS_HOME")
        home = Path(home_env).expanduser().resolve() if home_env else (Path.home() / ".heads").resolve()
        user_path = home / "config.json"
        project_root = find_project_root(cwd)
        project_path: Path | None = None
        probe_dir = cwd
        while True:
            # Prefer the nearest .heads/config.json, but do not walk past the project root.
            probe = probe_dir / ".heads" / "config.json"
            if probe.exists():
                project_path = probe
                break
            if probe_dir == project_root or probe_dir.parent == probe_dir:
                break
            probe_dir = probe_dir.parent

        raw = copy.deepcopy(DEFAULTS)
        loaded: list[str] = []
        warnings: list[str] = []
        for path in (user_path, project_path):
            if path and path.exists():
                try:
                    layer = read_json(path)
                    warnings.extend(_config_warnings(layer, str(path)))
                    if path == project_path and not trust_project:
                        layer, skipped = _safe_project_layer(layer, raw)
                        if skipped:
                            warnings.append(
                                f"{path}: untrusted project config skipped {', '.join(skipped)}; "
                                "run with --trust-project to enable"
                            )
                    raw = _merge(raw, layer)
                    loaded.append(str(path))
                except ValueError as exc:
                    raise ConfigError(str(exc)) from exc
        if config_path:
            explicit = config_path.expanduser().resolve()
            if not explicit.exists():
                raise ConfigError(f"config file not found: {explicit}")
            try:
                layer = read_json(explicit)
                warnings.extend(_config_warnings(layer, str(explicit)))
                raw = _merge(raw, layer)
                loaded.append(str(explicit))
            except ValueError as exc:
                raise ConfigError(str(exc)) from exc
        if overrides:
            raw = _merge(raw, {k: v for k, v in overrides.items() if v is not None})

        # Environment wins over files for the handful of settings people script.
        env_map = {
            "provider": "HEADS_PROVIDER",
            "model": "HEADS_MODEL",
            "base_url": "HEADS_BASE_URL",
            "mode": "HEADS_MODE",
            "tool_protocol": "HEADS_TOOL_PROTOCOL",
        }
        for key, env_name in env_map.items():
            value = os.environ.get(env_name)
            if value:
                raw[key] = value

        mode = str(raw.get("mode", "ask")).lower()
        if mode not in VALID_MODES:
            raise ConfigError(f"invalid mode {mode!r}; choose one of {', '.join(VALID_MODES)}")
        protocol = str(raw.get("tool_protocol", "native")).lower()
        if protocol not in VALID_PROTOCOLS:
            raise ConfigError(f"invalid tool_protocol {protocol!r}; choose native or prompted")
        if not isinstance(raw.get("providers"), dict):
            raise ConfigError("providers must be an object")
        routing = raw.get("routing", {})
        if not isinstance(routing, dict):
            raise ConfigError("routing must be an object")
        listed = routing.get("providers", [])
        if listed is not None and not isinstance(listed, list):
            raise ConfigError("routing.providers must be an array of provider names")
        try:
            if float(routing.get("cooldown", 120)) < 0:
                raise ValueError
            if float(routing.get("auth_cooldown", 900)) < 0:
                raise ValueError
            if int(routing.get("max_attempts", 8)) < 1:
                raise ValueError
        except (TypeError, ValueError):
            raise ConfigError(
                "routing.cooldown and routing.auth_cooldown must be >= 0; routing.max_attempts must be >= 1"
            ) from None

        for key in ("permissions", "web", "hooks", "mcp", "shell", "agent", "ui", "routing"):
            section = raw.get(key)
            if section is not None and not isinstance(section, dict):
                raise ConfigError(f"{key} must be an object")
        sandbox = str((raw.get("shell") or {}).get("sandbox") or "off").lower()
        if sandbox not in ("off", "bwrap", "sandbox-exec", "docker"):
            raise ConfigError("shell.sandbox must be off, bwrap, sandbox-exec, or docker")
        if sandbox == "docker" and not str((raw.get("shell") or {}).get("sandbox_image") or "").strip():
            raise ConfigError("shell.sandbox_image must not be empty when shell.sandbox is docker")
        agent_settings = raw.get("agent") or {}
        for key in ("max_cost", "max_total_tokens"):
            value = agent_settings.get(key)
            if value is None or value == "":
                continue
            try:
                number = float(value)
            except (TypeError, ValueError):
                raise ConfigError(f"agent.{key} must be a number or null") from None
            if number < 0:
                raise ConfigError(f"agent.{key} must be >= 0")
            if key == "max_total_tokens" and not float(number).is_integer():
                raise ConfigError("agent.max_total_tokens must be a whole number")
        concurrency = agent_settings.get("tool_concurrency", 4)
        try:
            if int(concurrency) < 1:
                raise ValueError
        except (TypeError, ValueError):
            raise ConfigError("agent.tool_concurrency must be an integer >= 1") from None
        rules = (raw.get("permissions") or {}).get("rules")
        if rules is not None and not isinstance(rules, dict):
            raise ConfigError("permissions.rules must be an object with allow/deny arrays")
        if isinstance(rules, dict):
            for name in ("allow", "deny"):
                value = rules.get(name)
                if value is not None and not isinstance(value, list):
                    raise ConfigError(f"permissions.rules.{name} must be an array of rule strings")
        servers = (raw.get("mcp") or {}).get("servers")
        if servers is not None and not isinstance(servers, dict):
            raise ConfigError("mcp.servers must be an object of server definitions")
        domains = (raw.get("web") or {}).get("allow_domains")
        if domains is not None and not isinstance(domains, list):
            raise ConfigError("web.allow_domains must be an array of domain names")

        return cls(
            raw=raw,
            # Resolve once so tools, permissions, and saved sessions compare
            # the same paths on systems where a temp folder is a symlink
            # (macOS /var -> /private/var).
            cwd=cwd.resolve(),
            home=home,
            user_path=user_path,
            project_root=project_root,
            project_path=project_path if project_path and project_path.exists() else None,
            explicit_path=config_path.expanduser().resolve() if config_path else None,
            loaded_files=loaded,
            mode=mode,
            warnings=warnings,
            project_trusted=bool(trust_project),
        )

    @property
    def data_dir(self) -> Path:
        return self.cwd / ".heads"

    @property
    def agent(self) -> dict[str, Any]:
        return self.raw.get("agent", {})

    @property
    def shell(self) -> dict[str, Any]:
        return self.raw.get("shell", {})

    @property
    def ui(self) -> dict[str, Any]:
        return self.raw.get("ui", {})

    @property
    def permissions(self) -> dict[str, Any]:
        return self.raw.get("permissions", {})

    @property
    def web(self) -> dict[str, Any]:
        return self.raw.get("web", {})

    @property
    def hooks(self) -> dict[str, Any]:
        return self.raw.get("hooks", {})

    @property
    def mcp(self) -> dict[str, Any]:
        return self.raw.get("mcp", {})

    def mcp_tools(self) -> list[Any]:
        """Start configured MCP servers once and return their tools."""
        if not isinstance(self.mcp.get("servers"), dict) or not self.mcp.get("servers"):
            return []
        if self._mcp_manager is None:
            from .mcp import MCPManager

            self._mcp_manager = MCPManager(self)
        return self._mcp_manager.tools()

    def mcp_errors(self) -> list[tuple[str, str]]:
        return list(self._mcp_manager.errors) if self._mcp_manager is not None else []

    def close_mcp(self) -> None:
        if self._mcp_manager is not None:
            self._mcp_manager.close()
            self._mcp_manager = None

    def _providers(self) -> dict[str, Any]:
        providers = self.raw.get("providers")
        if not isinstance(providers, dict):
            raise ConfigError("providers must be an object")
        return providers

    def canonical_provider_name(self, name: str) -> str:
        providers = self._providers()
        if name in providers:
            return name
        alias = PROVIDER_ALIASES.get(name.lower())
        if alias and alias in providers:
            return alias
        return name

    def provider(
        self,
        name: str | None = None,
        model: str | None = None,
        base_url: str | None = None,
        protocol: str | None = None,
        inherit_model: bool = True,
        inherit_base: bool = True,
        inherit_key: bool = True,
    ) -> ProviderSettings:
        raw_name = str(name or os.environ.get("HEADS_PROVIDER") or self.raw.get("provider") or "openai").strip()
        provider_name = self.canonical_provider_name(raw_name)
        providers = self._providers()
        entry = providers.get(provider_name)
        if entry is None:
            if provider_name in ("openai", "anthropic"):
                entry = {}
            else:
                known = ", ".join(sorted(providers)) or "(none)"
                raise ConfigError(f"unknown provider {provider_name!r}. Configured providers: {known}")
        if not isinstance(entry, dict):
            raise ConfigError(f"providers.{provider_name} must be an object")

        kind = str(entry.get("type") or ("anthropic" if provider_name == "anthropic" else "openai")).lower()
        if kind not in ("openai", "anthropic"):
            raise ConfigError(f"provider {provider_name!r} has unsupported type {kind!r}")

        if kind == "anthropic":
            default_base, default_env = "https://api.anthropic.com", "ANTHROPIC_API_KEY"
        else:
            default_base, default_env = "https://api.openai.com/v1", "OPENAI_API_KEY"
        default_model = DEFAULT_MODELS.get(provider_name, "gpt-4o-mini")

        def pick(key: str, default: Any) -> Any:
            if key in entry:
                return entry[key]
            if self.raw.get(key) is not None:
                return self.raw.get(key)
            return default

        base = base_url or (os.environ.get("HEADS_BASE_URL") if inherit_base else None)
        if not base:
            entry_base = entry.get("base_url")
            default_entry = (DEFAULTS.get("providers") or {}).get(provider_name) or {}
            top_level_base = self.raw.get("base_url") if inherit_base else None
            # A top-level base_url is the user's own setting, so it wins over
            # the provider default that DEFAULTS fills into the entry.
            if top_level_base and (not entry_base or entry_base == default_entry.get("base_url")):
                base = top_level_base
            else:
                base = entry_base or pick("base_url", default_base)
        if inherit_model:
            model_name = model or os.environ.get("HEADS_MODEL") or pick("model", default_model)
        else:
            # A fallback provider must not inherit a model chosen for another
            # provider. Use its own entry or its provider-specific default.
            model_name = model or entry.get("model") or default_model
        if "api_key_env" in entry:
            api_key_env = entry.get("api_key_env")
        elif inherit_key:
            api_key_env = self.raw.get("api_key_env", default_env)
        else:
            api_key_env = default_env
        api_key = entry.get("api_key") or (self.raw.get("api_key") if inherit_key else None)

        headers = {}
        for source in (self.raw.get("headers"), entry.get("headers")):
            if isinstance(source, dict):
                headers.update({str(k): str(v) for k, v in source.items()})

        # Accept either a protocol override (CLI) or environment override.
        chosen_protocol = protocol or os.environ.get("HEADS_TOOL_PROTOCOL") or pick("tool_protocol", "native")
        if "tool_protocol" in entry:
            chosen_protocol = protocol or os.environ.get("HEADS_TOOL_PROTOCOL") or entry["tool_protocol"]
        chosen_protocol = str(chosen_protocol).lower()
        if chosen_protocol not in VALID_PROTOCOLS:
            raise ConfigError(f"invalid tool protocol {chosen_protocol!r}")

        try:
            timeout = float(pick("timeout", 300))
            max_retries = int(pick("max_retries", 3))
            context_window = int(pick("context_window", 128000))
            max_tokens = int(pick("max_tokens", 8192))
        except (TypeError, ValueError):
            raise ConfigError("timeout, max_retries, context_window, and max_tokens must be numbers") from None
        if "temperature" in entry:
            temperature = entry.get("temperature")
        elif "temperature" in self.raw:
            temperature = self.raw.get("temperature")
        else:
            temperature = 0.1
        if temperature is not None:
            try:
                temperature = float(temperature)
            except (TypeError, ValueError):
                raise ConfigError("temperature must be a number or null") from None
        max_tokens_field = str(entry.get("max_tokens_field") or self.raw.get("max_tokens_field") or "max_tokens")
        raw_stream_usage = entry.get("stream_usage", self.raw.get("stream_usage", True))
        if isinstance(raw_stream_usage, str):
            stream_usage = raw_stream_usage.strip().lower() not in ("0", "false", "no", "off")
        else:
            stream_usage = bool(raw_stream_usage)
        raw_prompt_cache = entry.get("prompt_cache", self.raw.get("prompt_cache", True))
        if isinstance(raw_prompt_cache, str):
            prompt_cache = raw_prompt_cache.strip().lower() not in ("0", "false", "no", "off")
        else:
            prompt_cache = bool(raw_prompt_cache)

        if not str(base).startswith(("http://", "https://")):
            raise ConfigError(f"provider {provider_name!r} base_url must start with http:// or https://")
        if context_window < 1024:
            raise ConfigError("context_window is suspiciously small")
        if max_tokens < 1:
            raise ConfigError("max_tokens must be positive")
        if timeout <= 0:
            raise ConfigError("timeout must be positive")
        if max_retries < 0:
            raise ConfigError("max_retries must be >= 0")

        return ProviderSettings(
            name=provider_name,
            kind=kind,
            base_url=str(base).rstrip("/"),
            model=str(model_name),
            api_key_env=str(api_key_env) if api_key_env else api_key_env,
            api_key=str(api_key) if api_key else None,
            headers=headers,
            timeout=timeout,
            max_retries=max_retries,
            context_window=context_window,
            max_tokens=max_tokens,
            temperature=temperature,
            max_tokens_field=max_tokens_field,
            stream_usage=stream_usage,
            tool_protocol=chosen_protocol,
            prompt_cache=prompt_cache,
        )

    def api_keys(self, settings: ProviderSettings, include_generic: bool = True) -> list[tuple[str, str]]:
        """Return ordered ``(label, secret)`` credentials for a provider.

        Labels name the source (an env var or ``key 2``) so failover notices can
        identify a credential without printing it. The first entry matches the
        historical ``api_key`` precedence: explicit key, alternate keys, envs,
        then the shared ``HEADS_API_KEY`` fallback.
        """
        entry = self._providers().get(settings.name)
        if not isinstance(entry, dict):
            entry = {}
        rows: list[tuple[str, str]] = []
        seen: set[str] = set()

        def add(label: str, value: Any) -> None:
            if value is None:
                return
            text = str(value).strip()
            if not text or text in seen:
                return
            seen.add(text)
            rows.append((label, text))

        add("api_key", settings.api_key)
        add("credential store", self._stored_key(settings.name))
        literal = entry.get("api_keys", self.raw.get("api_keys"))
        if isinstance(literal, list):
            for index, value in enumerate(literal, start=1):
                add(f"key {index}", value)
        env_names = entry.get("api_key_envs", self.raw.get("api_key_envs"))
        if isinstance(env_names, list):
            for env_name in env_names:
                if env_name:
                    add(str(env_name), os.environ.get(str(env_name)))
        if settings.api_key_env:
            add(settings.api_key_env, os.environ.get(settings.api_key_env))
        if not rows and include_generic and settings.api_key_env != "":
            add("HEADS_API_KEY", os.environ.get("HEADS_API_KEY"))
        return rows

    def api_key(self, settings: ProviderSettings) -> str | None:
        """Resolve the preferred secret without ever logging or persisting it."""
        keys = self.api_keys(settings)
        return keys[0][1] if keys else None

    def routing_config(self) -> dict[str, Any]:
        routing = self.raw.get("routing")
        return routing if isinstance(routing, dict) else {}

    def routing_order(self, primary: str) -> list[str]:
        """Provider names to try for a request, primary first.

        An explicit ``routing.providers`` list is honored. Otherwise any other
        configured provider with its own credential becomes a fallback, so
        users who export several API keys get automatic failover without extra
        configuration. Local endpoints are never probed unless listed.
        """
        primary = self.canonical_provider_name(primary)
        routing = self.routing_config()
        if routing.get("enabled") is False:
            return [primary]
        providers = self._providers()
        listed = routing.get("providers")
        if isinstance(listed, list) and listed:
            order = [primary]
            for item in listed:
                name = self.canonical_provider_name(str(item))
                if name not in providers:
                    raise ConfigError(f"routing.providers contains unknown provider {name!r}")
                if name not in order:
                    order.append(name)
            return order
        order = [primary]
        for name in providers:
            if name == primary or name in order:
                continue
            try:
                settings = self.provider(name=name, inherit_model=False, inherit_base=False, inherit_key=False)
            except ConfigError:
                continue
            if self.api_keys(settings, include_generic=False):
                order.append(name)
        return order

    def redacted(self) -> dict[str, Any]:
        """Return a copy safe to print. Keep env-var names, hide values."""
        secret_exact = {
            "api_key",
            "api_keys",
            "apikey",
            "authorization",
            "cookie",
            "set-cookie",
            "password",
            "passwd",
            "secret",
            "credential",
            "credentials",
            "private_key",
            "access_key",
            "client_secret",
            "bearer",
        }
        secret_suffixes = ("_password", "_secret", "_token", "_api_key", "_private_key", "_access_key")
        # Token counters such as max_tokens and input_tokens are not secrets.
        not_secret = {"max_tokens", "input_tokens", "output_tokens", "total_tokens"}

        def scrub(value: Any) -> Any:
            if isinstance(value, dict):
                result = {}
                for key, item in value.items():
                    lowered = str(key).lower()
                    is_secret = (
                        lowered in secret_exact
                        or (lowered.endswith(secret_suffixes) and lowered not in not_secret)
                        or "password" in lowered
                        or "secret" in lowered
                        or lowered.endswith(("-api-key", "-token"))
                    )
                    result[key] = "***" if is_secret and item else scrub(item)
                return result
            if isinstance(value, list):
                return [scrub(item) for item in value]
            return value

        return scrub(self.raw)

def example_config() -> str:
    """A starter config that shows every built-in provider.

    Provider entries are derived from DEFAULTS so new endpoints appear here
    automatically. Credentials stay in environment variables; this file never
    writes a literal secret.
    """
    providers = copy.deepcopy(DEFAULTS["providers"])
    for name, entry in providers.items():
        if isinstance(entry, dict):
            entry.pop("api_key_envs", None)
            entry.setdefault("model", DEFAULT_MODELS.get(name))
    data = {
        "provider": "openai",
        "mode": "ask",
        "model": None,
        "tool_protocol": "native",
        "max_tokens": 8192,
        "temperature": 0.1,
        "context_window": 128000,
        "timeout": 300,
        "max_retries": 3,
        "headers": {},
        "providers": providers,
        "routing": copy.deepcopy(DEFAULTS["routing"]),
        "permissions": copy.deepcopy(DEFAULTS["permissions"]),
        "agent": copy.deepcopy(DEFAULTS["agent"]),
        "shell": copy.deepcopy(DEFAULTS["shell"]),
        "web": copy.deepcopy(DEFAULTS["web"]),
        "hooks": copy.deepcopy(DEFAULTS["hooks"]),
        "mcp": copy.deepcopy(DEFAULTS["mcp"]),
        "ui": copy.deepcopy(DEFAULTS["ui"]),
        "prices": copy.deepcopy(DEFAULTS["prices"]),
        "prompt_cache": True,
    }
    return json.dumps(data, indent=2) + "\n"
