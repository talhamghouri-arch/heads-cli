# `--stream-json` event format

`heads --stream-json -p "..."` writes one JSON object per line to standard
output. Progress text for humans goes to standard error, so standard output
stays a clean event stream for scripts and CI.

The current schema version is **1**. Every event has these two fields:

| Field | Type | Meaning |
| --- | --- | --- |
| `schema_version` | integer | Always `1` for this format |
| `type` | string | Event name from the table below |

Consumers must ignore fields they do not know. Event names and required fields
do not change within schema version 1. A future incompatible change will use a
new version number.

## Secret redaction

Heads redacts credential-shaped values before it writes each event, including
values inside `args`. A model that reads a `.env` file or prints a token cannot
leak it through this stream. The filter catches common key prefixes
(`sk-`, `ghp_`, `AIza`, `nvapi-`), bearer tokens, `api_key=`-style pairs, and
private key blocks.

This is a pattern filter, not a guarantee. Review a log before you share it.

## Events

| `type` | Required fields | Meaning |
| --- | --- | --- |
| `request_start` | none | A model request is starting |
| `text_delta` | `text` | A piece of streamed assistant text |
| `request_end` | `text` | The model request ended; `text` is the full turn text |
| `tool_begin` | `name`, `args`, `detail` | A tool call is about to run |
| `tool_delta` | `name`, `text` | Incremental tool output, for example shell output |
| `tool_result` | `name`, `is_error`, `display`, `text` | A tool call finished |
| `notice` | `level`, `text` | A warning or status message (`info`, `warning`, `error`) |
| `approval_denied` | `name`, `reason` | A tool needed approval, but headless mode denied it |
| `interrupted` | none | The run was interrupted |
| `usage` | `input_tokens`, `output_tokens` | Token usage for one model request |
| `result` | `text`, `session_id`, `usage`, `requests`, `tool_calls`, `duration`, `interrupted`, `error` | Final event; always the last line |

`result.usage` has `input_tokens`, `output_tokens`, `session_input_tokens`, and
`session_output_tokens`.

## Example

```json
{"schema_version": 1, "type": "request_start"}
{"schema_version": 1, "type": "text_delta", "text": "I will read the file."}
{"schema_version": 1, "type": "request_end", "text": "I will read the file."}
{"schema_version": 1, "type": "tool_begin", "name": "read", "args": {"path": "README.md"}, "detail": ""}
{"schema_version": 1, "type": "tool_result", "name": "read", "is_error": false, "display": "Read README.md (10 of 10 lines)", "text": "..."}
{"schema_version": 1, "type": "request_start"}
{"schema_version": 1, "type": "text_delta", "text": "Done."}
{"schema_version": 1, "type": "request_end", "text": "Done."}
{"schema_version": 1, "type": "usage", "input_tokens": 120, "output_tokens": 12}
{"schema_version": 1, "type": "result", "text": "Done.", "session_id": "20261217-120000-a1b2c3", "usage": {"input_tokens": 120, "output_tokens": 12, "session_input_tokens": 120, "session_output_tokens": 12}, "requests": 2, "tool_calls": 1, "duration": 1.23, "interrupted": false, "error": ""}
```

The exact sequence depends on the model and tools. Always read the last line
with `type == "result"` for the run summary, or stream events as they arrive.

## Exit codes

- `0`: the run finished with no error.
- `1`: the run finished with an error (`result.error` is set).
- `130`: the run was interrupted (`result.interrupted` is true).

See `docs/fixtures/stream-json-v1.jsonl` for a machine-readable fixture of
every event type. `heads.stream_protocol.validate_event` checks events against
this contract.
