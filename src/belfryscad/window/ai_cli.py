"""Talk to Claude through the `claude` CLI as a persistent coprocess,
instead of the HTTP API.

Why: the CLI carries its own authentication (a Claude subscription via
OAuth), so this path needs no API key at all. It's tried after
ANTHROPIC_API_KEY and before the manually-entered key -- see
ai_chat.resolve_anthropic_transport.

One long-lived process per conversation, fed user messages as JSON lines
on stdin (`--input-format stream-json`) and read back as JSON lines on
stdout. Conversation state therefore lives in the CLI: we send only the
new message each turn, never the accumulated history.

Tools come from our own in-process MCP server (ai_mcp), wired up with
--strict-mcp-config so the CLI's own Read/Write/Edit can't be used
instead -- those would miss unsaved editor buffers and would write
straight to disk, bypassing the review dialog. --system-prompt *replaces*
the CLI's default prompt, which also keeps any personal CLAUDE.md
persona out of the CAD assistant.

The inner `stream_event.event` payloads are ordinary Anthropic streaming
events, so text deltas are read exactly as ai_providers does.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
from typing import Iterator

from belfryscad.window import ai_log
from belfryscad.window.ai_providers import StreamEvent
from belfryscad.window.ai_tools import TOOLS

_TOOL_NAMES = [f"mcp__belfryscad__{t['name']}" for t in TOOLS]
# The CLI's own file tools are denied: they can't see unsaved buffers, and
# Write/Edit would apply changes without the user's review.
_DENIED = ["Write", "Edit", "NotebookEdit", "Bash", "Read", "Glob", "Grep",
           "WebFetch", "WebSearch", "Task"]


CLI_PATH_KEY = "ai/claudeCliPath"

# Started from the GUI, a console program gets a console window of its own
# on Windows, which flashes up on every turn (#1225).
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def kill_tree(proc: subprocess.Popen) -> None:
    """End a CLI and whatever it started, best-effort (never raises).

    An npm-installed CLI on Windows is a .cmd shim: terminate() kills only
    cmd.exe, and node lives on holding the stdout pipe, so a reader blocked
    on it never wakes (#1225).
    """
    try:
        if os.name == "nt":
            subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)],
                           capture_output=True, timeout=5, creationflags=NO_WINDOW)
        else:
            proc.terminate()
        proc.wait(timeout=5)
    except Exception:      # noqa: BLE001
        try:
            proc.kill()
        except Exception:  # noqa: BLE001
            pass


def find_on_path(name: str) -> str | None:
    """`name` as a program on PATH, never one in the working directory.

    shutil.which on Windows looks in the working directory before PATH, so a
    claude.cmd or copilot.cmd inside an opened project ran in place of the
    real tool; an empty or relative PATH entry means the working directory
    everywhere. Only absolute PATH entries are searched."""
    exts = [""]
    if sys.platform == "win32":
        exts = [e for e in os.environ.get("PATHEXT", ".COM;.EXE;.BAT;.CMD").split(os.pathsep) if e]
    for d in os.environ.get("PATH", os.defpath).split(os.pathsep):
        d = d.strip().strip('"')
        if not os.path.isabs(d):
            continue
        for ext in exts:
            p = os.path.join(d, name + ext)
            if os.path.isfile(p) and os.access(p, os.X_OK):
                return p
    return None


def cli_workdir() -> str:
    """The working directory the AI CLIs run in: an empty folder of
    BelfrySCAD's own. Started wherever BelfrySCAD was, they read that
    folder's project config, and claude's .claude/settings.json can hold
    hooks -- shell commands -- so a hostile project's would run."""
    from belfryscad.settings import ai_cli_dir
    d = ai_cli_dir()
    os.makedirs(d, exist_ok=True)
    return d


def find_claude_cli() -> str | None:
    """The claude CLI, or None.

    A path set in Preferences wins over PATH: the usual reason to set one
    is that PATH has no `claude` at all, but someone with several installs
    should get the one they picked rather than whichever comes first.

    The stored path is checked rather than trusted -- an install that moved
    or was removed should fall back to PATH instead of failing to launch
    with a confusing error from deep inside the coprocess.
    """
    from belfryscad.settings import app_settings
    configured = (app_settings()
                  .value(CLI_PATH_KEY, "") or "").strip()
    if configured and os.path.isfile(configured) and os.access(configured, os.X_OK):
        return configured
    return find_on_path("claude")


class ClaudeCliSession:
    """A persistent `claude -p` coprocess. Not thread-safe: only the AI
    worker thread drives it, one turn at a time."""

    def __init__(self, system_prompt: str, mcp_url: str, model: str = "",
                 cwd: str | None = None, mcp_token: str = ""):
        self._system_prompt = system_prompt
        self._mcp_url = mcp_url
        self._mcp_token = mcp_token
        self._model = model
        self._cwd = cwd
        self._proc: subprocess.Popen | None = None

    def _command(self) -> list[str]:
        server = {"type": "http", "url": self._mcp_url}
        if self._mcp_token:
            server["headers"] = {"Authorization": f"Bearer {self._mcp_token}"}
        mcp_cfg = json.dumps({"mcpServers": {"belfryscad": server}})
        exe = find_claude_cli()
        if not exe:   # never a bare name, which Windows looks up in the working directory
            raise FileNotFoundError("No claude CLI found on PATH")
        cmd = [
            exe, "-p",
            "--input-format", "stream-json",
            "--output-format", "stream-json",
            "--verbose", "--include-partial-messages", "--replay-user-messages",
            "--system-prompt", self._system_prompt,
            "--mcp-config", mcp_cfg,
            "--strict-mcp-config",
            "--allowedTools", *_TOOL_NAMES,
            "--disallowedTools", *_DENIED,
        ]
        if self._model:
            cmd += ["--model", self._model]
        return cmd

    def _ensure_started(self):
        if self._proc is not None and self._proc.poll() is None:
            return
        if ai_log.enabled():
            ai_log.log(">>", "claude-cli", json.dumps(self._command()))
        self._proc = subprocess.Popen(
            self._command(), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, text=True, bufsize=1, cwd=self._cwd or cli_workdir(),
            creationflags=NO_WINDOW,
        )

    def stop(self):
        proc, self._proc = self._proc, None
        if proc is None:
            return
        # Teardown is entirely best-effort: this runs on app shutdown and on
        # cancel, where a half-dead process must never raise into the caller.
        try:
            if proc.stdin and not proc.stdin.closed:
                proc.stdin.close()
        except Exception:      # noqa: BLE001
            pass
        kill_tree(proc)

    def send_turn(self, text: str,
                  cancel: threading.Event | None = None,
                  images: "list[tuple[str, str]] | None" = None) -> Iterator[StreamEvent]:
        """Send one user message and yield events until the turn ends."""
        logged = ai_log.enabled()
        try:
            self._ensure_started()
            proc = self._proc
            assert proc is not None and proc.stdin is not None
            content: list[dict] = [{"type": "text", "text": text}]
            for b64, mime in (images or []):
                # Same block shape the HTTP transport builds -- the CLI
                # speaks the Anthropic message format over stdin, so an
                # attached image needs no separate path.
                content.append({"type": "image", "source": {
                    "type": "base64", "media_type": mime, "data": b64}})
            msg = {"type": "user", "message": {"role": "user", "content": content}}
            if logged:
                ai_log.log(">>", "claude-cli", json.dumps(msg), indent=True)
            proc.stdin.write(json.dumps(msg) + "\n")
            proc.stdin.flush()
        except (OSError, BrokenPipeError) as e:
            self.stop()
            yield StreamEvent(kind="error", error=f"claude CLI failed to start: {e}")
            return

        for line in ai_log.tee("claude-cli", proc.stdout) if logged else proc.stdout:
            if cancel is not None and cancel.is_set():
                # The CLI has no mid-turn cancel over stdin; drop the whole
                # process so a cancelled turn can't keep streaming into the
                # next one. The next turn restarts it (losing CLI-side
                # history, which is the honest trade for a hard stop).
                self.stop()
                return
            line = line.strip()
            if not line:
                continue
            try:
                ev = json.loads(line)
            except json.JSONDecodeError:
                continue
            kind = ev.get("type")
            if kind == "stream_event":
                inner = ev.get("event") or {}
                if inner.get("type") == "content_block_delta":
                    delta = inner.get("delta") or {}
                    if delta.get("type") == "text_delta" and delta.get("text"):
                        yield StreamEvent(kind="text_delta", text=delta["text"])
                elif inner.get("type") == "content_block_start":
                    block = inner.get("content_block") or {}
                    if block.get("type") == "tool_use":
                        # Report-only: the CLI runs the tool itself (against
                        # our MCP server), so this never re-enters our own
                        # tool loop -- it just drives the activity line.
                        yield StreamEvent(
                            kind="tool_running",
                            text=_short_tool_name(block.get("name", "")))
            elif kind == "result":
                if ev.get("is_error"):
                    yield StreamEvent(
                        kind="error",
                        error=str(ev.get("result") or "claude CLI reported an error"))
                else:
                    yield StreamEvent(kind="done")
                return

        # stdout closed without a result: the process died.
        err = ""
        if proc.stderr is not None:
            err = proc.stderr.read()[:500]
        if logged:
            ai_log.log("!!", "claude-cli", f"exited ({proc.poll()}): {err}")
        self.stop()
        yield StreamEvent(kind="error",
                          error=f"claude CLI exited unexpectedly. {err}".strip())


def _short_tool_name(name: str) -> str:
    """"mcp__belfryscad__read_open_script" -> "read_open_script"."""
    return name.rsplit("__", 1)[-1] if name else ""
