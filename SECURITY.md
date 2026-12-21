# Security policy

## Supported versions

Security fixes apply to the current `main` branch and the latest release.

## Report a vulnerability

Do not open a public issue for a security problem.

Use a private security advisory in the GitHub repository after it is published,
or contact the maintainer privately. Include:

- the Heads version and operating system;
- the steps or a small test that shows the problem;
- the impact you expect;
- any suggested fix.

Never include real API keys, tokens, or private data. Use fake values in tests
and examples.

## Scope

Heads is a local coding agent. Shell commands run with the user's privileges,
and permission prompts are guardrails, not an operating-system sandbox.
Reports about these areas are useful:

- permission or path-confinement bypasses;
- project config, project skills, hooks, MCP, or subagent trust bypasses;
- shell guardrail bypasses that work in normal use;
- secret leaks into logs, sessions, history, or child processes;
- sandbox escape or fail-open behavior;
- command injection in tools, MCP, or web handling.

Set `shell.sandbox` to `bwrap`, `sandbox-exec`, or `docker` when you need
operating-system confinement. The `bwrap` and `sandbox-exec` backends restrict
writes and network access, but they do not hide host files from reads.

## Disclosure

Please allow time for a fix before public disclosure. Credit is given on
request.
