<p align="center">
  <img src="heads-logo.svg" width="160" alt="Heads CLI logo">
</p>

# Heads CLI

**Version 1.0**

Heads is a local-first terminal coding agent. It reads and edits files, runs commands, keeps a task plan, and delegates independent investigations to read-only subagents. It connects to Anthropic, OpenAI, Grok (xAI), OpenRouter, Groq, Google AI Studio, Qwen (DashScope), GLM (Z.AI), DeepSeek, Mistral, Together AI, Fireworks AI, Perplexity, Cerebras, NVIDIA NIM, Moonshot (Kimi), DeepInfra, and SambaNova, plus local servers such as Ollama, LM Studio, and llama.cpp.

The runtime is Python 3.10+ with no third-party dependencies.

## Install

```bash
python -m pip install "git+https://github.com/talhamghouri-arch/heads-cli.git"
heads --version
```

Or install from a clone:

```bash
git clone https://github.com/talhamghouri-arch/heads-cli.git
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

# More hosted providers
heads --provider deepseek      # DEEPSEEK_API_KEY
heads --provider mistral       # MISTRAL_API_KEY
heads --provider together      # TOGETHER_API_KEY
heads --provider fireworks     # FIREWORKS_API_KEY
heads --provider perplexity    # PERPLEXITY_API_KEY
heads --provider cerebras      # CEREBRAS_API_KEY
heads --provider nvidia        # NVIDIA_API_KEY
heads --provider moonshot      # MOONSHOT_API_KEY
heads --provider deepinfra     # DEEPINFRA_API_KEY
heads --provider sambanova     # SAMBANOVA_API_KEY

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

# Streamed JSON events for scripts and CI (one JSON object per line)
heads --stream-json -p "run the tests and summarize failures" --yolo
```

Configuration is layered from built-in defaults, `~/.heads/config.json`, the nearest `.heads/config.json`, an explicit `--config` file, `HEADS_*` environment variables, and CLI flags. Create a starter project config with `/config init` inside the REPL or copy [`config.example.json`](config.example.json). Unknown keys in config files produce warnings with close-match suggestions, shown by `--print-config` and `--doctor`; keys inside free-form `prices`, `headers`, and `mcp.servers` blocks are not flagged.

A project config is untrusted by default. From `.heads/config.json`, Heads loads only settings that tighten safety: extra `permissions.deny`, `permissions.protected`, `shell.env_deny` names, and turning off `web` features. Hooks, MCP servers, providers, `mode`, `sandbox`, `extra_paths`, allow rules, and UI changes need `--trust-project`. An untrusted override also shows a warning in `--print-config` and `--doctor`. Review a repository before you trust its config.

Interactive sessions open with the Heads infinity mark rendered in block characters. Set `ui.logo` to `false` for the compact text banner, or run in a terminal too narrow for the mark and Heads falls back automatically.

## Check the setup

Run `heads --doctor` to check the local setup without starting a model turn. It reports the Python version, workspace, state directory, loaded config files and key typos, provider and credential status (never the key), credential store, permission mode, shell sandbox, hooks, MCP server count, tools, git, and terminal. It exits with code 1 when a required check fails. Add `--json` for machine-readable output.

Add `--live` to run one small real provider request (`heads --doctor --live`). It checks auth, model, streaming, one tool call, and latency, and uses a few tokens. You can also run it as an optional script: `python scripts/live_smoke.py`.

## Headless automation

`heads -p "..."` prints the final answer. `--json` prints one result object with usage, tool counts, duration, and errors. `--stream-json` prints newline-delimited JSON events (`request_start`, `text_delta`, `request_end`, `tool_begin`, `tool_delta`, `tool_result`, `notice`, `approval_denied`, `interrupted`, `usage`, and a final `result`) for scripts and CI. Every event carries `schema_version` (currently `1`) and credential-shaped values are redacted before they are written; see [`docs/stream-json.md`](docs/stream-json.md) for the contract and fixture. Approvals stay disabled unless you choose `--yolo`, `--mode edits`, or `--mode auto`.

Add `--max-tokens N` or `--max-cost USD` to stop a session after a total token or estimated cost limit. Cost limits need a matching `prices` entry in config; otherwise Heads stops before spending money. Add `--sandbox off|bwrap|sandbox-exec|docker` to choose an OS sandbox for shell commands.

### Manage sessions from the CLI

```bash
heads sessions list                 # or: heads sessions list --json
heads sessions show <session-id>    # metadata and recent messages
heads sessions export <session-id> [path.md]
heads sessions delete <session-id> --yes
```

All four commands accept `--cwd DIR` before or after the subcommand.

### Replay a recorded session

`heads replay <session-id> --script script.json` runs the recorded user prompts against scripted provider responses and compares answer text, tool-call counts, and token use with the saved session. Replay is read-only by default (`--mode readonly`); pass `--mode auto` if the scripted tools should change the workspace. Use `--json` for a machine-readable report. The script is a JSON array of responses (or `{"responses": [...]}`):

```json
{
  "responses": [
    {"content": "", "tool_calls": [{"name": "read", "arguments": {"path": "README.md"}}],
     "usage": {"input": 20, "output": 5}},
    {"content": "done", "usage": {"input": 12, "output": 3}}
  ]
}
```

Use this as a prompt/tool change bench: record a session, write a script, then compare the new harness behavior without calling a live model.

## What it can do

- **Read and edit files.** `read`, `write`, `edit`, `multi_edit`, `notebook_edit`, `delete`, `move`, `glob`, `grep`, and `list_dir` are path-confined and ignore common build/vendor directories. `multi_edit` applies several edits across files after validating all of them. `delete` and `move` are checkpointed, so `/undo` restores them; `move` undoes as one step.
- **Map the workspace.** `repo_map` builds a compact index of files, top-level symbols, and imports using only the Python standard library. The model can use it first on large repositories, then `read`, `grep`, or `glob` for details.
- **Run reads in parallel.** Independent read-only calls (`read`, `glob`, `grep`, `list_dir`, `view_image`, `web_fetch`, `web_search`, `repo_map`, `skill`) run at the same time, up to `agent.tool_concurrency` workers (default 4). Mutating calls, approvals, diagnostics, and MCP/task tools keep their sequential order. Set `agent.parallel_tools` to `false` to turn this off.
- **See images.** `view_image` attaches a local PNG, JPEG, GIF, or WebP to the conversation, so the model can look at a screenshot or mockup it made.
- **Check the code.** `diagnostics` runs the installed checker (ruff or Python syntax, `node --check`, `tsc --noEmit`, `cargo check`, `go vet`) and returns the real output. It asks for approval in `ask` and `edits` mode, is denied in `plan` and `readonly`, scrubs secret-looking environment variables, and never downloads packages.
- **Work in the background.** `shell_background` starts a long command and returns a job id; `shell_output` reads new output and `shell_kill` stops the job and its children. Background commands use the same `shell.sandbox` setting as foreground commands and fail closed when the sandbox executable is missing.
- **Ask one question.** `ask_user` asks the user, with short options when the answer is a choice, instead of guessing.
- **Run commands.** `shell` streams real stdout/stderr into the terminal as the process produces it, with a timeout and bounded output. Shell commands normally rely on guardrails; set `shell.sandbox` to `bwrap`, `sandbox-exec`, or `docker` to confine them at the OS level. Heads stops with an error if the selected sandbox executable is missing. Docker mounts the workspace at `/workspace`; `shell.sandbox_network` defaults to `false`. `bwrap` and `sandbox-exec` restrict writes and network, but they do not hide host files from reads. With `bwrap`, set `shell.sandbox_hide_home` to `true` to mount an empty tmpfs over the home directories, so a command cannot read saved keys, tokens, or shell history.
- **Open things.** `open` hands a file, folder, http(s) URL, or installed application to the desktop's default handler. It asks for approval in every mode, including `auto` and `--yolo`, is denied in `plan`/`readonly`, and returns at once instead of waiting for the app to close.
- **Plan and delegate.** `todo_write` maintains a visible plan. For broad requests the model can split independent investigations into one `task` call with up to six subagents, then synthesize their reports. Subagents are read-only by default. `allow_edits=true` lets them change files, but it requires approval in `ask` mode, is denied in `plan` and `readonly`, and never runs shell commands. Subagents follow the parent mode, receive the same hooks, and cannot widen permissions.
- **Look things up.** `web_fetch` turns a URL into readable text and `web_search` finds pages through DuckDuckGo, so the model can check current docs instead of guessing. Private and loopback addresses are refused by default.
- **Extend it.** Markdown slash commands, lifecycle hooks, and MCP servers let you add prompts, automation, and external tools without changing Heads.
- **Show real work.** File writes and edits display the actual computed diff before it is applied; shell output and subagent progress are streamed live. No canned activity feed.
- **Persist sessions and rewind.** Transcripts, token usage, approvals, and file checkpoints live under `.heads/`. `/undo` restores exact bytes. `/rewind [n] [--force]` restores workspace files and the conversation to the start of an earlier turn. Turn snapshots cover changes made by shell commands too, including created or deleted files (up to 2000 files, 2 MB per file, 25 MB per turn; ignored directories are skipped). `/fork [turns]` branches a new session from all messages or from before an earlier turn. Both refuse to overwrite files that changed after the checkpoint or turn unless forced.
- **Control spend.** `agent.max_total_tokens` / `--max-tokens` and `agent.max_cost` / `--max-cost` warn near 80% and stop cleanly at the limit. `/cost` shows the estimate and active limits.
- **Replay changes.** `heads replay` runs a saved session's prompts against scripted provider responses and compares answers, tool calls, and token use.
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
| DeepSeek | `deepseek` | `DEEPSEEK_API_KEY` | `deepseek-chat` |
| Mistral | `mistral` | `MISTRAL_API_KEY` | `mistral-small-latest` |
| Together AI | `together` | `TOGETHER_API_KEY` or `TOGETHER_AI_API_KEY` | `meta-llama/Llama-3.3-70B-Instruct-Turbo` |
| Fireworks AI | `fireworks` | `FIREWORKS_API_KEY` or `FIREWORKS_AI_API_KEY` | `accounts/fireworks/models/llama-v3p3-70b-instruct` |
| Perplexity | `perplexity` | `PERPLEXITY_API_KEY` or `PERPLEXITYAI_API_KEY` | `sonar` |
| Cerebras | `cerebras` | `CEREBRAS_API_KEY` | `gpt-oss-120b` |
| NVIDIA NIM | `nvidia` | `NVIDIA_API_KEY` or `NVIDIA_NIM_API_KEY` | `meta/llama-3.3-70b-instruct` |
| Moonshot (Kimi) | `moonshot` | `MOONSHOT_API_KEY` or `KIMI_API_KEY` | `kimi-k2-0711-preview` |
| DeepInfra | `deepinfra` | `DEEPINFRA_API_KEY` or `DEEPINFRA_TOKEN` | `meta-llama/Llama-3.3-70B-Instruct` |
| SambaNova | `sambanova` | `SAMBANOVA_API_KEY` | `Meta-Llama-3.3-70B-Instruct` |
| Ollama | `ollama` | none | first loaded model, `qwen2.5-coder:7b` by default |
| LM Studio | `lmstudio` | none | first loaded model |
| llama.cpp server | `llamacpp` | none | first loaded model |

Common aliases work too: `claude`, `xai`, `gemini`, `google-ai-studio`, `dashscope`, `zai`, `zhipu`, `lm-studio`, `deep-seek`, `mistralai`, `together-ai`, `fireworks-ai`, `pplx`, `nim`, and `kimi`.

Anthropic uses the Messages API. Every other hosted provider uses its OpenAI-compatible endpoint. Provider entries support `base_url`, `model`, `api_key`, `api_key_env`, `api_key_envs`, `api_keys`, `headers`, `timeout`, `context_window`, `max_tokens`, `max_tokens_field`, `stream_usage`, `tool_protocol`, and `prompt_cache`. Set `api_key_env` to `""` for an endpoint that needs no authentication. `prompt_cache` applies to Anthropic only; other providers ignore it.

### Add a key with `/api`

If no key is exported, run `/api` inside the REPL. Heads shows a hidden prompt, then:

1. Identifies the issuer from the key format: Anthropic (`sk-ant-`), OpenRouter (`sk-or-`), Groq (`gsk_`), Grok (`xai-`), Google (`AIza` or `AQ.`), Together AI (`tgp_v1_`), Fireworks AI (`fw_`), Perplexity (`pplx-`), Cerebras (`csk-`), NVIDIA NIM (`nvapi-`), OpenAI project keys, or GLM's dotted format. A bare `sk-` key or a key without a known prefix is not sent anywhere. Heads stops and tells you to use `/api <provider>` to choose the issuer.
2. Verifies the key with one cheap request to that provider, so a mistyped or revoked key fails right away instead of on your first prompt.
3. Saves it in the OS credential store when available: Windows DPAPI (`~/.heads/credentials.json`, encrypted for the current user), macOS Keychain, or Linux Secret Service (`secret-tool`). If no store is available, it falls back to `~/.heads/config.json` under `providers.<name>.api_key` with access limited to the current user (mode 0600 on POSIX, a user ACL on Windows). It then switches to that provider. Set `HEADS_CREDENTIAL_STORE=file` to force the file fallback.

```text
> /api
  Paste a provider API key. Heads detects the provider, verifies it,
  and saves it. It stays hidden and is never echoed.
  API key: ********
  - Saved the anthropic key to Windows DPAPI credential store.
  - Using anthropic/claude-sonnet-4-5.
```

The key is read with echo disabled and bypasses the line editor, so it never enters `history.json` or a session transcript; `/config` redacts it. Pass a provider name (`/api anthropic`) to skip detection when you already know which service issued it. When the OS store accepts a new key, any old plaintext `api_key` for that provider is removed from the user config. On shared machines, environment variables are still the safer option; a saved key takes precedence over `api_key_env`.

### Remove saved API keys with `/remove`

Type `/remove` to see a menu of the providers that have a saved key. The menu is built from what is actually saved in the OS credential store or the user config, so it only lists providers you can remove:

```text
> /remove
  ? Choose a saved API key to remove:
    > Remove OpenRouter API key
      Remove Groq API key
      Remove Google AI Studio API key
      Remove all API keys
      Cancel
```

Pick an entry with `up`/`down` and press `Enter`. `Remove all API keys` deletes every saved key. `Cancel`, `Esc`, or `Ctrl+C` removes nothing. You can also skip the menu: `/remove groq` removes one named provider, and `/remove all` removes every saved key. Other provider settings such as `model` and `base_url` are kept. If you remove the key of the active provider, Heads switches to another provider that still has a saved key. Environment variables are not changed; unset those in your shell.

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
| `ask` (default) | Reads are allowed; writes, edits, shell, diagnostics, and subagent edits require approval |
| `edits` | File edits are auto-approved; shell, diagnostics, and subagent edits still ask |
| `auto` (`--yolo`) | Everything is auto-approved except hard-blocked destructive commands and paths outside the workspace |
| `plan` | Read-only; produces analysis and a plan |
| `readonly` | Read-only; writes and shell are denied |

When a tool needs approval, the prompt shows the tool, a real preview (the exact diff for edits, the full command for shell), and the reason. Pick with `up`/`down` (or `j`/`k`), confirm with `Enter`, or use the one-key shortcuts: `y` allow once, `a` always allow, `n` or `Esc` deny. An `always` grant is scoped to the exact file path or exact command and persists in the session. `/permissions reset` clears grants.

Paths outside the workspace are not silently refused. A write, edit, read, or shell `workdir` that leaves the workspace asks for approval first, even in `auto` mode; `always` keeps that exact location available for the rest of the session, and `yes` covers only that call. `plan` and `readonly` still deny outside writes.

If stdin is not a TTY, approval requests are denied rather than blocking.

Hard-blocked patterns include recursive root/home deletes, disk formatting, fork bombs, shutdown, force pushes, destructive `git clean`/`reset --hard`, and piping downloads into a shell or interpreter. Command checks split on unquoted separators, refuse malformed input such as unterminated quotes or null bytes, and strip common wrappers such as `sudo`, `env`, `command`, and `busybox` before matching. These are guardrails against mistakes and common prompt-injection payloads.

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

Deny rules are a hard boundary: they win over `auto` mode, allowlists, and earlier session grants. Pass `--allowed-tools 'Bash(git status:*)' --allowed-tools 'Edit(src/**)'` to add allow rules for one run without editing config; deny rules still win. Shell rules match the whole command and every command in a chain, so `Bash(git push:*)` still blocks `cd . && git push`. An allow rule skips the approval prompt only when the command is one simple command without `;`, `&&`, `||`, `|`, `&`, redirection, or substitution; chained commands fall back to an approval prompt. File allow rules can explicitly allow an outside path. Protected paths and dangerous-command patterns still apply first.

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
    "allow_local": false,
    "allow_domains": []
  }
}
```

Set `web.allow_domains` to a list such as `["python.org", "github.com"]` to restrict what `web_fetch` may contact; each entry also matches its subdomains, and an empty list allows any public host. `allow_local` is off by default so a prompt-injected page cannot make `web_fetch` probe your machine or local network. The address is checked again when the connection opens, so a hostname cannot pass with a public address and then resolve to a loopback address. Web tools connect directly and ignore proxy environment variables. Page text is treated as untrusted data and stripped of terminal control characters before display.

## Custom commands, skills, hooks, and MCP

Custom slash commands are Markdown files in `.heads/commands/` (project) or `~/.heads/commands/` (user). The filename is the command; a short frontmatter block can set a description, and `$ARGUMENTS` is replaced by the text typed after the command:

```markdown
---
description: Review the current diff
---
Review these changes for correctness and missing tests:
$ARGUMENTS
```

Skills are reusable instruction packs. Heads lists each skill (name and description) in the system prompt, and the model loads the full text with the `skill` tool when a task matches. A skill file is text that reaches the model, so project skills are code from the repository: Heads loads `.heads/skills` only with `--trust-project`, and reports skipped files under `/skills` and in the prompt otherwise. The built-in first skill is **Web Dev**, for end-to-end web work. Add your own as `.heads/skills/<name>/SKILL.md` (project) or `~/.heads/skills/<name>/SKILL.md` (user); a flat `<name>.md` also works, and project files override user files and built-ins by name:

```markdown
---
name: Code Review
description: Review a change before merging. Use for diffs and pull requests.
---
# Code Review

Read the diff hunk by hunk...
```

Use `/skills` to list skills and `/skill <name> [task]` to print a skill or run a task with that skill applied.

Hooks are shell commands declared under `hooks`. Each entry can be a string or `{"command": ..., "tools": [...]}`. A non-zero `pre_tool` hook blocks the call; `post_tool` output is added to the tool result. Hooks receive `HEADS_EVENT`, `HEADS_TOOL`, and `HEADS_ARGS` (JSON) with a scrubbed environment and a timeout. `HEADS_ARGS` holds the full tool arguments, so a hook can see file content and any secret a command contains; only point hooks at programs you trust.

```json
{
  "hooks": {
    "session_start": ["git status --short"],
    "pre_tool": [{"command": "python tools/lint_changed.py", "tools": ["write", "edit"]}],
    "post_tool": []
  }
}
```

MCP servers are opt-in. Heads starts each configured server over stdio, performs the MCP handshake, and exposes its tools as `mcp__<server>__<tool>`. Servers do not start when the agent is constructed; they start on the first model turn, or when you run `/mcp`. Servers start with the same secret-looking environment variables removed as shell commands (`shell.env_deny`). Put any credential a server needs in its own `env` block:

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

Use `/commands`, `/skills`, `/hooks`, and `/mcp` to inspect what is loaded. MCP tools require approval in `ask`/`edits` mode, are auto-approved in `auto`, and are denied in `plan`/`readonly`.


## Interactive UI

Model text is streamed token by token as the provider sends it; partial lines redraw in place instead of appearing in one block when the response finishes. Each turn ends with a compact usage line such as `1 tool - 6.4k tokens - 2.8s - 42 tok/s`. The rate is completion tokens divided by time spent inside provider streams, so tool execution does not distort it.

A context meter sits at the right of the line above the prompt:

```text
                                              ctx 12.4K/128K - 10%
> 
```

Set `context_window` to the true limit of your model. The default is 128000. Set it lower (for example 32000 or 64000) for small local models. Set it higher only if your model supports it. Heads compacts old turns at 75% of the window (`agent.compact_at`) and keeps the most recent turn (`agent.keep_recent_turns`).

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
`/clear-images` removes it.

Attachments are stored with the user message in the session transcript as
base64 with a media type, converted to each provider's native image block at
request time, and counted against the context meter. The token estimate uses a
conservative fixed cost per image; providers report the real usage. Text-only
models reject image requests with the provider's own error.

## Subagents

The `task` tool creates fresh, read-only agents with their own context. They can search and read the workspace but cannot edit files or run shell commands. This keeps broad exploration out of the main context. With `allow_edits=true`, a subagent can use file edit tools. That request needs approval in `ask` mode, is denied in `plan` and `readonly`, and is allowed in `edits` and `auto`. Hooks run for subagents, and a child never gets broader permissions than its parent:

```json
{
  "tasks": [
    {"description": "trace request handling", "prompt": "Find the HTTP entry points and trace how a request reaches the database. Return exact paths, symbols, and line numbers."},
    {"description": "audit test coverage", "prompt": "List the test files for the auth package and identify untested public functions. Return exact paths and evidence."}
  ]
}
```

The main agent reads the reports, checks disputed claims, and performs all edits. Subagents can use `repo_map` to orient themselves in large repositories. Subagent reports are capped to keep one investigation from flooding the context.

## Common commands

| Command | Purpose |
| --- | --- |
| `heads` | Start the interactive REPL |
| `heads "prompt"` | Start with an initial request |
| `heads -p "..."` | Headless: print the final answer |
| `--image PATH` | Attach an image (repeatable) to the prompt |
| `heads --json -p "..."` | Headless JSON with usage, tool counts, and errors |
| `heads --stream-json -p "..."` | Headless newline-delimited JSON events |
| `heads --doctor` | Check Python, config, credentials, tools, sandbox, and git (`--json` for JSON) |
| `heads --doctor --live` | Run one tiny live provider request to check auth, tools, and streaming |
| `heads sessions list\|show\|export\|delete` | Manage saved sessions from the CLI (`--cwd`, `--json`, `--yes`) |
| `heads replay ID --script FILE` | Replay session prompts against scripted responses and compare answers, tools, and tokens |
| `--max-tokens N`, `--max-cost USD` | Stop after a token total or estimated cost limit |
| `--allowed-tools RULE` | Add a permission allow rule for this run (repeatable) |
| `--sandbox off\|bwrap\|sandbox-exec\|docker` | Override `shell.sandbox` for this run |
| `--trust-project` | Load hooks, MCP, providers, mode, sandbox, and allow rules from project config |
| `--resume ID`, `-c` | Resume a saved or the most recent session |
| `--list-models` | List models exposed by the configured endpoint |
| `--print-config` | Print effective config with secrets redacted and key warnings |
| `/help`, `/mode`, `/model`, `/provider`, `/routing` | REPL help, model/provider switching, failover status |
| `/context` | Context window usage; also `Ctrl+G` or click the meter |
| `/models` | List selectable models from every configured provider, numbered for `/model <n>` |
| `/api [provider]` | Paste a key; known prefixes are detected, unknown or bare `sk-` keys need a provider name |
| `/remove [provider\|all]` | Remove a saved API key from a menu, one named provider, or all saved keys |
| `/undo [count] [--force]`, `/rewind [n] [--force]` | Restore file checkpoints, or files and conversation to an earlier turn |
| `/fork [turns]` | Start a new session from the current one, optionally before an earlier turn |
| `/commands`, `/hooks`, `/mcp` | Inspect custom commands, lifecycle hooks, and MCP servers |
| `/skills`, `/skill <name> [task]` | List skills (built-in Web Dev first), show a skill, or run a task with it applied |
| `/diff`, `/review [ref]`, `/cost`, `/compact`, `/memory` | Inspect changes, review a diff with the model, usage, budget limits, context, and project instructions |

Run `heads --help` for the full CLI reference. Inside the REPL, type `/` to open the command palette: `Up`/`Down` choose a command, `Enter` runs it, `Tab` completes it, and `Esc` dismisses the list. `!command` runs a shell command directly.

If no API key is configured, the banner marks the model as `no API key` and prints the exact setup step instead of implying a live connection.

## Project memory

Heads reads `HEADS.md`, `AGENTS.md`, and `CLAUDE.md` from the workspace and its ancestors, plus `~/.heads/HEADS.md`. Use `/init` to generate a project guide. Project instructions are user-authored standing guidance; they do not override safety or path rules.

## Security model

This is a coding agent. Shell commands run with your privileges, and `auto` mode can change files without asking. The built-in protections are:

- Workspace path confinement, including symlink resolution for file tools and discovery results; leaving the workspace requires an explicit approval
- Protected `.git` and `.heads` directories by default
- Exact diff previews before edits, with approvals when configured
- Secret environment variables scrubbed from child processes by default
- Session ids and checkpoint paths validated before use
- Terminal control characters stripped from model, file, diff, and command output
- Bounded file, shell, grep, glob, and tool output sizes
- Web fetches refuse loopback and private addresses unless `web.allow_local` is enabled, and the address is checked again when the connection opens; `web.allow_domains` can restrict egress to a host list; page text is untrusted and sanitized
- Hooks and MCP servers start with secret-looking environment variables removed (`shell.env_deny`); pass credentials a server needs in its `env` block. Both have bounded output and hard timeouts, and MCP processes are opt-in and start on the first turn, not at startup. Automatic git helper calls use the same scrub
- Keys entered with `/api` are read without echo, kept out of history and transcripts, redacted by `/config`, and stored in the OS credential store when available (Windows DPAPI, macOS Keychain, Linux Secret Service) or in an owner-readable config file as fallback
- Shell sandboxing is opt-in and covers `shell` and `shell_background`: `shell.sandbox` can confine commands with `bwrap`, `sandbox-exec`, or `docker`; without it, guardrails and approvals are the only shell protections. `bwrap` and `sandbox-exec` restrict writes and network, not reads; `shell.sandbox_hide_home` hides home directories under `bwrap`. Hooks, MCP servers, and `diagnostics` are trusted local programs and are not OS-sandboxed; they have scrubbed environments, bounded output, and timeouts, and untrusted project config cannot add hooks or MCP servers
- Workspace snapshots for `/undo` and `/rewind` include shell-created and deleted files, with size and file-count bounds; `delete` and `move` are checkpointed; snapshot paths are validated and rewind rolls back if a restore fails
- Project config is untrusted by default and can only add restrictive settings; hooks, MCP servers, providers, mode, sandbox, extra paths, and allow rules need `--trust-project`. Project skill files in `.heads/skills` are skipped until the project is trusted, because they become model instructions
- Subagent edits follow the parent mode, subagent file writes can be blocked by `pre_tool` hooks, and subagents cannot run shell commands
- `diagnostics` asks for approval outside `auto`, runs with secret environment variables removed, and does not download tools
- Web responses are size-bounded before and after decompression; invalid or unknown API keys are never sent to a provider
- Session transcripts, checkpoints, history, and saved credentials use owner-only permissions where the OS supports them
- Read-only replay (`heads replay`) is the default, so scripted tool calls cannot change the workspace unless you pass `--mode auto`
- Automatic failover only contacts providers that have a configured credential; disable it with `routing.enabled: false`

Do not run `--yolo` on an untrusted repository or paste secrets into a prompt. Configure `permissions.extra_paths` deliberately; any path listed there is readable and writable (subject to mode). `permissions.protected` adds directory names that no file tool may read or write.

## Development

```bash
python -m pip install coverage ruff
python -m ruff check heads tests
python -m compileall -q heads tests
python -m coverage run -m unittest discover -s tests -v
python -m coverage report
```

See [`CONTRIBUTING.md`](CONTRIBUTING.md) and [`SECURITY.md`](SECURITY.md). CI runs lint, compile, the test suite with a 70% coverage gate, and a package build on Linux, macOS, and Windows (`.github/workflows/ci.yml`). A tag push runs `.github/workflows/release.yml`, which builds the package, checks that the wheel installs, and attaches the files to the GitHub release. The Linux job also covers the symlink path-confinement tests, which skip on Windows when creating symlinks needs elevated privileges.

The test suite uses stdlib `unittest` and local fake OpenAI/Anthropic SSE servers. It covers provider streaming and tool-call assembly, the agent loop, approvals, pattern rules and grants, prompted tools, compaction, sessions, undo, rewind, fork, session CLI, path confinement, shell streaming and scrubbing, shell sandbox argv and fail-closed checks, Unicode/CRLF edits, terminal escape injection, web fetching and SSRF guards, custom commands, skills, hooks, MCP tool calls, doctor checks including `--live`, streamed JSON events and contract fixtures, config key warnings, budget limits, parallel read-only tools, credentials, repo map, replay bench, and end-to-end headless CLI runs. PTY tests drive the real interactive CLI on POSIX; they skip on Windows. `scripts/live_smoke.py` is an optional live-provider check and is not part of CI.

## Layout

```text
heads/
  agent.py           model/tool loop, approvals, compaction, subagents, parallel batches
  apikey.py          /api key detection, verification, persistence, /remove cleanup
  budget.py          token and estimated cost limits
  cli.py             argparse, headless modes, doctor entry
  builtin_skills.py  built-in skills shipped with Heads (Web Dev)
  commands.py        custom Markdown slash commands
  config.py          layered configuration, provider resolution, key warnings
  credentials.py     OS credential store (DPAPI, Keychain, Secret Service)
  doctor.py          local setup checks, live smoke check
  hooks.py           lifecycle shell hooks
  mcp.py             stdio MCP client and tool bridge
  permissions.py     modes, pattern rules, path jail, dangerous-command rules
  prompt.py          system prompt, environment, project memory
  replay.py          replay bench with scripted providers
  session.py         persistence, checkpoints, undo, rewind, fork
  session_cli.py     heads sessions commands
  skills.py          skill discovery, lookup, and prompt section
  stream_protocol.py streamed JSON event contract
  providers/         OpenAI-compatible, Anthropic, and failover routing
  tools/             file, shell, web, plan, subagent, and repo map tools
  ui/                terminal rendering, logo/mark, line editor, headless UI
docs/                stream JSON contract and fixtures
scripts/             optional live smoke script
tests/               stdlib unittest suite and fake servers
```

## License

MIT

## Author & Demos

Built and maintained as part of Hyper Topic — CLI walkthroughs, local tooling notes, and release demos: https://www.youtube.com/@HyperTopic
