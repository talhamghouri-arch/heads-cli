# Contributing to Heads CLI

Heads uses only the Python standard library at runtime. Development tools are
`ruff` and `coverage`; package builds use `build`.

## Set up

```bash
git clone <your-fork-url>
cd Heads-CLI
python -m pip install -e .
python -m pip install coverage ruff build
```

## Run the checks

```bash
python -m ruff check heads tests
python -m compileall -q heads tests
python -m coverage run -m unittest discover -s tests -v
python -m coverage report
python -m build
```

The coverage gate is 70%. Add a test with every behaviour change.

Update `CHANGELOG.md` under `## [Unreleased]` for anything a user can see.

## Safety rules for changes

Heads is a coding agent, so permission and trust changes need extra care:

- A child agent must never get a wider mode than its parent.
- Untrusted project config may only add restrictive settings. New permissive
  settings need explicit trust and a test.
- New tools must be listed in the correct permission set, path-checked, and
  covered by a negative test.
- Shell, hook, MCP, diagnostics, and git helper processes must use scrubbed
  environments and bounded output.
- Keep file writes atomic and protect session, history, checkpoint, and
  credential files with owner-only permissions.
- Do not add third-party runtime dependencies without a strong reason.

## Tests

Use stdlib `unittest`. Do not require network access or real API keys. Keep
fake servers local and close them in `tearDown`. Add regression tests for
security fixes, not only happy paths.

## Pull requests

Keep changes focused. Explain what changed, why, and how you checked it. Say
what you could not test. Do not include secrets or generated local state under
`.heads/`.
