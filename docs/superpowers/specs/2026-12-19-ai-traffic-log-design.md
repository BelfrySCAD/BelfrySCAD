# AI traffic log

## Why

People who report AI chat problems (#1225) can't show us what was actually
sent to the AI service or what came back, so a diagnosis starts as a guess. A
log file they can attach to a bug report replaces the guess with evidence.

## Goals

- A Preferences switch that records all raw AI traffic to a file.
- An easy way for a user to find the file and attach it.
- Covers every transport: the HTTP providers (Anthropic, OpenAI-protocol,
  Gemini, Ollama...), the Claude CLI and the Copilot CLI.

## Non-goals

- A viewer inside the app. The file is plain text; any editor opens it.
- Logging the MCP tool calls inside BelfrySCAD. The model's side of each
  call is already in the traffic.

## Anti-goals

- An API key, a bearer token or a request header in the file, ever.
- A log that grows without limit.

## Approaches

- **A. Keep it in memory and save on demand.** Nothing to switch on first,
  but a crash or force-quit loses the log.
- **B. A Preferences switch that writes a file continuously (chosen).** It
  survives a crash, since every line is flushed as it is written. The cost:
  the user must turn it on and then reproduce the problem.
- **C. A live viewer window.** A bug report would still need a file, so this
  would be C plus A, and the most code.

## Design

- **Switch.** Preferences ▸ AI gets a "Log AI traffic to a file (for bug
  reports)" checkbox (`ai/trafficLog`), off by default. Under it go the file
  path and a **Show File** button, which opens the folder in Finder or
  Explorer. A greyed note says the log holds your messages and scripts, but
  never API keys.
- **File.** `<per-user data folder>/BelfrySCAD/logs/ai-traffic.log`, the
  same root as `settings.backups_dir()`, and inside the scratch folder under
  tests. Past 5 MB it is renamed `ai-traffic.1.log`, replacing the older one,
  so at most about 10 MB is ever kept.
- **Format.** Plain text, one entry per event. Each entry starts with a time,
  a direction (`>>` sent, `<<` received, `!!` error) and the transport, then
  the content:
  - HTTP: the method and URL, the request body as indented JSON, each raw
    streamed line as received, and an HTTP error's status and body.
  - CLI: the command line, the text sent on stdin, each stdout line,
    stderr, and the exit status.
- **Redaction.**
  - Headers are never logged.
  - Any string in a JSON body longer than 2,000 characters that is base64
    (an image) is replaced with `[base64, N KB]`.
  - Nothing else is changed, so the log shows what really went over the
    wire.
- **Hooks.** One logging module (`window/ai_log.py`), called from
  `ai_providers._stream_request`, `ClaudeCliSession.send_turn` and
  `CopilotCliSession.send_turn`. Writes are serialised by a lock. Whether
  logging is on is read once per request, not once per line.

## Left to the builder

- The exact entry layout, within the format above.
- How the CLI bridges' stdin text is shown when it is JSON (the Claude CLI's
  messages): indented, the same as an HTTP body.
