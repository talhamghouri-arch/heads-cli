"""HTTP + SSE plumbing shared by OpenAI-compatible and Anthropic adapters."""

from __future__ import annotations

import json
import socket
import time
import urllib.error
import urllib.request
from typing import Iterator
from urllib.parse import urlsplit

from .base import ProviderError

USER_AGENT = "heads-cli/0.1"


def auth_error_hint(status: int, env_name: str | None) -> str:
    if status == 401:
        if env_name:
            return f" Authentication failed. Set {env_name} and retry."
        return " Authentication failed. Check the API key settings for this provider."
    if status == 403:
        return " Access denied. Check the key's permissions or the selected model."
    if status == 404:
        return " Endpoint or model not found. Check base_url and model."
    return ""


def _extract_error(body: str) -> str:
    try:
        payload = json.loads(body)
    except json.JSONDecodeError:
        return body.strip()[:1200]
    if isinstance(payload, dict):
        error = payload.get("error")
        if isinstance(error, dict):
            return str(error.get("message") or error.get("type") or error)[:1200]
        if isinstance(error, str):
            return error[:1200]
        for key in ("message", "detail", "error_description"):
            if payload.get(key):
                return str(payload[key])[:1200]
    return body.strip()[:1200]


def open_sse(
    url: str,
    payload: dict,
    headers: dict[str, str],
    timeout: float,
    env_name: str | None = None,
):
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(url, data=body, method="POST")
    request.add_header("Content-Type", "application/json")
    request.add_header("Accept", "text/event-stream, application/json")
    request.add_header("User-Agent", USER_AGENT)
    for key, value in headers.items():
        request.add_header(key, value)
    try:
        return urllib.request.urlopen(request, timeout=timeout)
    except urllib.error.HTTPError as exc:
        try:
            raw = exc.read().decode("utf-8", errors="replace")
        except OSError:
            raw = ""
        message = f"HTTP {exc.code}: {_extract_error(raw)}{auth_error_hint(exc.code, env_name)}"
        retryable = exc.code in (408, 409, 425, 429, 500, 502, 503, 504, 529)
        raise ProviderError(
            message,
            status=exc.code,
            retryable=retryable,
            retry_after=_retry_after(exc.headers),
        ) from None
    except (urllib.error.URLError, socket.timeout, TimeoutError, ConnectionError) as exc:
        reason = getattr(exc, "reason", exc)
        raise ProviderError(f"connection failed: {reason}", retryable=True) from None


def iter_sse(response) -> Iterator[tuple[str | None, str]]:
    """Yield (event, data) pairs. Tolerates CRLF, comments, and multi-line data."""
    event: str | None = None
    data_lines: list[str] = []

    def dispatch():
        nonlocal event, data_lines
        if data_lines:
            yield event, "\n".join(data_lines)
        event = None
        data_lines = []

    for raw_line in response:
        try:
            line = raw_line.decode("utf-8", errors="replace").rstrip("\r\n")
        except UnicodeDecodeError:
            line = raw_line.decode("utf-8", errors="replace").rstrip("\r\n")
        if line == "":
            yield from dispatch()
            continue
        if line.startswith(":"):
            continue
        if line.startswith("event:"):
            event = line[6:].strip()
        elif line.startswith("data:"):
            data_lines.append(line[5:].lstrip())
    yield from dispatch()


def is_json_response(response) -> bool:
    content_type = (response.headers.get("Content-Type") or "").lower()
    return "text/event-stream" not in content_type and "json" in content_type


def _retry_after(headers) -> float | None:
    raw = (headers.get("Retry-After") or "").strip() if headers else ""
    try:
        seconds = float(raw)
    except (TypeError, ValueError):
        return None
    return min(max(seconds, 0.0), 120.0)


def sleep_before_retry(attempt: int, retry_after: float | None = None) -> None:
    wait = min(8.0, 0.7 * (2**attempt))
    if retry_after:
        wait = max(wait, retry_after)
    time.sleep(wait)


def read_json_response(response) -> dict:
    try:
        data = response.read().decode("utf-8", errors="replace")
        parsed = json.loads(data)
    except (OSError, json.JSONDecodeError) as exc:
        raise ProviderError(f"invalid JSON response: {exc}", retryable=True) from None
    if not isinstance(parsed, dict):
        raise ProviderError("unexpected JSON response shape", retryable=True)
    return parsed


def models_url(base_url: str) -> str:
    base = base_url.rstrip("/")
    if base.endswith("/models"):
        return base
    if base.endswith("/chat/completions"):
        # A base URL that names the chat endpoint (Perplexity) still has its
        # model list one level up, at /v1/models.
        base = base[: -len("/chat/completions")]
    if urlsplit(base).path.rstrip("/"):
        return base + "/models"
    return base + "/v1/models"


def get_json(url: str, headers: dict[str, str], timeout: float, env_name: str | None) -> dict:
    request = urllib.request.Request(url, method="GET")
    request.add_header("Accept", "application/json")
    request.add_header("User-Agent", USER_AGENT)
    for key, value in headers.items():
        request.add_header(key, value)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return read_json_response(response)
    except urllib.error.HTTPError as exc:
        try:
            raw = exc.read().decode("utf-8", errors="replace")
        except OSError:
            raw = ""
        raise ProviderError(
            f"HTTP {exc.code}: {_extract_error(raw)}{auth_error_hint(exc.code, env_name)}",
            status=exc.code,
        ) from None
    except (urllib.error.URLError, socket.timeout, TimeoutError, ConnectionError) as exc:
        raise ProviderError(f"connection failed: {getattr(exc, 'reason', exc)}", retryable=True) from None
