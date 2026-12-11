# Editor integrations

Editors talk to Heads through one process per workspace:

```bash
heads --ide
```

The bridge speaks newline-delimited JSON-RPC 2.0 over stdin/stdout. Every line
is one UTF-8 JSON object; nothing else is written to stdout. Logs and crashes go
to stderr, which is safe to show in an output panel. A process handles one
session at a time and can switch sessions, models, and permission modes without
restarting.

The shipped client is the [VS Code extension](vscode/). The protocol below is
small on purpose so other editors can implement the same behavior.

## Lifecycle

1. Start `heads --ide` with the workspace as the working directory.
2. Send `initialize`. The result includes the server version, protocol version,
   permission modes, custom commands, and the current state.
3. Send `chat/send` with a prompt and optional editor context.
4. Read streamed notifications until `chat/done`.
5. Send `shutdown` before exiting.

A request always has an `id`; the response repeats it. Server notifications
have a `method` and no `id`. The bridge ignores unknown notifications and
returns JSON-RPC errors for unknown requests.

## Requests

| Method | Params | Result |
| --- | --- | --- |
| `initialize` | none | `server`, `protocolVersion`, `workspace`, `capabilities`, `permissionModes`, `commands`, `state` |
| `chat/send` | `text`, optional `context`, optional `images` | `turnId`, `sessionId` (returns immediately) |
| `chat/cancel` | none | `cancelled` |
| `chat/state` | none | Current state |
| `session/new` | none | New state |
| `session/load` | `id` | State for the loaded transcript |
| `session/list` | none | `sessions` (id, title, model, message count) |
| `session/history` | optional `limit` (default 200) | `sessionId`, `messages` |
| `models/list` | none | `choices` (`provider`, `model`), `failures`, `skipped` |
| `model/set` | `provider`?, `model`? | New state |
| `mode/set` | `mode` | New state |
| `tools/list` | none | `name`, `description` for every loaded tool |
| `config/get` | none | Effective config with secrets redacted |
| `approval/respond` | `id`, `decision` (`yes`, `no`, `always`) | `ok` |
| `shutdown` | none | `ok` |

`session/new`, `session/load`, `model/set`, and `mode/set` fail with
`-32001` while a turn is running. Only one turn runs at a time; a second
`chat/send` is rejected the same way.

### Editor context

`chat/send` accepts an optional `context` object. It is appended to the prompt
inside a block marked as untrusted data, so an editor selection cannot smuggle
instructions past the system prompt.

```json
{
  "text": "why does this fail?",
  "context": {
    "file": "src/app.py",
    "selection": {
      "text": "def load(path):\n    return open(path).read()",
      "start": {"line": 10},
      "end": {"line": 11}
    },
    "diagnostics": [
      {"file": "src/app.py", "line": 12, "severity": "error", "message": "unused name"}
    ]
  }
}
```

Line numbers are zero-based in the selection and one-based in diagnostics; the
bridge prints them as line ranges in the prompt.

### Images

`chat/send` accepts up to six `images`. Each is `{name, mediaType, data}` where
`data` is base64 (a `data:` URL is also accepted). `mediaType` is optional when
the bytes carry a PNG, JPEG, GIF, or WebP signature. Limits are 4 MB per image
and 12 MB per message; a violation returns `-32602` with a message suitable for
showing to the user.

```json
{
  "text": "why is this layout broken?",
  "images": [
    {"name": "shot.png", "mediaType": "image/png", "data": "iVBORw0KGgo..."}
  ]
}
```

Text may be empty when at least one image is present. Attachments are stored on
the user message and converted to the provider's native image block at request
time. `session/history` returns `imageNames` for user messages and never echoes
base64 data.

## Notifications

| Method | Params |
| --- | --- |
| `chat/started` | `turnId`, `sessionId` |
| `chat/thinking` | `active` |
| `chat/delta` | `text` (streamed model text) |
| `chat/message` | `text` (final text of one model step; replaces its streamed deltas) |
| `chat/tool` | `phase`: `begin`, `stream`, or `result`, plus `name`, `args`, `detail`, `chunk`, `display`, `diff`, `isError` |
| `chat/approval` | `id`, `name`, `args`, `title`, `detail`, `reason` |
| `chat/notice` | `level` (`info`, `warning`, `error`), `text` |
| `chat/usage` | `input`, `output`, `cumulative` |
| `chat/context` | `tokens`, `window`, `ratio` |
| `chat/done` | `turnId`, `sessionId`, `text`, `usage`, `requests`, `toolCalls`, `duration`, `contextTokens`, `contextWindow`, `tokensPerSecond`, `interrupted`, `error` |
| `chat/state`, `session/changed` | Full state |
| `bridge/down` | Only emitted by the VS Code client when the process exits |

A turn can contain several model steps and several `chat/message` events. Tool
output is incremental: `begin` carries a short argument summary, `stream`
carries real child-process output as it arrives, and `result` carries the same
detail the terminal shows, including a unified diff for edits.

## Approvals

When a tool needs approval, the turn thread blocks and the bridge emits
`chat/approval`. Reply with `approval/respond` from the main loop. Decisions:

- `yes` allows this call.
- `always` allows this call and records a session grant for the exact path or
  command.
- `no` denies it and the model is told the call was denied.

Cancelling a turn resolves every pending approval as `no` before interrupting
the agent. If the editor disappears, the process exits and pending approvals are
denied.

## Cancellation

`chat/cancel` sets a cancel flag. The bridge then interrupts streaming, kills a
running shell process tree at the next poll, abandons remaining tool calls in
the batch, and ends the turn with `chat/done` where `interrupted` is `true`.
`KeyboardInterrupt` from the model stream is handled the same way.

## Security notes

- The bridge never prints terminal escapes or control characters; all text is
  sanitized before it reaches the editor.
- Tool arguments and details are length-capped, so a large write cannot flood
  the webview or the protocol.
- Editor context is untrusted and clearly labeled in the prompt.
- Approvals are per call; `always` persists only in the session transcript.
  Permission rules and denied paths are still enforced inside the bridge.
- Stdout is reserved for protocol frames. Do not wrap the process in a shell
  that prints a banner.

## Testing a client

```bash
printf '%s\n' \
  '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{}}' \
  '{"jsonrpc":"2.0","id":2,"method":"shutdown","params":{}}' \
  | heads --ide
```

You should see two JSON responses and nothing else. On Windows, use
`python -m heads --ide`.
