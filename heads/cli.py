"""Command-line entry point."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Sequence

from . import PROGRAM, __version__
from .agent import create_agent
from .config import Config, ConfigError, VALID_MODES
from .hooks import run_hooks
from .media import ImageError
from .providers import ProviderError, RoutingProvider, build_provider, build_routing_provider
from .session import Session, SessionError
from .ui.plain import PlainUI
from .util import format_duration


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="heads",
        description="Heads CLI - an agent harness for local and hosted coding models.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Examples:\n"
            "  heads                          interactive session\n"
            "  heads \"fix the failing tests\"   interactive session with an initial prompt\n"
            "  heads -p \"summarize src\"        headless, print the final answer\n"
            "  heads -p \"write a test\" --yolo  headless with tool approvals disabled\n"
            "  heads --provider ollama --model qwen2.5-coder:7b\n"
            "  heads --resume 20261207-120000-a1b2\n"
            "  heads --sandbox                 shell in an OS sandbox (writes confined)\n"
            "  heads --ide                    editor bridge (JSON-RPC over stdio)\n"
        ),
    )
    parser.add_argument("prompt", nargs="*", help="initial prompt; with -p, the headless prompt")
    parser.add_argument("-p", "--print", dest="print_mode", action="store_true", help="run one prompt without the REPL")
    parser.add_argument("--json", action="store_true", help="headless JSON output (implies -p)")
    parser.add_argument("--cwd", help="workspace directory (default: current directory)")
    parser.add_argument("--config", help="extra config file layered on top of user/project config")
    parser.add_argument(
        "--provider",
        help=(
            "provider name (openai, anthropic, grok, openrouter, groq, google, "
            "qwen, glm, ollama, lmstudio, llamacpp, ...)"
        ),
    )
    parser.add_argument("-m", "--model", help="model id override")
    parser.add_argument("--base-url", help="provider base URL override")
    parser.add_argument("--tool-protocol", choices=["native", "prompted"], help="native tool calls or prompted text protocol")
    parser.add_argument("--mode", choices=list(VALID_MODES), help="permission mode")
    mode_group = parser.add_mutually_exclusive_group()
    mode_group.add_argument("--yolo", action="store_true", help="auto-approve tools (dangerous command patterns still blocked)")
    mode_group.add_argument("--accept-edits", action="store_true", help="auto-approve file edits, still ask for shell")
    mode_group.add_argument("--read-only", action="store_true", help="disable writes and shell")
    mode_group.add_argument("--plan", action="store_true", help="read-only analysis/planning mode")
    parser.add_argument("--resume", metavar="SESSION_ID", help="resume a saved session")
    parser.add_argument("-c", "--continue", dest="continue_session", action="store_true", help="resume the most recent session")
    sandbox_group = parser.add_mutually_exclusive_group()
    sandbox_group.add_argument(
        "--sandbox",
        nargs="?",
        const="workspace",
        choices=["workspace", "read-only"],
        help="run shell commands in an OS sandbox (writes confined; default workspace)",
    )
    sandbox_group.add_argument(
        "--no-sandbox",
        dest="sandbox",
        action="store_const",
        const="off",
        help="disable the OS sandbox for this run",
    )
    parser.add_argument("--sandbox-network", action="store_true", help="allow network access inside the sandbox")
    parser.add_argument(
        "--sandbox-backend",
        choices=["auto", "native", "bwrap", "seatbelt", "docker", "wsl"],
        help="override sandbox backend detection",
    )
    parser.add_argument(
        "--image",
        action="append",
        metavar="PATH",
        default=[],
        help="attach an image to the prompt (repeatable; PNG, JPEG, GIF, or WebP)",
    )
    parser.add_argument("--list-models", action="store_true", help="list models from the configured endpoint and exit")
    parser.add_argument("--print-config", action="store_true", help="print effective config (secrets redacted) and exit")
    parser.add_argument("--ide", action="store_true", help="run the editor bridge (JSON-RPC 2.0 over stdio)")
    parser.add_argument("--ide-session", metavar="SESSION_ID", help="session to load when --ide starts")
    parser.add_argument("--max-turns", type=int, help="maximum model/tool steps per prompt")
    parser.add_argument("--quiet", action="store_true", help="suppress tool progress in headless mode")
    parser.add_argument("--no-color", action="store_true", help="disable ANSI color")
    parser.add_argument("--version", action="version", version=f"heads {__version__}")
    return parser


def _mode_from_args(args: argparse.Namespace, config: Config) -> str:
    if args.yolo:
        return "auto"
    if args.accept_edits:
        return "edits"
    if args.read_only:
        return "readonly"
    if args.plan:
        return "plan"
    if args.mode:
        return args.mode
    return config.mode


def _build_provider(config: Config, args: argparse.Namespace):
    settings = config.provider(
        name=args.provider,
        model=args.model,
        base_url=args.base_url,
        protocol=args.tool_protocol,
    )
    return build_routing_provider(config, settings, build_provider)


def _select_session(config: Config, args: argparse.Namespace, provider) -> Session:
    if args.resume:
        return Session.load(config.cwd, args.resume)
    if args.continue_session:
        session = Session.latest(config.cwd)
        if session:
            return session
    return Session.create(config.cwd, provider.settings.name, provider.settings.model)


def _images_from_args(config: Config, args: argparse.Namespace) -> list[dict]:
    from .media import MAX_IMAGES, MAX_TOTAL_BYTES, ImageError, load_image

    images = []
    total = 0
    for path in getattr(args, "image", []) or []:
        attachment = load_image(path, config.cwd)
        total += int(attachment.get("bytes") or 0)
        images.append(attachment)
    if len(images) > MAX_IMAGES:
        raise ImageError(f"at most {MAX_IMAGES} images per prompt")
    if total > MAX_TOTAL_BYTES:
        raise ImageError(f"images exceed {MAX_TOTAL_BYTES // 1_000_000} MB per prompt")
    return images


def _headless(
    config: Config,
    args: argparse.Namespace,
    provider,
    mode: str,
    prompt: str,
    images: list[dict] | None = None,
) -> int:
    session = _select_session(config, args, provider)
    quiet = bool(args.json)
    ui = PlainUI(quiet=quiet, show_tools=not args.quiet)
    provider.set_notifier(ui.notice)
    for outcome in run_hooks(config, "session_start"):
        if outcome.output:
            ui.notice(f"hook: {outcome.output}", "info" if outcome.ok else "warning")
    if mode in ("ask", "edits") and not args.quiet and not args.json:
        ui.notice("headless approvals are disabled; writes may be denied (use --yolo or --mode edits/auto)", "warning")
    agent = create_agent(provider, config, session, ui, mode=mode)
    try:
        result = agent.ask(prompt, images=images)
    except KeyboardInterrupt:
        agent.ui.interrupted()
        return 130
    if args.json:
        payload = {
            "text": result.text,
            "session_id": session.id,
            "usage": {
                "input_tokens": result.usage.input_tokens,
                "output_tokens": result.usage.output_tokens,
                "session_input_tokens": session.usage.get("input_tokens", 0),
                "session_output_tokens": session.usage.get("output_tokens", 0),
            },
            "requests": result.requests,
            "tool_calls": result.tool_calls,
            "duration": round(result.duration, 3),
            "interrupted": result.interrupted,
            "error": result.error,
        }
        sys.stdout.write(json.dumps(payload, ensure_ascii=False) + "\n")
        sys.stdout.flush()
    if result.interrupted:
        return 130
    if result.error:
        return 1
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = _parser()
    args = parser.parse_args(argv)
    if args.json:
        args.print_mode = True
    cwd = Path(args.cwd).expanduser().resolve() if args.cwd else Path.cwd().resolve()
    if not cwd.exists() or not cwd.is_dir():
        print(f"heads: --cwd is not a directory: {cwd}", file=sys.stderr)
        return 2
    config_file = Path(args.config) if args.config else None
    try:
        config = Config.load(cwd=cwd, config_path=config_file)
        config.mode = _mode_from_args(args, config)
        if args.sandbox is not None:
            config.raw.setdefault("sandbox", {})["mode"] = args.sandbox
        if args.sandbox_network:
            config.raw.setdefault("sandbox", {})["network"] = True
        if args.sandbox_backend:
            config.raw.setdefault("sandbox", {})["backend"] = args.sandbox_backend
        if args.max_turns is not None:
            if args.max_turns < 1:
                raise ConfigError("--max-turns must be at least 1")
            config.raw.setdefault("agent", {})["max_turns"] = args.max_turns
        if args.no_color:
            config.raw.setdefault("ui", {})["color"] = False
    except ConfigError as exc:
        print(f"heads: {exc}", file=sys.stderr)
        return 2

    try:
        provider = _build_provider(config, args)
    except ConfigError as exc:
        print(f"heads: {exc}", file=sys.stderr)
        return 2

    if args.print_config:
        if isinstance(provider, RoutingProvider):
            routes = [
                {
                    "provider": route.settings.name,
                    "model": route.settings.model,
                    "credential": route.key_label or "none",
                }
                for route in provider.routes
            ]
        else:
            routes = [
                {
                    "provider": provider.settings.name,
                    "model": provider.settings.model,
                    "credential": provider.settings.api_key_env or "none",
                }
            ]
        payload = {
            "loaded_files": config.loaded_files,
            "provider": provider.settings.name,
            "model": provider.settings.model,
            "base_url": provider.settings.base_url,
            "tool_protocol": provider.settings.tool_protocol,
            "mode": config.mode,
            "api_key_present": bool(config.api_key(provider.settings)),
            "routing": {
                "enabled": config.routing_config().get("enabled", True) is not False,
                "routes": routes,
            },
            "config": config.redacted(),
        }
        print(json.dumps(payload, indent=2, ensure_ascii=False))
        return 0

    if args.list_models:
        try:
            models = provider.list_models()
        except ProviderError as exc:
            print(f"heads: {exc}", file=sys.stderr)
            return 1
        for model in models:
            print(model)
        return 0

    if args.ide:
        from .ide import IDEServer

        try:
            session = None
            requested = args.ide_session or args.resume
            if requested:
                session = Session.load(config.cwd, requested)
            elif args.continue_session:
                session = Session.latest(config.cwd)
            explicit = bool(args.provider or args.model or args.base_url or args.tool_protocol)
            server = IDEServer(
                config,
                mode=config.mode,
                session=session,
                provider=provider if (session is None or explicit) else None,
            )
        except SessionError as exc:
            print(f"heads: {exc}", file=sys.stderr)
            return 2
        except ConfigError as exc:
            print(f"heads: {exc}", file=sys.stderr)
            return 2
        return server.serve()

    prompt = " ".join(args.prompt).strip()
    if args.print_mode and not prompt:
        if sys.stdin.isatty():
            print("heads: -p requires a prompt argument or piped stdin", file=sys.stderr)
            return 2
        try:
            prompt = sys.stdin.read().strip()
        except OSError as exc:
            print(f"heads: cannot read stdin: {exc}", file=sys.stderr)
            return 2
        if not prompt:
            print("heads: empty prompt", file=sys.stderr)
            return 2

    try:
        images = _images_from_args(config, args)
    except ImageError as exc:
        print(f"heads: {exc}", file=sys.stderr)
        return 2

    try:
        if args.print_mode:
            return _headless(config, args, provider, config.mode, prompt, images)
        if not sys.stdin.isatty() or not sys.stdout.isatty():
            print("heads: interactive mode needs a TTY; use -p for headless mode", file=sys.stderr)
            return 2
        session = _select_session(config, args, provider)
        from .tui import HeadsApp

        app = HeadsApp(config, session, provider)
        return app.run(seed=prompt or None, images=images)
    except SessionError as exc:
        print(f"heads: {exc}", file=sys.stderr)
        return 2
    except ProviderError as exc:
        print(f"heads: {exc}", file=sys.stderr)
        return 1
    except ConfigError as exc:
        print(f"heads: {exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("\nheads: interrupted", file=sys.stderr)
        return 130
    except BrokenPipeError:
        return 0


if __name__ == "__main__":
    sys.exit(main())
