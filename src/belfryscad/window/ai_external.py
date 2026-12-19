"""BelfrySCAD's AI tools for other AI apps (#1231).

With Preferences > AI > "Let other AI apps use BelfrySCAD's tools" on, the
same MCP server the pane's CLI routes use runs for as long as the app does,
on a fixed localhost port, and answers only requests carrying this install's
token. An MCP client (Claude Code, Copilot CLI, an IDE agent) then sees the
open scripts, renders, viewport and debugger as the chat pane does, and its
edits arrive in the pane's review bar.

Each call builds a fresh context on the GUI thread (there is no turn to take
a snapshot at), from the active window.
"""
from __future__ import annotations

import secrets
import threading
from typing import Callable

from PySide6.QtCore import QObject, Signal

from belfryscad.settings import app_settings
from belfryscad.window.ai_mcp import McpToolServer
from belfryscad.window.ai_tools import AIToolContext

ENABLED_KEY = "ai/externalMcp"
PORT_KEY = "ai/externalMcpPort"
TOKEN_KEY = "ai/externalMcpToken"
DEFAULT_PORT = 47823

# Tools that only make sense inside the pane's own conversation: an answer
# to ask_user arrives as the pane's next message, and a follow-up is a turn
# the pane sends itself.
HIDDEN = frozenset({"ask_user", "schedule_followup"})

_server: McpToolServer | None = None
_bridge: "_GuiBridge | None" = None


def token() -> str:
    """This install's token, made on first use."""
    s = app_settings()
    t = s.value(TOKEN_KEY, "") or ""
    if not t:
        t = secrets.token_urlsafe(24)
        s.setValue(TOKEN_KEY, t)
    return t


def url(port: int) -> str:
    return f"http://127.0.0.1:{port}/mcp"


def claude_command(port: int, tok: str) -> str:
    """What to paste into a terminal to register the server with Claude Code."""
    return (f"claude mcp add --transport http belfryscad {url(port)} "
            f'--header "Authorization: Bearer {tok}"')


class _GuiBridge(QObject):
    """Runs a function on the GUI thread and hands its result back to the
    calling (HTTP) thread. The request travels in the signal, so concurrent
    callers each get their own answer."""

    _call = Signal(object)

    def __init__(self):
        super().__init__()
        self._call.connect(self._run)

    def _run(self, req):
        try:
            req["result"] = req["fn"]()
        finally:
            req["done"].set()

    def call(self, fn: Callable, timeout: float = 20):
        req = {"fn": fn, "result": None, "done": threading.Event()}
        self._call.emit(req)
        req["done"].wait(timeout)
        return req["result"]


def sync(build_context: Callable[[], AIToolContext | None]) -> str | None:
    """Start, stop or move the server to match the preferences. Call on the
    GUI thread; `build_context` is run there for every tool call. Returns an
    error to show the user when the server could not start, else None."""
    global _server, _bridge
    s = app_settings()
    want = s.value(ENABLED_KEY, False, type=bool)
    port = s.value(PORT_KEY, DEFAULT_PORT, type=int)
    tok = token() if want else ""
    if _server is not None and (not want or _server.server_address[1] != port
                                or _server.token != tok):
        _server.stop()
        _server = None
    if not want or _server is not None:
        return None
    if _bridge is None:
        _bridge = _GuiBridge()
    bridge = _bridge
    try:
        _server = McpToolServer(port=port, token=tok, hidden=HIDDEN,
                                context_factory=lambda: bridge.call(build_context))
    except OSError as e:
        return (f"Could not let other AI apps in on port {port}: {e}. "
                f"Pick another port in Preferences > AI.")
    _server.start()
    return None
