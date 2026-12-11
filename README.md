<p align="center">
  <img src="heads-logo.svg" width="160" alt="Heads CLI logo">
</p>

# Heads CLI

Heads is a local-first terminal coding agent. It reads and edits files, runs commands, keeps a task plan, and delegates independent investigations to read-only subagents. It connects to Anthropic, OpenAI, Grok (xAI), OpenRouter, Groq, Google AI Studio, Qwen (DashScope), and GLM (Z.AI), plus local servers such as Ollama, LM Studio, and llama.cpp.

The runtime is Python 3.10+ with no third-party dependencies.

## Install

```bash
cd heads-cli
python -m pip install -e .
heads --version
```

You can also run it without installing:

```bash
python -m heads --help
```

## Quick start

```bash
# OpenAI
export OPENAI_API_KEY=...          # PowerShell: $env:OPENAI_API_KEY = "..."
heads

# Anthropic
export ANTHROPIC_API_KEY=...
heads --provider anthropic --model claude-sonnet-4-5

# Grok, Groq, Google, Qwen, GLM, OpenRouter
heads --provider grok          # XAI_API_KEY
heads --provider groq          # GROQ_API_KEY
heads --provider google        # GEMINI_API_KEY or GOOGLE_API_KEY
heads --provider qwen          # DASHSCOPE_API_KEY
heads --provider glm           # ZAI_API_KEY
heads --provider openrouter    # OPENROUTER_API_KEY

# Ollama or LM Studio
heads --provider ollama --model qwen2.5-coder:7b
heads --provider lmstudio --model local-model

# No key exported yet? Run /api inside the REPL and paste it once.
# Heads detects the provider, verifies the key, and saves it.
heads
# > /api

# One headless prompt
heads -p "run the tests and fix the first failure" --yolo

# Machine-readable headless result
heads --json -p "summarize the architecture"
```

Configuration is layered from built-in defaults, `~/.heads/config.json`, the nearest `.heads/config.json`, an explicit `--config` file, `HEADS_*` environment variables, and CLI flags. Create a starter project config with `/config init` inside the REPL or copy [`config.example.json`](config.example.json).

Interactive sessions open with the Heads infinity mark rendered in block characters. Set `ui.logo` to `false` for the compact text banner, or run in a terminal too narrow for the mark and Heads falls back automatically.

## What it can do

- **Read and edit files.** `read`, `write`, `edit`, `multi_edit`, `notebook_edit`, `glob`, `grep`, and `list_dir` are path-confined and ignore common build/vendor directories. `multi_edit` applies several edits across files after validating all of them.
- **See images.** `view_image` attaches a local PNG, JPEG, GIF, or WebP to the conversation, so the model can look at a screenshot or mockup it made.
- **Check the code.** `diagnostics` runs the installed checker (ruff or Python syntax, `node --check`, `tsc --noEmit`, `cargo check`, `go vet`) and returns the real output.
- **Work in the background.** `shell_background` starts a long command and returns a job id; `shell_output` reads new output and `shell_kill` stops the job and its children.
- **Ask one question.** `ask_user` asks the user, with short options when the answer is a choice, instead of guessing.
- **Run commands.** `shell` streams real stdout/stderr into the terminal as the process produces it, with a timeout and bounded output.
- **Open things.** `open` hands a file, folder, http(s) URL, or installed application to the desktop's default handler. It asks for approval, is denied in `plan`/`readonly`, and returns at once instead of waiting for the app to close.
- **Plan and delegate.** `todo_write` maintains a visible plan. For broad requests the model can split independent investigations into one `task` call with up to six subagents, then synthesize their reports. Subagents are read-only by default; `allow_edits=true` lets them change files, but they never run shell commands.
- **Look things up.** `web_fetch` turns a URL into readable text and `web_search` finds pages through DuckDuckGo, so the model can check current docs instead of guessing. Private and loopback addresses are refused by default.
- **Extend it.** Markdown slash commands, lifecycle hooks, and MCP servers let you add prompts, automation, and external tools without changing Heads.
- **Show real work.** File writes and edits display the actual computed diff before it is applied; shell output and subagent progress are streamed live. No canned activity feed.
- **Persist sessions.** Transcripts, token usage, approvals, and file checkpoints live under `.heads/`. `/undo` restores exact bytes, and refuses to overwrite files that changed after the checkpoint unless forced.
- **Stay inside context.** Old turns are summarized automatically as the context window fills, with recent turns and user intent preserved.

## Providers

Heads ships with entries for these endpoints:

| Provider | `--provider` | Credential | Default model |
| --- | --- | --- | --- |
| Anthropic | `anthropic` | `ANTHROPIC_API_KEY` | `claude-sonnet-4-5` |
| OpenAI | `openai` | `OPENAI_API_KEY` | `gpt-4o-mini` |
| Grok (xAI) | `grok` | `XAI_API_KEY` or `GROK_API_KEY` | `grok-4` |
| OpenRouter | `openrouter` | `OPENROUTER_API_KEY` | `openai/gpt-4o-mini` |
| Groq | `groq` | `GROQ_API_KEY` | `openai/gpt-oss-120b` |
| Google AI Studio | `google` | `GEMINI_API_KEY` or `GOOGLE_API_KEY` | `gemini-2.5-flash` |
| Qwen (DashScope) | `qwen` | `DASHSCOPE_API_KEY` or `QWEN_API_KEY` | `qwen3-coder-plus` |
| GLM (Z.AI) | `glm` | `ZAI_API_KEY`, `ZHIPU_API_KEY`, or `GLM_API_KEY` | `glm-4.6` |
| Ollama | `ollama` | none | first loaded model, `qwen2.5-coder:7b` by default |
| LM Studio | `lmstudio` | none | first loaded model |
| llama.cpp server | `llamacpp` | none | first loaded model |

Common aliases work too: `claude`, `xai`, `gemini`, `google-ai-studio`, `dashscope`, `zai`, `zhipu`, and `lm-studio`.

Anthropic uses the Messages API. Every other hosted provider uses its OpenAI-compatible endpoint. Provider entries support `base_url`, `model`, `api_key`, `api_key_env`, `api_key_envs`, `api_keys`, `headers`, `timeout`, `context_window`, `max_tokens`, `max_tokens_field`, `stream_usage`, `tool_protocol`, and `prompt_cache`. Set `api_key_env` to `""` for an endpoint that needs no authentication. `prompt_cache` applies to Anthropic only; other providers ignore it.

### Add a key with `/api`

If no key is exported, run `/api` inside the REPL. Heads shows a hidden prompt, then:

1. Identifies the issuer from the key format — Anthropic (`sk-ant-`), OpenRouter (`sk-or-`), Groq (`gsk_`), Grok (`xai-`), Google (`AIza`), OpenAI project keys, or GLM's dotted format.
2. Verifies the key with one cheap request to that provider, so a mistyped or revoked key fails right away instead of on your first prompt. A bare `sk-` key is checked against both OpenAI and DashScope.
3. Saves it to `~/.heads/config.json` under `providers.<name>.api_key` (owner-readable only on POSIX) and switches to that provider.

```text
> /api
  Paste a key for OpenAI, Anthropic, Grok, OpenRouter, Groq,
  Google AI Studio, Qwen, or GLM. It stays hidden and is never echoed.
  API key: ********
  · Saved the anthropic key to C:\Users\you\.heads\config.json.
  · Using anthropic/claude-sonnet-4-5.
```

The key is read with echo disabled and bypasses the line editor, so it never enters `history.json` or a session transcript; `/config` redacts it. Pass a provider name (`/api anthropic`) to skip detection when you already know which service issued it. On shared machines, environment variables are still the safer option; a saved `api_key` takes precedence over `api_key_env`.

### Automatic failover

Routing is on by default. If the active provider fails before it has streamed any text, Heads tries the next usable credential, then the next configured provider. This covers rejected keys, rate limits, timeouts, outages, and unreachable local servers.

- **Multiple keys for one provider** are tried before moving to another provider. Define them as `providers.<name>.api_keys` or point `api_key_envs` at several environment variables.
- **A successful provider stays active** for the rest of the session, so a recovered primary is not retried on every turn.
- **Bad credentials cool down for 15 minutes**; transient failures cool down briefly. The next user turn retries transient failures immediately.
- **Streaming is never duplicated.** If a provider fails after producing visible text, Heads reports the error instead of replaying the answer with another model.
- **Providers are grouped by tool protocol.** Native and prompted endpoints do not switch into each other during a request.
- **Failover is visible.** The REPL prints which provider failed and which one took over. `/provider` and `/routing` show the active route and cooldowns.

To pin an order, list providers explicitly. To opt out, set `routing.enabled` to `false`:

```json
{
  "provider": "openai",
  "routing": {
    "enabled": true,
    "providers": ["anthropic", "groq", "openrouter"],
    "cooldown": 120,
    "auth_cooldown": 900,
    "max_attempts": 8
  },
  "providers": {
    "openai": {
      "api_keys": ["sk-primary", "sk-backup"]
    },
    "anthropic": {
      "api_key_env": "ANTHROPIC_API_KEY"
    }
  }
}
```

When `routing.providers` is empty, any other configured provider with a credential of its own becomes a fallback. Local endpoints are not probed unless you list them. Because failover sends the same conversation to the next provider, only export keys for services you are comfortable using.

### Tool protocols

Cloud and capable local models use `native` function calling. Smaller local models can use `prompted` tools, where the model emits:

```text
<tool_call>{"name": "read", "arguments": {"path": "src/main.py"}}</tool_call>
```

Select it with `--tool-protocol prompted` or in provider config. The two protocols never mix within a single failover group.

## Permission modes

| Mode | Behavior |
| --- | --- |
| `ask` (default) | Reads are allowed; writes, edits, and shell commands require approval |
| `edits` | File edits are auto-approved; shell still asks |
| `auto` (`--yolo`) | Everything is auto-approved except hard-blocked destructive commands and paths outside the workspace |
| `plan` | Read-only; produces analysis and a plan |
| `readonly` | Read-only; writes and shell are denied |

When a tool needs approval, the prompt shows the tool, a real preview (the exact diff for edits, the full command for shell), and the reason. Pick with `↑`/`↓` (or `j`/`k`), confirm with `Enter`, or use the one-key shortcuts: `y` allow once, `a` always allow, `n` or `Esc` deny. An `always` grant is scoped to the exact file path or exact command and persists in the session. `/permissions reset` clears grants.

Paths outside the workspace are not silently refused. A write, edit, read, or shell `workdir` that leaves the workspace asks for approval first, even in `auto` mode; `always` keeps that exact location available for the rest of the session, and `yes` covers only that call. `plan` and `readonly` still deny outside writes.

If stdin is not a TTY, approval requests are denied rather than blocking.

Hard-blocked patterns include recursive root/home deletes, disk formatting, fork bombs, shutdown, force pushes, destructive `git clean`/`reset --hard`, and piping downloads into a shell or interpreter. These are guardrails against mistakes and common prompt-injection payloads.

### Permission rules

Modes are a coarse switch. For finer control, add pattern rules under `permissions.rules`. A rule is a tool name, optionally with a specifier in parentheses. A shell rule matches a command prefix (`:*`); a file rule matches a workspace-relative glob.

```json
{
  "permissions": {
    "rules": {
      "allow": ["Bash(git status:*)", "Bash(pytest:*)", "Edit(src/**)", "Read"],
      "deny": ["Bash(git push:*)", "Edit(.git/**)"]
    }
  }
}
```

Deny rules are a hard boundary: they win over `auto` mode, allowlists, and earlier session grants. Allow rules let a call skip the approval prompt (and can explicitly allow an outside path). Protected paths and dangerous-command patterns still apply first.

## Sandbox

Shell commands can run inside an OS-level sandbox. The policy is deliberately
small: reads are allowed, writes are limited to the workspace or temp, and
network access is off unless enabled.

```bash
heads --sandbox                  # writes workspace + temp
heads --sandbox read-only        # writes temp only
heads --sandbox --sandbox-network
heads --sandbox --sandbox-backend native
heads --no-sandbox               # override a config file for this run
```

In the REPL, `/sandbox` shows the current policy; `/sandbox on`, `/sandbox
read-only`, `/sandbox network on`, `/sandbox backend native`, and `/sandbox off`
change it for the session. The same fields live in `config.json`:

```json
{
  "sandbox": {
    "mode": "workspace",
    "network": false,
    "backend": "auto",
    "allow_write": [".cache"],
    "docker_image": "debian:stable-slim"
  }
}
```

| Platform | Backend | Notes |
| --- | --- | --- |
| Windows | `native` | Heads' own sandbox. No admin rights, no WSL, no Docker. Writes are confined. Network is not blocked. Shell is `cmd.exe`. |
| Windows | `docker` | Requires Docker Desktop and a running daemon. Blocks network. |
| Windows | `wsl` | Default WSL distro with bubblewrap. Blocks network. |
| Linux | `bwrap` | Recommended; uses user namespaces |
| macOS | `seatbelt` | Built in, deprecated by Apple but functional |

`backend: "auto"` picks `native` on Windows, then Docker, then WSL with
bubblewrap. On Linux it picks bubblewrap, and Seatbelt on macOS. If the backend
is missing, shell calls fail closed with an explanation; they never fall back to
running unsandboxed. `allow_write` extends the writable set inside the sandbox.
`network: true` is needed for package installs and remote builds.

### Native Windows backend

`native` needs no administrator. Heads starts each command with a
write-restricted token that carries the `WRITE RESTRICTED` SID
(`S-1-5-33`). Windows checks a write twice: once with your normal SIDs, once
with that SID. Heads adds an access rule for the SID only to the workspace,
the `allow_write` paths, and the temp directory, then removes the rule when
the command ends. Reads use your normal access, so the toolchain and system
files stay readable.

Two limits:

- **Network is not blocked.** Without an administrator firewall rule this
token cannot stop sockets. The status line says `network not restricted`. Use
`docker` or `wsl` when network isolation is required.
- **Reads are not confined.** The command can read every file you can read,
including credentials outside the workspace. This backend confines writes.

The command runs in the same kind of shell as a normal command (PowerShell when
available, `cmd` otherwise), so Windows syntax works as usual. The token also
drops every privilege except `SeChangeNotifyPrivilege` and makes
`BUILTIN\Administrators` deny-only. An elevated session therefore cannot use
debug or take-ownership rights inside the sandbox.

The `WRITE RESTRICTED` SID is added to the window station and desktop for the
duration of a command and then removed, because Windows needs it to start the
program. The workspace rule stays after a run: it is inert for every process
that does not carry the SID, and keeping it means a long command never blocks
another one. A run in read-only mode clears the workspace rule first. A program
that needs a named shared memory section (some MSYS2 tools from a Git Bash
`usr/bin`, for example) may fail inside the token. Programs in `System32`,
Python, and Git for Windows work.

Docker and WSL run the command with `sh -lc`, so Windows PowerShell syntax does
not apply in those backends. The sandbox covers the Linux view of the
filesystem; mount or image the toolchain you need. WSL interop is disabled in
the sandbox so a Windows executable cannot escape the namespace. File tools are
not routed through the OS sandbox; they are already confined by the permission
policy and modes.

## Web access

`web_fetch` and `web_search` are read-only tools. Fetching is enabled by default; configure it under `web`:

```json
{
  "web": {
    "enabled": true,
    "fetch": true,
    "search": true,
    "timeout": 20,
    "max_bytes": 2000000,
    "allow_local": false
  }
}
```

`allow_local` is off by default so a prompt-injected page cannot make `web_fetch` probe your machine or local network. Page text is treated as untrusted data and stripped of terminal control characters before display.

## Custom commands, hooks, and MCP

Custom slash commands are Markdown files in `.heads/commands/` (project) or `~/.heads/commands/` (user). The filename is the command; a short frontmatter block can set a description, and `$ARGUMENTS` is replaced by the text typed after the command:

```markdown
---
description: Review the current diff
---
Review these changes for correctness and missing tests:
$ARGUMENTS
```

Hooks are shell commands declared under `hooks`. Each entry can be a string or `{"command": ..., "tools": [...]}`. A non-zero `pre_tool` hook blocks the call; `post_tool` output is added to the tool result. Hooks receive `HEADS_EVENT`, `HEADS_TOOL`, and `HEADS_ARGS` (JSON) with a scrubbed environment and a timeout.

```json
{
  "hooks": {
    "session_start": ["git status --short"],
    "pre_tool": [{"command": "python tools/lint_changed.py", "tools": ["write", "edit"]}],
    "post_tool": []
  }
}
```

MCP servers are opt-in. Heads starts each configured server over stdio, performs the MCP handshake, and exposes its tools as `mcp__<server>__<tool>`:

```json
{
  "mcp": {
    "timeout": 30,
    "servers": {
      "fs": {"command": "npx", "args": ["-y", "@modelcontextprotocol/server-filesystem", "."]}
    }
  }
}
```

Use `/commands`, `/hooks`, and `/mcp` to inspect what is loaded. MCP tools require approval in `ask`/`edits` mode, are auto-approved in `auto`, and are denied in `plan`/`readonly`.


## Editor integration

`heads --ide` runs a JSON-RPC 2.0 bridge over stdin/stdout for editors. The
shipped client is a VS Code extension in [`editors/vscode`](editors/vscode); the
protocol is documented in [`editors/README.md`](editors/README.md) and is
suitable for other editors.

```bash
cd editors/vscode
npx --yes @vscode/vsce package --allow-missing-repository
code --install-extension heads-vscode-1.0.0.vsix
```

Open the Heads panel in the activity bar. The extension starts the bridge in the
workspace, streams model text and real tool output, shows the exact diff or
command before an approval, and attaches the active file, selection, and
diagnostics as labeled untrusted context. Model and permission-mode pickers,
session resume, and stop are available from the panel and the Command Palette.
The Image button, clipboard paste, and drag-and-drop attach screenshots to the
next message; thumbnails are previewed before sending.

The bridge keeps stdout protocol-only, sanitizes all text, caps tool arguments,
and treats editor context as data rather than instructions. Cancelling a turn
interrupts streaming, resolves pending approvals as denied, and kills a running
shell process tree. Pass `--ide-session ID` or combine `--ide` with `--resume`
to open a saved transcript. Only one turn runs per process; a second prompt is
rejected until the first finishes.

## Interactive UI

Model text is streamed token by token as the provider sends it; partial lines redraw in place instead of appearing in one block when the response finishes. Each turn ends with a compact usage line such as `1 tool · 6.4k tokens · 2.8s · 42 tok/s`. The rate is completion tokens divided by time spent inside provider streams, so tool execution does not distort it.

A context meter sits at the right of the line above the prompt:

```text
                                              ctx 12.4K/128K · 10%
❯
```

`Ctrl+G`, `/context`, or a left click on that line opens a breakdown of prompt tokens, completion tokens, window size, message count, and the active model. Mouse reporting is enabled only while the prompt is active; set `ui.mouse` to `false` (or `HEADS_NO_MOUSE=1`) to keep click-drag text selection working without Shift.

Some terminals render each write on a new line instead of moving the cursor, so a live redraw would repeat text. Heads detects the Freebuff Desktop terminal panel and switches to plain mode there: every line is printed once, with no spinner, no context meter, and the compact banner. Force it with `ui.redraw` (`auto` by default, or `true`/`false`) or `HEADS_NO_ANIMATION=1`.

## Images

Attach screenshots, diagrams, or UI mockups to a prompt. Heads accepts PNG,
JPEG, GIF, and WebP up to 4 MB each and 12 MB per message.

```bash
heads --image shot.png "why is this layout broken?"
heads -p --image before.png --image after.png "what changed?"
```

In the interactive UI, type `/image PATH` or drag an image file onto the
terminal; the next prompt sends it. `/images` lists what is queued and
`/clear-images` removes it. In the VS Code panel, use the Image button, paste
from the clipboard, or drop a file onto the chat.

Attachments are stored with the user message in the session transcript as
base64 with a media type, converted to each provider's native image block at
request time, and counted against the context meter. The token estimate uses a
conservative fixed cost per image; providers report the real usage. Text-only
models reject image requests with the provider's own error.

## Subagents

The `task` tool creates fresh, read-only agents with their own context. They can search and read the workspace but cannot edit files or run shell commands. This keeps broad exploration out of the main context:

```json
{
  "tasks": [
    {"description": "trace request handling", "prompt": "Find the HTTP entry points and trace how a request reaches the database. Return exact paths, symbols, and line numbers."},
    {"description": "audit test coverage", "prompt": "List the test files for the auth package and identify untested public functions. Return exact paths and evidence."}
  ]
}
```

The main agent reads the reports, checks disputed claims, and performs all edits. Subagent reports are capped to keep one investigation from flooding the context.

## Common commands

| Command | Purpose |
| --- | --- |
| `heads` | Start the interactive REPL |
| `heads "prompt"` | Start with an initial request |
| `heads -p "..."` | Headless: print the final answer |
| `--image PATH` | Attach an image (repeatable) to the prompt |
| `heads --json -p "..."` | Headless JSON with usage, tool counts, and errors |
| `--resume ID`, `-c` | Resume a saved or the most recent session |
| `--list-models` | List models exposed by the configured endpoint |
| `--print-config` | Print effective config with secrets redacted |
| `--ide` | Editor bridge: JSON-RPC 2.0 over stdin/stdout |
| `/help`, `/mode`, `/model`, `/provider`, `/routing` | REPL help, model/provider switching, failover status |
| `/context` | Context window usage; also `Ctrl+G` or click the meter |
| `/models` | List selectable models from every configured provider, numbered for `/model <n>` |
| `/api [provider]` | Paste a key; detect the provider, verify, save, and switch |
| `/undo [count] [--force]` | Restore file checkpoints |
| `/sandbox [on\|off\|read-only\|network on\|off]` | Show or change OS sandboxing for shell commands |
| `/commands`, `/hooks`, `/mcp` | Inspect custom commands, lifecycle hooks, and MCP servers |
| `/diff`, `/cost`, `/compact`, `/memory` | Inspect changes, usage, context, and project instructions |

Run `heads --help` for the full CLI reference. Inside the REPL, type `/` to open the command palette: `Up`/`Down` choose a command, `Enter` runs it, `Tab` completes it, and `Esc` dismisses the list. `!command` runs a shell command directly.

If no API key is configured, the banner marks the model as `no API key` and prints the exact setup step instead of implying a live connection.

## Project memory

Heads reads `HEADS.md`, `AGENTS.md`, and `CLAUDE.md` from the workspace and its ancestors, plus `~/.heads/HEADS.md`. Use `/init` to generate a project guide. Project instructions are user-authored standing guidance; they do not override safety or path rules.

## Security model

This is a coding agent. When the sandbox is enabled, shell subprocesses are OS-isolated; when it is off, they run with your privileges, and `auto` mode can change files without asking. The built-in protections are:

- Workspace path confinement, including symlink resolution for file tools and discovery results; leaving the workspace requires an explicit approval
- Optional OS sandbox for shell commands: bubblewrap on Linux, Seatbelt on macOS, Docker on Windows; fail-closed when the backend is unavailable
- Protected `.git` and `.heads` directories by default
- Exact diff previews before edits, with approvals when configured
- Secret environment variables scrubbed from child processes by default
- Session ids and checkpoint paths validated before use
- Terminal control characters stripped from model, file, diff, and command output
- Bounded file, shell, grep, glob, and tool output sizes
- Web fetches refuse loopback and private addresses unless `web.allow_local` is enabled; page text is untrusted and sanitized
- Hooks run with a scrubbed environment; MCP servers inherit the parent environment plus any `env` you configure. Both have bounded output and hard timeouts, and MCP processes are opt-in
- Keys entered with `/api` are read without echo, kept out of history and transcripts, written owner-readable only, and redacted by `/config`
- Automatic failover only contacts providers that have a configured credential; disable it with `routing.enabled: false`

Do not run `--yolo` on an untrusted repository or paste secrets into a prompt. Configure `permissions.extra_paths` deliberately; any path listed there is readable and writable (subject to mode). `permissions.protected` adds directory names that no file tool may read or write.

## Development

```bash
python -m unittest discover -s tests -v
python -m compileall -q heads tests
```

CI runs the same two checks on Linux and Windows (`.github/workflows/ci.yml`). The Linux job also covers the symlink path-confinement tests, which skip on Windows when creating symlinks needs elevated privileges.

The test suite uses stdlib `unittest` and local fake OpenAI/Anthropic SSE servers. It covers provider streaming and tool-call assembly, the agent loop, approvals, pattern rules and grants, prompted tools, compaction, sessions and undo, path confinement, shell streaming and scrubbing, Unicode/CRLF edits, terminal escape injection, web fetching and SSRF guards, custom commands, hooks, MCP tool calls, the editor bridge (framing, streaming, approvals, cancel, sessions), and end-to-end headless CLI runs.

## Layout

```text
heads/
  agent.py        model/tool loop, approvals, compaction, subagents
  apikey.py       /api key detection, verification, persistence
  cli.py          argparse and headless mode
  commands.py     custom Markdown slash commands
  config.py       layered configuration and provider resolution
  hooks.py        lifecycle shell hooks
  ide.py          JSON-RPC bridge for editor integrations
  mcp.py          stdio MCP client and tool bridge
  permissions.py  modes, pattern rules, path jail, dangerous-command rules
  prompt.py       system prompt, environment, project memory
  session.py      persistence, checkpoints, undo
  providers/      OpenAI-compatible, Anthropic, and failover routing
  tools/          file, shell, web, plan, and subagent tools
  ui/             terminal rendering, logo/mark, line editor, headless UI
editors/
  README.md       editor protocol reference
  vscode/         VS Code extension (plain JavaScript, no build step)
tests/            stdlib unittest suite and fake servers
```

## License

MIT
