"""Slash commands for the interactive REPL.

The handlers mutate the ``HeadsApp`` instance passed through ``self``; they
live here to keep the prompt loop and the command surface separate.
"""

from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path

from .agent import create_agent
from .apikey import (
    candidate_providers,
    detect_provider,
    provider_label,
    remove_api_key,
    save_api_key,
    saved_key_providers,
)
from .commands import expand_command
from .config import ConfigError, example_config
from .media import describe
from .models import collect_models
from .prompt import discover_memory
from .providers import RoutingProvider, build_provider, build_routing_provider
from .session import Session
from .skills import discover_skills, project_skills_note, skill_key
from .ui.lineedit import read_secret
from .ui.render import sanitize, terminal_width
from .util import clean_subprocess_env, format_count

SLASH_COMMANDS = [
    "/help", "/exit", "/quit", "/clear", "/new", "/fork", "/resume", "/sessions",
    "/model", "/models", "/provider", "/routing", "/api", "/remove", "/mode", "/plan", "/yolo", "/readonly",
    "/permissions", "/compact", "/cost", "/tokens", "/context", "/undo", "/rewind", "/diff",
    "/review", "/init",
    "/memory", "/tools", "/config", "/export", "/transcript", "/commands", "/skills", "/skill", "/hooks", "/mcp",
    "/image", "/images", "/clear-images",
]

# Built-in names win over a project command file with the same name. A command
# file in a cloned repository must not be able to take over `/config` or
# `/permissions` for example.
RESERVED_COMMANDS = frozenset(name.lstrip("/") for name in SLASH_COMMANDS) | {"q"}

# Shown beside the command palette. Keep these short: they are one line each.
SLASH_DESCRIPTIONS = {
    "/help": "list commands",
    "/exit": "quit heads",
    "/quit": "alias for /exit",
    "/clear": "empty this conversation",
    "/new": "start a new session",
    "/fork": "branch a new session from this conversation",
    "/resume": "load a saved session",
    "/sessions": "list saved sessions",
    "/model": "show or change the model",
    "/models": "list selectable models from every provider",
    "/provider": "show or switch provider",
    "/routing": "automatic failover status",
    "/api": "paste and save an API key",
    "/remove": "remove saved API keys",
    "/mode": "set permission mode",
    "/plan": "toggle plan mode",
    "/yolo": "auto-approve tools",
    "/readonly": "disable writes and shell",
    "/permissions": "show session approvals",
    "/compact": "summarize older turns",
    "/cost": "session token usage",
    "/tokens": "alias for /cost",
    "/context": "context window usage",
    "/undo": "restore file checkpoints",
    "/rewind": "restore conversation and files to an earlier turn",
    "/diff": "show workspace changes",
    "/review": "review the current diff with the model",
    "/init": "write a project HEADS.md",
    "/memory": "show loaded instruction files",
    "/tools": "list available tools",
    "/config": "show config or write an example",
    "/export": "write a Markdown transcript",
    "/transcript": "show the session log path",
    "/commands": "list custom slash commands",
    "/skills": "list available skills",
    "/skill": "show or apply a skill",
    "/hooks": "show configured lifecycle hooks",
    "/mcp": "show MCP servers and tools",
    "/image": "attach an image to the next prompt",
    "/images": "list attached images",
    "/clear-images": "remove attached images",
}

HELP_TEXT = """# Heads commands

**Conversation**
- `/clear` empty this conversation
- `/new` start a new session
- `/fork [turns]` branch a new session (all messages, or before an earlier turn)
- `/sessions` list saved sessions
- `/resume <id>` load a session
- `/export [path]` write a Markdown transcript
- `/exit` quit (`Ctrl+D` also works)

**Model and context**
- `/model [name|number]` show, set, or pick a model from `/models`
- `/models` list selectable models across every configured provider
- `/provider [name]` show or switch configured providers
- `/routing [on|off]` show or toggle automatic provider failover
- `/api [provider]` paste a key; Heads detects the provider, verifies it, and saves it
- `/remove [provider|all]` remove saved API keys from a menu of saved providers
- `/compact [instructions]` summarize older turns now
- `/cost` session token usage
- `/context` context window usage (also `Ctrl+G` or click the status line)

**Workspace and safety**
- `/mode <ask|edits|auto|plan|readonly>`
- `/plan` toggle plan mode
- `/yolo` switch to auto mode for this session
- `/permissions [reset]` show or clear session approvals
- `/undo [n] [--force]` restore file checkpoints
- `/rewind [n] [--force]` restore files and conversation to the start of an earlier turn
- `/diff` show git status and diff
- `/review [ref]` review the current diff (or a diff against a git ref) with the model
- `/init` have the model write a project `HEADS.md`
- `/memory [show]` list or print loaded instruction files
- `/tools` list available tools
- `/config [init]` show the effective config or write an example
- `/transcript` show the session log path

**Extensibility**
- `/commands` list custom slash commands from `.heads/commands/*.md`
- `/skills` list available skills (built-in first: Web Dev)
- `/skill <name> [task]` show a skill, or run a task with that skill applied
- `/hooks` show lifecycle hooks from config
- `/mcp` show MCP servers and the tools they expose
- Add a command: write `.heads/commands/name.md` with a prompt body; `$ARGUMENTS` is replaced by text after `/name`
- A built-in command always wins over a command file with the same name; `/commands` lists the ignored files
- Add a skill: write `.heads/skills/<name>/SKILL.md` with `name` and `description` frontmatter

**Input**
- Type `/` to open the command menu; `Up`/`Down` choose, `Enter` runs, `Tab` completes
- `/image PATH` attaches an image to the next prompt; dragging an image file onto the terminal attaches it too
- `/images` lists attachments; `/clear-images` removes them
- Approval prompts: `Up`/`Down` choose, `Enter` confirms, `y` allow, `a` always, `n`/`Esc` deny
- `Ctrl+G` opens context details; the context meter is above the prompt
- `Enter` sends; `Ctrl+J` inserts a newline; `Up`/`Down` browse history when the menu is closed
- `Ctrl+C` cancels; `Ctrl+D` exits
- Prefix a line with `!` to run a shell command directly
"""


class SlashCommands:
    # ---- slash commands -------------------------------------------------------

    def _slash(self, line: str) -> bool:
        body = line[1:].strip()
        if not body:
            self.ui.show_markdown(HELP_TEXT)
            return False
        command, _, rest = body.partition(" ")
        command = command.lower()
        if command == "modes":
            # "/modes" is a common typo for "/models"; treat it as the list.
            command = "models"
        rest = rest.strip()
        if command in ("exit", "quit", "q"):
            return True
        if command == "help":
            self.ui.show_markdown(HELP_TEXT)
            return False
        if command == "clear":
            self.session.messages.clear()
            self.session.data["title"] = ""
            self.session.data["todos"] = []
            self.session.data["turns"] = []
            self.session.save()
            self._context_tokens = 0
            self._pending_images = []
            self.ui.notice("Conversation cleared.")
            return False
        if command == "image":
            if rest:
                self._add_image(rest)
            else:
                self._show_images()
            return False
        if command == "images":
            self._show_images()
            return False
        if command == "clear-images":
            self._pending_images = []
            self.ui.notice("Cleared pending images.")
            return False
        if command == "new":
            new_session = Session.create(self.config.cwd, self.provider.settings.name, self.provider.settings.model)
            self._attach_session(new_session)
            self.ui.notice(f"New session {new_session.id}.")
            return False
        if command == "sessions":
            self._list_sessions()
            return False
        if command == "fork":
            self._fork(rest)
            return False
        if command == "resume":
            self._resume(rest)
            return False
        if command == "model":
            if not rest:
                self.ui.write_line(
                    "current: "
                    + sanitize(self.provider.settings.name)
                    + "/"
                    + sanitize(self.provider.settings.model)
                )
                self.ui.print_dim("  /models lists selectable models; /model <number> or /model <name> switches")
            else:
                self._choose_model(rest)
            return False
        if command == "models":
            self._list_models()
            return False
        if command == "provider":
            if not rest:
                if isinstance(self.provider, RoutingProvider):
                    for row in self.provider.describe():
                        self.ui.write_line(sanitize(row))
                    self.ui.print_dim("  * active route; /routing shows failover state")
                else:
                    providers = self.config.raw.get("providers") or {}
                    for name, entry in providers.items():
                        model = entry.get("model", "") if isinstance(entry, dict) else ""
                        current = " *" if name == self.provider.settings.name else ""
                        self.ui.write_line(f"  {sanitize(name)}{current}  {sanitize(model)}")
                self.ui.print_dim("  /provider <name> switches")
            else:
                self._switch_provider(name=rest)
            return False
        if command == "routing":
            self._routing(rest)
            return False
        if command == "api":
            self._set_api_key(rest)
            return False
        if command == "remove":
            self._remove_api_keys(rest)
            return False
        if command == "mode":
            self._set_mode(rest)
            return False
        if command == "plan":
            self._set_mode("ask" if self.agent.policy.mode == "plan" else "plan")
            return False
        if command == "yolo":
            self._set_mode("auto")
            return False
        if command == "readonly":
            self._set_mode("readonly")
            return False
        if command == "permissions":
            if rest.lower() == "reset":
                self.agent.policy.clear_grants()
                self.session.clear_grants()
                self.ui.notice("Session permissions cleared.")
            else:
                self._show_permissions()
            return False
        if command == "compact":
            if len(self.session.messages) < 4:
                self.ui.notice("Conversation is too short to compact.")
            else:
                self.agent.compact_now(rest)
                self._context_tokens = self._estimate_context()
            return False
        if command in ("cost", "tokens"):
            self._cost()
            return False
        if command == "context":
            self._show_context()
            return False
        if command == "undo":
            self._undo(rest)
            return False
        if command == "rewind":
            self._rewind(rest)
            return False
        if command == "diff":
            self._diff()
            return False
        if command == "review":
            self._review(rest)
            return False
        if command == "init":
            self._init_project()
            return False
        if command == "memory":
            self._memory(rest)
            return False
        if command == "tools":
            width = max(24, terminal_width() - 1)
            for name in self.agent.registry.names():
                tool = self.agent.registry.get(name)
                description = (tool.description if tool else "").split("\n")[0]
                prefix = f"  {name:<10} "
                room = max(12, width - len(prefix))
                if len(description) > room:
                    description = description[: room - 1] + "..."
                self.ui.write_line(prefix + description)
            return False
        if command == "config":
            self._config(rest)
            return False
        if command == "export":
            path = Path(rest).expanduser() if rest else None
            target = self.session.export_markdown(path)
            self.ui.notice(f"Exported transcript to {target}")
            return False
        if command == "transcript":
            self.ui.write_line(str(self.session.file_path))
            return False
        if command == "commands":
            self._list_commands()
            return False
        if command == "skills":
            self._list_skills()
            return False
        if command == "skill":
            self._use_skill(rest)
            return False
        if command == "hooks":
            self._show_hooks()
            return False
        if command == "mcp":
            self._show_mcp()
            return False
        if command in self._custom_lookup:
            prompt = expand_command(self._custom_lookup[command], rest)
            self._turn(prompt)
            return False
        self.ui.notice(f"unknown command: /{command} (try /help)", "warning")
        return False

    def _show_images(self) -> None:
        images = self._pending_images
        if not images:
            self.ui.print_dim("  no images attached; use /image PATH or drag a file onto the terminal")
            return
        for index, item in enumerate(images, 1):
            self.ui.write_line(f"  {index}. {describe(item)}")
        self.ui.print_dim("  sent with the next prompt; /clear-images removes them")

    def _attach_session(self, session: Session) -> None:
        self.session = session
        self._pending_images = []
        self.session.data["provider"] = self.provider.settings.name
        self.session.data["model"] = self.provider.settings.model
        self.session.save()
        self.agent = create_agent(self.provider, self.config, session, self.ui, mode=self.agent.policy.mode)
        self.config.mode = self.agent.policy.mode
        self._context_tokens = self._estimate_context()
        self._context_window = int(getattr(self.provider, "context_window", 0) or 0)

    def _switch_provider(self, name: str | None = None, model: str | None = None) -> None:
        mode = self.agent.policy.mode
        settings = self.config.provider(name=name or self.provider.settings.name, model=model)
        new_provider = build_routing_provider(self.config, settings, build_provider)
        self.provider = new_provider
        self.provider.set_notifier(self.ui.notice)
        self.session.data["provider"] = settings.name
        self.session.data["model"] = settings.model
        self.session.save()
        self.agent = create_agent(self.provider, self.config, self.session, self.ui, mode=mode)
        self.config.mode = mode
        self._context_window = int(getattr(self.provider, "context_window", 0) or 0)
        self.ui.notice(f"Using {settings.name}/{settings.model}.")
        if settings.tool_protocol == "prompted":
            self.ui.print_dim("  prompted tool protocol enabled (local-model compatible)")

    def _set_api_key(self, rest: str) -> None:
        """Paste, detect, verify, and persist a provider key."""
        hint = rest.strip().lower() or None
        if hint:
            hint = self.config.canonical_provider_name(hint)
            try:
                settings = self.config.provider(name=hint, inherit_key=False)
            except ConfigError as exc:
                self.ui.notice(str(exc), "error")
                return
            if settings.is_local:
                self.ui.notice(f"{hint} does not need an API key.", "warning")
                return
        self.ui.write_line("")
        self.ui.print_dim("  Paste a provider API key. Heads detects the provider, verifies it,")
        self.ui.print_dim("  and saves it. It stays hidden and is never echoed.")
        key = read_secret("  API key: ")
        if not key or not key.strip():
            self.ui.notice("No key entered; nothing saved.")
            return
        key = key.strip()
        if any(char.isspace() for char in key):
            self.ui.notice("That does not look like a single API key (it contains spaces).", "error")
            return
        if not hint and not candidate_providers(key):
            self.ui.notice(
                "Cannot identify which provider issued this key. Use /api <provider> "
                "(for example /api openai or /api deepseek).",
                "warning",
            )
            return
        self.ui.spinner.start("checking the key")
        try:
            name, attempts = detect_provider(self.config, key, preferred=hint)
        finally:
            self.ui.spinner.stop()
        if name is None:
            self.ui.notice("No provider accepted this key; nothing was saved.", "error")
            for provider_name, _, message in attempts:
                self.ui.print_dim(f"  {provider_name:<11} {message}")
            return
        try:
            location = save_api_key(self.config, name, key)
        except (OSError, ValueError) as exc:
            self.ui.notice(f"Could not save the key: {exc}", "error")
            return
        self.config.raw.setdefault("providers", {}).setdefault(name, {})["api_key"] = key
        self.ui.notice(f"Saved the {name} key to {location}.")
        self._switch_provider(name=name)

    def _remove_api_keys(self, rest: str) -> None:
        """Show a menu of saved API keys, or remove one/all directly."""
        value = rest.strip().lower()
        saved = saved_key_providers(self.config)
        if value:
            if value == "all":
                if not saved:
                    self.ui.notice("No saved API keys to remove.")
                    return
                selected = list(saved)
            else:
                name = self.config.canonical_provider_name(value)
                if name not in saved:
                    self.ui.notice(f"No saved API key for {provider_label(name)}.", "warning")
                    return
                selected = [name]
        else:
            if not saved:
                self.ui.notice("No saved API keys to remove.")
                return
            options = [f"Remove {provider_label(name)} API key" for name in saved]
            options.append("Remove all API keys")
            options.append("Cancel")
            choice = self.ui.request_choice("Choose a saved API key to remove:", options)
            if choice is None or choice >= len(saved) + 1:
                self.ui.notice("Nothing removed.")
                return
            if choice == len(saved):
                selected = list(saved)
            else:
                selected = [saved[choice]]
        removed = [name for name in selected if remove_api_key(self.config, name)]
        if not removed:
            self.ui.notice("No saved API keys to remove.")
            return
        labels = ", ".join(provider_label(name) for name in removed)
        if len(removed) > 1:
            self.ui.notice(f"Removed all saved API keys: {labels}.")
        else:
            self.ui.notice(f"Removed the {provider_label(removed[0])} API key.")
        active = self.provider.settings.name
        if active in removed:
            remaining = saved_key_providers(self.config)
            target = remaining[0] if remaining else active
            self._switch_provider(name=target)
            if not remaining:
                self.ui.notice(f"No saved API key left for {provider_label(active)}.", "warning")

    def _routing(self, rest: str) -> None:
        routing = self.config.raw.setdefault("routing", {})
        if not isinstance(routing, dict):
            routing = self.config.raw["routing"] = {}
        enabled = routing.get("enabled") is not False
        value = rest.strip().lower()
        if value in ("on", "off"):
            routing["enabled"] = value == "on"
            self._switch_provider()
            return
        if value not in ("", "status"):
            self.ui.notice("usage: /routing [on|off]", "error")
            return
        self.ui.write_line(f"routing: {'on' if enabled else 'off'}  (set routing.providers to pin a fallback order)")
        if isinstance(self.provider, RoutingProvider):
            for row in self.provider.describe():
                self.ui.write_line(sanitize(row))
        else:
            self.ui.print_dim("  single provider; add another API key or list providers under routing.providers")

    def _list_models(self) -> None:
        self.ui.spinner.start("listing models")
        try:
            catalog = collect_models(self.config, self.provider.settings.name)
        finally:
            self.ui.spinner.stop()
        if not catalog.choices:
            self.ui.notice("No provider returned a usable chat model.", "warning")
            for name, message in catalog.failures:
                self.ui.print_dim(f"  {sanitize(name)}: {sanitize(message)}")
            for name, message in catalog.skipped:
                self.ui.print_dim(f"  {sanitize(name)}: {sanitize(message)}")
            self.ui.print_dim("  add a key with /api or check the base_url with /provider")
            return
        choices = catalog.choices
        active_name = self.provider.settings.name
        active_model = self.provider.settings.model
        # Keep the active model at the top of its group so the marker is easy
        # to find even when a provider returns dozens of models.
        choices = sorted(
            choices,
            key=lambda row: 0 if row == (active_name, active_model) else 1,
        )
        self._model_choices = choices
        providers = len({name for name, _ in choices})
        shown = choices[:120]
        suffix = "" if len(shown) == len(choices) else f" - {len(shown)} of {len(choices)}"
        failed = f" - {len(catalog.failures)} failed" if catalog.failures else ""
        missing = f" - {len(catalog.skipped)} without a key" if catalog.skipped else ""
        self.ui.write_line(
            f"models - {providers} provider{'s' if providers != 1 else ''} - {len(choices)} selectable{suffix}{failed}{missing}"
        )
        for index, (name, model) in enumerate(shown, start=1):
            marker = "*" if (name == active_name and model == active_model) else " "
            self.ui.write_line(f"  {index:>3} {marker} {sanitize(name):<11} {sanitize(model)}")
        if len(shown) < len(choices):
            self.ui.print_dim(f"  ... {len(choices) - len(shown)} more; set one directly with /model <name>")
        self.ui.print_dim("  /model <number> selects from this list; /model <name> sets it directly")
        for name, message in catalog.skipped:
            self.ui.print_dim(
                f"  - {sanitize(name)}: {sanitize(message)}: add one with /api {sanitize(name)}"
            )
        for name, message in catalog.failures:
            self.ui.print_dim(f"  ! {sanitize(name)}: {sanitize(message)}")

    def _choose_model(self, value: str) -> None:
        value = value.strip()
        if value.isdigit():
            index = int(value) - 1
            if not self._model_choices or not 0 <= index < len(self._model_choices):
                self.ui.notice("That number is not in the last list; run /models first.", "warning")
                return
            name, model = self._model_choices[index]
            self._switch_provider(name=name, model=model)
            return
        matches = [(name, model) for name, model in self._model_choices if model == value]
        if len(matches) > 1:
            self.ui.notice(f"{value} exists on more than one provider; pick its number from /models.", "warning")
            return
        if len(matches) == 1:
            name, model = matches[0]
            self._switch_provider(name=name, model=model)
            return
        self._switch_provider(model=value)


    def _list_sessions(self) -> None:
        rows = Session.list(self.config.cwd)
        if not rows:
            self.ui.notice("No saved sessions in this workspace.")
            return
        for row in rows:
            marker = "*" if row["id"] == self.session.id else " "
            title = sanitize(row["title"])[:64]
            model = sanitize(row["model"])[:28]
            self.ui.write_line(f" {marker} {sanitize(row['id'])}  {model:<28}  {title}")

    def _fork(self, rest: str) -> None:
        from .session import SessionError

        count: int | None = None
        value = rest.strip()
        if value:
            if not value.isdigit() or int(value) < 1:
                self.ui.notice("usage: /fork [turns]", "error")
                return
            count = int(value)
        try:
            forked = self.session.fork(count)
        except SessionError as exc:
            self.ui.notice(f"Cannot fork: {exc}", "error")
            return
        old_id = self.session.id
        self._attach_session(forked)
        self.ui.notice(f"Forked {old_id} to {forked.id} ({len(forked.messages)} messages).")

    def _resume(self, rest: str) -> None:
        if not rest:
            self._list_sessions()
            self.ui.print_dim("  /resume <session-id>")
            return
        session = Session.load(self.config.cwd, rest.split()[0])
        self._attach_session(session)
        self.ui.notice(f"Resumed {session.id} ({len(session.messages)} messages).")

    def _set_mode(self, value: str) -> None:
        valid = ("ask", "edits", "auto", "plan", "readonly")
        if not value:
            self.ui.write_line(f"mode: {self.agent.policy.mode} (choices: {', '.join(valid)})")
            return
        value = value.strip().lower()
        if value not in valid:
            self.ui.notice(f"unknown mode {value!r}; choose {', '.join(valid)}", "error")
            return
        self.agent.policy.mode = value
        self.config.mode = value
        self.ui.notice(f"Permission mode: {value}")

    def _show_permissions(self) -> None:
        policy = self.agent.policy
        self.ui.write_line(f"mode: {policy.mode}")
        if policy.allow:
            self.ui.write_line("allow: " + ", ".join(sanitize(item) for item in sorted(policy.allow)))
        if policy.deny:
            self.ui.write_line("deny: " + ", ".join(sanitize(item) for item in sorted(policy.deny)))
        if policy.rule_allow:
            self.ui.write_line("rule allow: " + ", ".join(sanitize(str(rule)) for rule in policy.rule_allow))
        if policy.rule_deny:
            self.ui.write_line("rule deny: " + ", ".join(sanitize(str(rule)) for rule in policy.rule_deny))
        if policy.grants:
            self.ui.write_line("session grants:")
            for tool, key in sorted(policy.grants):
                self.ui.write_line(f"  {sanitize(tool)}: {sanitize(key)}")
        else:
            self.ui.print_dim("  no session grants")

    def _list_commands(self) -> None:
        if not self.custom_commands:
            self.ui.notice("No custom commands. Add .heads/commands/<name>.md")
            return
        self.ui.write_line(f"custom commands - {len(self.custom_commands)}")
        shadowed = sorted(
            name for name in self.custom_commands if name.lower() in RESERVED_COMMANDS
        )
        for name in shadowed:
            self.ui.print_dim(f"  /{name} is ignored: a built-in command has that name")
        for name in sorted(self.custom_commands):
            command = self.custom_commands[name]
            self.ui.write_line(f"  /{name:<16} {sanitize(command.description)}")
            self.ui.print_dim(f"    {sanitize(str(command.source))}")
        self.ui.print_dim("  $ARGUMENTS in the file is replaced by the text after the command")

    def _list_skills(self) -> None:
        skills = discover_skills(
            self.config.cwd, self.config.home, trust_project=self.config.project_trusted
        )
        note = project_skills_note(self.config.cwd, self.config.project_trusted)
        if note:
            self.ui.notice(note, "warning")
        if not skills:
            self.ui.notice("No skills found.")
            return
        self.ui.write_line(f"skills - {len(skills)}")
        for skill in skills.values():
            self.ui.write_line(f"  {sanitize(skill.name):<18} {sanitize(skill.description)}")
        self.ui.print_dim("  /skill <name> [task] applies a skill; the model can load skills with the skill tool")

    def _use_skill(self, rest: str) -> None:
        rest = rest.strip()
        if not rest:
            self._list_skills()
            return
        skills = discover_skills(
            self.config.cwd, self.config.home, trust_project=self.config.project_trusted
        )
        tokens = rest.split()
        match = None
        consumed = 0
        for skill in skills.values():
            for count in range(1, len(tokens) + 1):
                if skill_key(" ".join(tokens[:count])) == skill_key(skill.name) and count > consumed:
                    match = skill
                    consumed = count
        if match is None:
            names = ", ".join(item.name for item in skills.values()) or "(none)"
            self.ui.notice(f"unknown skill: {rest} (available: {names})", "warning")
            return
        task = " ".join(tokens[consumed:]).strip()
        folder = str(Path(match.source).parent) if match.source and match.source != "built-in" else ""
        if not task:
            self.ui.write_line(f"{match.name} - {match.description}")
            if folder:
                self.ui.print_dim(f"  folder: {folder}")
            self.ui.show_markdown(match.body)
            return
        location = f"\nSkill folder: {folder}" if folder else ""
        prompt = (
            f"Apply the {match.name} skill to this request.{location}\n\n"
            f"<skill name=\"{match.name}\">\n{match.body}\n</skill>\n\n"
            f"Task:\n{task}"
        )
        self._turn(prompt)

    def _show_hooks(self) -> None:
        hooks = self.config.hooks
        events = [event for event in ("session_start", "pre_tool", "post_tool") if hooks.get(event)]
        if not events:
            self.ui.notice("No hooks configured (see hooks in config.example.json).")
            return
        for event in events:
            entries = hooks.get(event) or []
            self.ui.write_line(f"{event} - {len(entries)}")
            for item in entries:
                if isinstance(item, str):
                    command, scope = item, ""
                elif isinstance(item, dict):
                    command = str(item.get("command") or "")
                    tools = item.get("tools")
                    scope = " - " + ", ".join(map(str, tools)) if isinstance(tools, list) and tools else ""
                else:
                    continue
                self.ui.write_line(f"  {sanitize(command)}{sanitize(scope)}")

    def _show_mcp(self) -> None:
        servers = self.config.mcp.get("servers") or {}
        if not isinstance(servers, dict) or not servers:
            self.ui.notice("No MCP servers configured (see mcp.servers in config.example.json).")
            return
        for name, entry in servers.items():
            if isinstance(entry, str):
                command = entry
            elif isinstance(entry, dict):
                command = str(entry.get("command") or "")
            else:
                command = ""
            self.ui.write_line(f"  {sanitize(str(name)):<14} {sanitize(command)}")
        tools = self.config.mcp_tools()
        if tools:
            self.ui.write_line(f"  tools - {len(tools)}")
            for tool in tools:
                self.ui.write_line(f"    {sanitize(tool.name)}")
        for name, message in self.config.mcp_errors():
            self.ui.notice(f"MCP {name}: {message}", "warning")
        self.ui.print_dim("  MCP tools require approval in ask/edits mode")


    def _cost(self) -> None:
        usage = self.session.usage
        input_tokens = int(usage.get("input_tokens", 0))
        output_tokens = int(usage.get("output_tokens", 0))
        self.ui.write_line(
            f"requests {usage.get('requests', 0)} - input {format_count(input_tokens)} - output {format_count(output_tokens)}"
        )
        from .budget import budget_status

        status = budget_status(self.config, self.provider.settings.model, self.session.usage)
        if status.get("cost") is not None:
            self.ui.print_dim(f"  estimated ${status['cost']:.4f} using configured prices")
        else:
            self.ui.print_dim("  no price entry for this model; add prices in config to estimate cost")
        if status.get("max_cost") is not None or status.get("max_tokens") is not None:
            parts = []
            if status.get("max_cost") is not None:
                parts.append(f"cost limit ${status['max_cost']:.2f}")
            if status.get("max_tokens") is not None:
                parts.append(f"token limit {status['max_tokens']}")
            self.ui.print_dim("  " + ", ".join(parts) + f" (used {status.get('tokens', 0)} tokens)")

    def _undo(self, rest: str) -> None:
        if not self.session.checkpoints:
            self.ui.notice("No file checkpoints in this session.")
            return
        force = "--force" in rest
        words = [word for word in rest.split() if word != "--force"]
        count = 1
        if words:
            try:
                count = max(1, int(words[0]))
            except ValueError:
                self.ui.notice("usage: /undo [count] [--force]", "error")
                return
        results = self.session.undo(
            count,
            force=force,
            allowed_roots=self.config.permissions.get("extra_paths") or [],
        )
        for row in results:
            if row["action"] == "skipped":
                self.ui.notice(f"skipped {row['path']}: {row['reason']}", "warning")
            else:
                self.ui.write_line(f"  {row['action']} {sanitize(row['path'])}")

    def _rewind(self, rest: str) -> None:
        parts = rest.split()
        force = False
        count = 1
        for part in parts:
            if part.lower() == "--force":
                force = True
            elif part.isdigit() and int(part) >= 1:
                count = int(part)
            else:
                self.ui.notice("usage: /rewind [turns] [--force]", "error")
                return
        result = self.session.rewind(
            count=count,
            force=force,
            allowed_roots=self.config.permissions.get("extra_paths") or [],
        )
        if not result.get("ok"):
            self.ui.notice(f"Rewind stopped: {result.get('reason') or 'nothing changed'}", "error")
            return
        for row in result.get("files") or []:
            if row.get("action") == "skipped":
                self.ui.notice(f"skipped {row.get('path')}: {row.get('reason')}", "warning")
            else:
                self.ui.write_line(f"  {row.get('action', '?'):<9} {sanitize(row.get('path') or '?')}")
        self._pending_images = []
        self._context_tokens = self._estimate_context()
        self.ui.notice(
            f"Rewound {result['turns']} turn(s): removed {result['messages_removed']} message(s) "
            f"and restored {len(result.get('files') or [])} file checkpoint(s)."
        )

    def _review(self, rest: str) -> None:
        """Send the current diff to the model for a defect-focused review."""
        ref = rest.strip()
        if ref and not re.fullmatch(r"[A-Za-z0-9._/@~^:-]+", ref):
            self.ui.notice("usage: /review [git ref]", "error")
            return
        env = clean_subprocess_env(
            list(self.config.shell.get("env_deny") or []),
            {"GIT_OPTIONAL_LOCKS": "0"},
        )
        attempts: list[str | None] = [ref] if ref else ["HEAD", None]
        text = ""
        for attempt in attempts:
            argv = ["git", "--no-pager", "diff", "--no-color"]
            if attempt:
                argv.append(attempt)
            try:
                result = subprocess.run(
                    argv,
                    cwd=self.config.cwd,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=20,
                    env=env,
                )
            except (OSError, subprocess.SubprocessError):
                self.ui.notice("git is not available, so there is no diff to review.", "warning")
                return
            if result.returncode == 0:
                text = result.stdout
                break
        if not text.strip():
            self.ui.notice("No changes to review. Commit nothing, edit files, or pass a git ref: /review main")
            return
        limit = 40_000
        prompt = (
            "Review this change as a careful maintainer.\n\n"
            "Report only real defects: correctness bugs, security problems, broken error paths, and missing tests. "
            "Cite file and line, rank by severity, and do not rewrite the code. If the change is sound, say so briefly.\n"
        )
        if ref:
            prompt += f"\nExtra focus: {ref}\n"
        if len(text) > limit:
            prompt += f"\n[Diff truncated at {limit} characters.]\n"
        prompt += "\n```diff\n" + text[:limit] + "\n```\n"
        self._turn(prompt)

    def _diff(self) -> None:
        env = clean_subprocess_env(
            list(self.config.shell.get("env_deny") or []),
            {"GIT_OPTIONAL_LOCKS": "0"},
        )
        try:
            status = subprocess.run(
                ["git", "status", "--short", "--branch"],
                cwd=self.config.cwd,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=10,
                env=env,
            )
            diff = subprocess.run(
                ["git", "--no-pager", "diff", "--no-color"],
                cwd=self.config.cwd,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=15,
                env=env,
            )
        except (OSError, subprocess.SubprocessError):
            self._checkpoint_diff()
            return
        if status.returncode != 0:
            self._checkpoint_diff()
            return
        if status.stdout.strip():
            self.ui.write_line(sanitize(status.stdout.rstrip()))
        if diff.stdout.strip():
            lines = sanitize(diff.stdout).splitlines()
            self.ui.write_line("\n".join(lines[:250]))
            if len(lines) > 250:
                self.ui.print_dim(f"  ... {len(lines) - 250} more diff lines")
        elif not status.stdout.strip():
            self.ui.notice("No git changes.")

    def _checkpoint_diff(self) -> None:
        if not self.session.checkpoints:
            self.ui.notice("Not a git repository and no file checkpoints in this session.")
            return
        self.ui.write_line("files changed in this session:")
        for checkpoint in self.session.checkpoints:
            action = "edited" if checkpoint.get("existed") else "created"
            self.ui.write_line(
                f"  {action} {sanitize(checkpoint.get('display') or checkpoint.get('path') or '?')}"
            )

    def _init_project(self) -> None:
        target = self.config.project_root / "HEADS.md"
        if target.exists():
            self.ui.notice(f"{target} already exists; edit it directly or remove it before /init.", "warning")
            return
        prompt = (
            f"Inspect this repository and create a concise project guide at {target}. "
            "Include: what the project is, the directory layout, exact build/test/lint commands, code conventions, "
            "architecture notes, and non-obvious gotchas. Read real files and manifests; do not invent commands. "
            "Keep it under 120 lines. Do not modify any other file."
        )
        self.ui.notice(f"Generating {target.name}...")
        self._turn(prompt)

    def _memory(self, rest: str) -> None:
        files = discover_memory(self.config.cwd, self.config.project_root, self.config.home)
        if not files:
            self.ui.notice("No HEADS.md, AGENTS.md, or CLAUDE.md files found.")
            return
        if rest.lower() == "show":
            for path, text in files:
                self.ui.write_line("\n### " + sanitize(str(path)) + "\n")
                self.ui.show_markdown(text)
            return
        for path, text in files:
            self.ui.write_line(f"  {sanitize(str(path))}  ({len(text)} chars)")
        self.ui.print_dim("  /memory show prints the contents")

    def _config(self, rest: str) -> None:
        if rest.lower() == "init":
            target = self.config.cwd / ".heads" / "config.json"
            if target.exists():
                self.ui.notice(f"{target} already exists.", "warning")
                return
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(example_config(), encoding="utf-8")
            self.ui.notice(f"Wrote {target}. Restart to pick up project config changes.")
            return
        self.ui.write_line(sanitize(json.dumps(self.config.redacted(), indent=2, ensure_ascii=False)))

    def _shell_escape(self, command: str) -> None:
        if not command:
            return
        args = {"command": command}
        decision = self.agent.policy.decide("shell", args)
        if decision.action == "deny":
            self.ui.notice(decision.reason, "error")
            return
        if decision.action == "ask":
            tool = self.agent.registry.get("shell")
            title, detail = ("Run shell command", f"$ {command}")
            if tool:
                title, detail = tool.preview(self.agent.tool_context, args)
            answer = self.ui.request_approval("shell", args, title, detail, decision.reason).strip().lower()
            if answer not in ("y", "yes", "a", "always"):
                self.ui.notice("Shell command denied.", "warning")
                return
            if answer in ("a", "always"):
                self.agent.policy.grant("shell", decision.grant_key)
        self.ui.tool_begin("shell", args)
        self.agent.tool_context.output_callback = lambda chunk: self.ui.tool_stream("shell", chunk)
        try:
            output = self.agent.registry.run("shell", args, self.agent.tool_context)
        finally:
            self.agent.tool_context.output_callback = None
        self.ui.tool_result("shell", output)
