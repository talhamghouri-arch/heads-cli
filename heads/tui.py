"""Interactive REPL: banner, prompt loop, model turns, context meter."""

from __future__ import annotations

import os
import shutil
import sys

from . import __version__
from .agent import Agent, TurnResult, create_agent
from .commands import CustomCommand, discover_commands
from .config import Config, ConfigError
from .context import estimate_history_tokens
from .hooks import run_hooks
from .media import MAX_IMAGES, MAX_TOTAL_BYTES, ImageError, describe, image_path_from_text, load_image
from .prompt import memory_names
from .sandbox import network_label, status as sandbox_status
from .providers import Provider, ProviderError, RoutingProvider
from .session import Session, SessionError
from .slash import SLASH_COMMANDS, SLASH_DESCRIPTIONS, SlashCommands
from .ui.lineedit import LineReader
from .ui.logo import MARK_WIDTH, terminal_mark
from .ui.render import color_enabled, sanitize
from .ui.terminal import TerminalUI
from .util import format_count, format_duration


def _prompt_mark() -> str:
    """Use the ❯ prompt only when the output stream can encode it."""
    codec = getattr(sys.stdout, "encoding", None) or "utf-8"
    try:
        "❯".encode(codec)
    except (LookupError, UnicodeEncodeError):
        return "> "
    return "❯ "


class HeadsApp(SlashCommands):
    def __init__(self, config: Config, session: Session, provider: Provider):
        self.config = config
        self.session = session
        self.provider = provider
        self.ui = TerminalUI(config)
        provider.set_notifier(self.ui.notice)
        # Plain mode prints each line once and skips cursor movement; the
        # banner and slider then stay readable in log-style terminals.
        self.redraw = self.ui.redraw
        self.reader = LineReader(
            commands=SLASH_COMMANDS,
            descriptions=SLASH_DESCRIPTIONS,
            history_path=config.home / "history.json",
            color=color_enabled(config.ui),
            redraw=self.redraw,
        )
        self.custom_commands: dict[str, CustomCommand] = discover_commands(config.cwd, config.home)
        self._custom_lookup = {name.lower(): command for name, command in self.custom_commands.items()}
        if self.custom_commands:
            # Custom commands join the palette alongside the built-ins.
            self.reader.commands = [*SLASH_COMMANDS, *(f"/{name}" for name in sorted(self.custom_commands))]
            self.reader.descriptions = {
                **SLASH_DESCRIPTIONS,
                **{f"/{name}": cmd.description for name, cmd in self.custom_commands.items()},
            }
        self.agent: Agent = create_agent(provider, config, session, self.ui, mode=config.mode)
        self._model_choices: list[tuple[str, str]] = []
        # Images queued for the next prompt. `/image` and dropped paths add
        # here; the next user turn consumes them.
        self._pending_images: list[dict] = []
        # Context meter shown at the top right of the prompt. It reflects the
        # prompt + completion tokens of the most recent model request, which is
        # what actually occupies the window.
        self._context_tokens = self._estimate_context()
        self._context_window = int(getattr(provider, "context_window", 0) or 0)
        self.reader.status_provider = self._status_text
        self.reader.on_status = self._show_context
        self.reader.mouse = bool(config.ui.get("mouse", True)) and not os.environ.get("HEADS_NO_MOUSE")

    def run(self, seed: str | None = None, images: list[dict] | None = None) -> int:
        self._banner()
        for outcome in run_hooks(self.config, "session_start"):
            if outcome.output:
                self.ui.notice(f"hook: {outcome.output}", "info" if outcome.ok else "warning")
        if images:
            self._pending_images = list(images)
            self.ui.notice("Attached " + ", ".join(describe(item) for item in images))
        if seed:
            self._turn(seed)
        interrupts = 0
        while True:
            try:
                line = self.reader.read(_prompt_mark())
            except KeyboardInterrupt:
                interrupts += 1
                if interrupts >= 2:
                    break
                self.ui.print_dim("  press Ctrl+C again to exit, or /exit")
                continue
            if line is None:
                break
            interrupts = 0
            stripped = line.strip()
            if not stripped:
                continue
            if stripped.startswith("!"):
                self._shell_escape(stripped[1:].strip())
                continue
            if stripped.startswith("/"):
                try:
                    should_exit = self._slash(stripped)
                except KeyboardInterrupt:
                    self.ui.interrupted()
                    continue
                except (ConfigError, ProviderError, SessionError, OSError, ValueError) as exc:
                    self.ui.notice(str(exc), "error")
                    if isinstance(exc, ProviderError):
                        message = str(exc)
                        if ("404" in message or "does not exist" in message) and "model" in message.lower():
                            self.ui.print_dim("  run /models to see which models your keys can use")
                    continue
                if should_exit:
                    break
                continue
            dropped = image_path_from_text(stripped, self.config.cwd)
            if dropped is not None:
                self._add_image(dropped)
                continue
            try:
                self._turn(line)
            except KeyboardInterrupt:
                self.ui.interrupted()
                continue
        self.ui.write_line("")
        self.ui.print_dim(f"session saved: {self.session.id}")
        return 0

    # ---- one model turn -------------------------------------------------------

    def _turn(self, text: str) -> TurnResult:
        images = self._pending_images
        self._pending_images = []
        if images:
            self.ui.print_dim("  attached " + "; ".join(describe(item) for item in images))
        result = self.agent.ask(text, images=images)
        if result.context_tokens:
            self._context_tokens = result.context_tokens
        self._context_window = int(getattr(self.provider, "context_window", 0) or 0) or self._context_window
        if self.config.ui.get("show_usage", True) and (result.usage.input_tokens or result.usage.output_tokens or result.tool_calls):
            tokens = result.usage.input_tokens + result.usage.output_tokens
            parts = []
            if result.tool_calls:
                parts.append(f"{result.tool_calls} tool{'s' if result.tool_calls != 1 else ''}")
            if tokens:
                parts.append(f"{format_count(tokens)} tokens")
            if result.duration > 0.1:
                parts.append(format_duration(result.duration))
            if result.usage.output_tokens and result.gen_seconds > 0.05:
                rate = result.usage.output_tokens / result.gen_seconds
                parts.append(f"{rate:.0f} tok/s")
            if parts:
                self.ui.print_dim("  " + " · ".join(parts))
        if result.error:
            lower = result.error.lower()
            if "429" in lower or "rate limit" in lower:
                self.ui.print_dim("  rate limited; wait a minute or choose another model with /models")
            elif "model" in lower and ("404" in lower or "does not exist" in lower):
                self.ui.print_dim("  run /models to list the models your providers can serve")
        self.ui.write_line("")
        return result

    def _add_image(self, path) -> bool:
        try:
            attachment = load_image(path, self.config.cwd)
        except ImageError as exc:
            self.ui.notice(str(exc), "error")
            return False
        total = sum(int(item.get("bytes") or 0) for item in self._pending_images)
        if len(self._pending_images) >= MAX_IMAGES:
            self.ui.notice(f"At most {MAX_IMAGES} images per prompt.", "error")
            return False
        if total + int(attachment.get("bytes") or 0) > MAX_TOTAL_BYTES:
            self.ui.notice(f"Images exceed {MAX_TOTAL_BYTES // 1_000_000} MB per prompt.", "error")
            return False
        self._pending_images.append(attachment)
        self.ui.notice(f"Attached {describe(attachment)} to the next prompt.")
        return True

    # ---- context meter --------------------------------------------------------

    def _estimate_context(self) -> int:
        try:
            return estimate_history_tokens(self.session.messages)
        except Exception:
            return 0

    def _status_text(self) -> str:
        tokens = max(0, self._context_tokens)
        window = self._context_window
        if window > 0:
            percent = 100.0 * tokens / window
            return f"ctx {tokens / 1000:.1f}K/{window / 1000:.0f}K · {percent:.0f}%"
        if tokens <= 0:
            return ""
        return f"ctx {tokens / 1000:.1f}K"

    def _show_context(self) -> None:
        tokens = self._context_tokens or self._estimate_context()
        window = self._context_window or int(getattr(self.provider, "context_window", 0) or 0)
        self.ui.write_line("context")
        self.ui.write_line(f"  used      {format_count(tokens)} tokens")
        if window > 0:
            percent = 100.0 * tokens / window
            self.ui.write_line(f"  window    {format_count(window)} tokens ({percent:.1f}%)")
        self.ui.write_line(f"  messages  {len(self.session.messages)}")
        self.ui.write_line(
            "  model     "
            + sanitize(self.provider.settings.name)
            + "/"
            + sanitize(self.provider.settings.model)
        )
        self.ui.print_dim("  Ctrl+G or click the status line to reopen")

    # ---- helpers --------------------------------------------------------------

    def _banner(self) -> None:
        ui = self.ui
        key = self.config.api_key(self.provider.settings)
        if isinstance(self.provider, RoutingProvider):
            known_key = any(route.key for route in self.provider.routes)
        else:
            known_key = bool(key)
        local = self.provider.settings.is_local
        connected = bool(known_key or local)
        route_note = ""
        if isinstance(self.provider, RoutingProvider):
            route_note = f"  ·  {len(self.provider.routes)} routes"
        model = (
            sanitize(self.provider.settings.name)
            + "/"
            + sanitize(self.provider.settings.model)
            + route_note
            + ("" if connected else "  ·  no API key")
        )
        title = ui.theme.bold(f"Heads CLI {__version__}")
        mark = terminal_mark() if self.config.ui.get("logo", True) and self.redraw else []
        width = shutil.get_terminal_size((80, 24)).columns
        if mark and width >= MARK_WIDTH + 35:
            # Keep the wordmark beside the mark, the way the README logo reads.
            right = [title, ui.theme.dim(model)]
            for index, line in enumerate(mark):
                side = right[index] if index < len(right) else ""
                ui.write_line((line + "   " + side).rstrip())
            ui.write_line("")
        else:
            ui.write_line(ui.theme.bold("Heads CLI") + ui.theme.dim(f" {__version__}  ·  {model}"))
        ui.print_dim(f"  workspace  {self.config.cwd}")
        ui.print_dim(f"  session    {self.session.id}  ·  mode {self.agent.policy.mode}")
        sandbox = sandbox_status(self.config)
        if sandbox["enabled"]:
            if sandbox["available"]:
                network = network_label(
                    sandbox["network"], sandbox.get("network_enforced", True)
                )
                ui.print_dim(
                    f"  sandbox    {sandbox['backend']}  ·  {sandbox['mode']}"
                    f"  ·  {network}"
                )
            else:
                ui.notice(f"Sandbox unavailable: {sandbox['detail']}", "warning")
        memories = memory_names(self.config.cwd, self.config.project_root, self.config.home)
        if memories:
            ui.print_dim("  memory     " + ", ".join(memories[:4]))
        for name, message in self.config.mcp_errors():
            ui.notice(f"MCP {name}: {message}", "warning")
        if not connected:
            env = self.provider.settings.api_key_env or "HEADS_API_KEY"
            ui.notice(
                f"No API key for {self.provider.settings.name}: the model above is a placeholder, not a live connection.",
                "warning",
            )
            ui.print_dim("  add a key      /api   paste it and Heads detects the provider")
            ui.print_dim(f"  or set env     $env:{env} = \"...\"   then restart")
            ui.print_dim("  or go local    /provider ollama   ·   /provider lmstudio")
            ui.print_dim("  check status   /provider   ·   /routing   ·   /help")
        hint = "  / for commands  ·  Ctrl+J newline  ·  Ctrl+C cancel  ·  Ctrl+D exit"
        if width >= len(hint):
            ui.print_dim(hint)
        else:
            ui.print_dim("  / for commands  ·  Ctrl+J newline")
            ui.print_dim("  Ctrl+C cancel  ·  Ctrl+D exit")
        ui.write_line("")
