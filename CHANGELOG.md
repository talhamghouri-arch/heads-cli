# Changelog

All notable changes to this project. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and the project uses
[Semantic Versioning](https://semver.org/spec/v2.0.0.html) from `1.0.0` onward.

## [Unreleased]

### Added

- `.heads/skills` project skills, with an explicit trust gate: they load only
  with `--trust-project`.
- `shell.sandbox_hide_home` mounts an empty tmpfs over home directories under
  `bwrap`, so a sandboxed command cannot read saved keys or shell history.
- `--stream-json` and `--json` output redacts credential-shaped values.
- `web.allow_domains` restricts `web_fetch` to a host list, and doctor reports
  project skills that were skipped for lack of trust.
- `/commands` lists command files that a built-in command shadows.
- Doctor reports the read limits of the `bwrap` and `sandbox-exec` backends.
- Agent skills, `heads replay`, session CLI commands, budgets, repo map, and
  the versioned stream contract.

### Changed

- `open` now asks for approval in every mode, including `auto` and `--yolo`.
- macOS saves keys through the Security framework first, so the secret stays out
  of the process argument list.

### Fixed

- A cloned repository can no longer put instructions into the system prompt
  through `.heads/skills` without an explicit trust decision.
- `--stream-json` no longer writes API keys and tokens into CI logs.

## [1.0.0] - 2026-12-21

Version 1.0. First public version.
