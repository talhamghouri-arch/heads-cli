# Heads for VS Code

A chat panel for the Heads coding agent. It starts `heads --ide` in the current
workspace and streams responses, tool output, diffs, and permission prompts
into a sidebar view.

## Requirements

- VS Code 1.85 or newer.
- Heads installed and on `PATH` (`heads --version`), or a configured
  `heads.command`. If the executable cannot be started, the extension falls
  back to `heads.python -m heads --ide`.

Configure a provider first, either in a terminal (`heads`, then `/api`) or with
environment variables. The extension does not store API keys.

## Install from a folder

```bash
cd editors/vscode
npx --yes @vscode/vsce package --allow-missing-repository
code --install-extension heads-vscode-1.0.0.vsix
```

The `--allow-missing-repository` flag is only needed when packaging from a copy
without a git remote; a published extension gets its repository metadata from
marketplace tooling.
For development, open this folder in VS Code and press `F5`; a second window
opens with the extension loaded.

## Use

Open the Heads icon in the activity bar, or run **Heads: Open Chat**.

- **Send** with Enter, newline with Shift+Enter. **Stop** cancels the turn and
  kills a running shell process.
- The active file is attached automatically. Enable or disable selections and
  diagnostics with `heads.attachSelection` and `heads.attachDiagnostics`.
- Click the model chip to pick a model across configured providers. Click the
  mode chip to change the permission mode.
- Permission requests appear inline with **Allow once**, **Always allow**, and
  **Deny**. The preview is the exact diff or command.
- **Heads: Resume Session** lists saved sessions for the workspace.
- **Heads: Restart Bridge** restarts the process after a config change.

Commands are also in the Command Palette under `Heads:`.

## Settings

| Setting | Default | Meaning |
| --- | --- | --- |
| `heads.command` | `heads` | Bridge executable |
| `heads.python` | `python` | Fallback interpreter |
| `heads.args` | `[]` | Extra bridge arguments |
| `heads.attachSelection` | `true` | Send the current selection |
| `heads.attachDiagnostics` | `true` | Send errors and warnings for the active file |

## Notes

The extension is plain JavaScript with no build step and no runtime
dependencies. Run `node --test test/` from this folder (or `npm test`) to check
the extension without a VS Code host. It speaks the protocol documented in `editors/README.md`, so a
broken bridge can be debugged with the `heads --ide` smoke test there.
