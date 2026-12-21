"""Session token and cost limits.

Limits are optional. When ``agent.max_cost`` is set, the current model must
have a matching entry in ``prices``; otherwise Heads stops before spending
money because it cannot enforce the limit safely.
"""

from __future__ import annotations

from typing import Any

from .config import Config

WARN_RATIO = 0.8


def model_price(config: Config, model: str) -> dict[str, Any] | None:
    """Return the configured price entry for a model (longest prefix wins)."""
    prices = config.raw.get("prices") or {}
    if not isinstance(prices, dict):
        return None
    for key in sorted(prices, key=len, reverse=True):
        if model == key or model.startswith(key):
            value = prices[key]
            if isinstance(value, dict):
                return value
    return None


def estimate_cost(config: Config, model: str, usage: dict[str, Any]) -> float | None:
    """Estimate USD cost for cumulative session usage, or None without prices."""
    entry = model_price(config, model)
    if not entry:
        return None
    try:
        input_tokens = int(usage.get("input_tokens", 0))
        output_tokens = int(usage.get("output_tokens", 0))
        return (
            input_tokens / 1_000_000 * float(entry.get("input", 0))
            + output_tokens / 1_000_000 * float(entry.get("output", 0))
        )
    except (TypeError, ValueError):
        return None


def _number(value: Any) -> float | None:
    if value is None or value == "":
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if number >= 0 else None


def budget_status(config: Config, model: str, usage: dict[str, Any]) -> dict[str, Any]:
    """Return budget state: level (ok|warn|stop), warnings, and cost."""
    agent = config.agent if isinstance(getattr(config, "agent", None), dict) else {}
    max_cost = _number(agent.get("max_cost"))
    max_tokens_raw = agent.get("max_total_tokens")
    try:
        max_tokens = int(max_tokens_raw) if max_tokens_raw not in (None, "") else None
    except (TypeError, ValueError):
        max_tokens = None
    if max_tokens is not None and max_tokens < 0:
        max_tokens = None
    tokens = max(0, int(usage.get("input_tokens", 0))) + max(0, int(usage.get("output_tokens", 0)))
    cost = estimate_cost(config, model, usage)
    result: dict[str, Any] = {
        "level": "ok",
        "message": "",
        "warning": "",
        "tokens": tokens,
        "cost": cost,
        "max_tokens": max_tokens,
        "max_cost": max_cost,
    }
    warnings: list[str] = []
    stops: list[str] = []

    if max_tokens is not None:
        if tokens > max_tokens:
            stops.append(f"session token limit reached ({tokens} of {max_tokens} tokens)")
        elif tokens >= max_tokens * WARN_RATIO and max_tokens > 0:
            warnings.append(f"session token budget near limit ({tokens} of {max_tokens} tokens)")

    if max_cost is not None:
        if cost is None:
            stops.append(
                f"cannot enforce max cost: no prices entry for model {model!r}; add prices in config or remove --max-cost"
            )
        else:
            if cost > max_cost:
                stops.append(f"session cost limit reached (${cost:.4f} of ${max_cost:.4f})")
            elif cost >= max_cost * WARN_RATIO and max_cost > 0:
                warnings.append(f"session cost budget near limit (${cost:.4f} of ${max_cost:.4f})")

    if stops:
        result["level"] = "stop"
        result["message"] = stops[0] + (". Raise the limit to continue." if cost is not None or max_tokens is not None else "")
    elif warnings:
        result["level"] = "warn"
        result["warning"] = warnings[0]
    return result
