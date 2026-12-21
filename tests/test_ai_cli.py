"""Tests for belfryscad.window.ai_cli -- the `claude` CLI coprocess
transport -- and ai_chat's transport-resolution order.

The command construction and stdout-event translation are covered here
without spawning a real CLI; the live path (real coprocess + MCP tool
calls + a proposal reaching the review dialog) was verified end-to-end
during development.
"""
import json
import os

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from belfryscad.window import ai_chat, ai_cli
from belfryscad.window.ai_cli import ClaudeCliSession, _short_tool_name


@pytest.fixture(autouse=True)
def _claude_installed(monkeypatch):
    """A claude CLI to build commands with, installed or not on this machine
    (CI has none). Tests about a missing one patch this back to None."""
    monkeypatch.setattr(ai_cli, "find_claude_cli", lambda: "/usr/bin/claude")


class _FakeProc:
    """Stands in for the Popen: records what was written, replays lines."""

    def __init__(self, lines):
        self.written = []
        self.stdout = iter(lines)
        self.stderr = None
        self._alive = True

        class _Stdin:
            closed = False

            def write(_s, data):
                self.written.append(data)

            def flush(_s):
                pass
        self.stdin = _Stdin()

    def poll(self):
        return None if self._alive else 0

    def terminate(self):
        self._alive = False

    def kill(self):
        self._alive = False

    def wait(self, timeout=None):
        return 0


def _session_with(lines):
    s = ClaudeCliSession("sys", "http://127.0.0.1:1/mcp")
    s._proc = _FakeProc(lines)
    return s


class TestCommand:
    def test_uses_streaming_json_both_ways(self):
        cmd = ClaudeCliSession("sys", "http://x/mcp")._command()
        assert "--input-format" in cmd and "--output-format" in cmd
        assert cmd[cmd.index("--input-format") + 1] == "stream-json"
        assert cmd[cmd.index("--output-format") + 1] == "stream-json"

    def test_mcp_config_points_at_our_server(self):
        cmd = ClaudeCliSession("sys", "http://127.0.0.1:1234/mcp")._command()
        cfg = cmd[cmd.index("--mcp-config") + 1]
        assert "127.0.0.1:1234/mcp" in cfg
        assert "--strict-mcp-config" in cmd

    def test_our_tools_allowed(self):
        cmd = ClaudeCliSession("sys", "http://x/mcp")._command()
        assert "mcp__belfryscad__propose_script_edit" in cmd

    def test_cli_own_file_tools_denied(self):
        # They'd miss unsaved buffers and bypass the review dialog.
        cmd = ClaudeCliSession("sys", "http://x/mcp")._command()
        denied = cmd[cmd.index("--disallowedTools") + 1:]
        for name in ("Write", "Edit", "Bash", "Read"):
            assert name in denied

    def test_system_prompt_replaces_default(self):
        cmd = ClaudeCliSession("PROMPT", "http://x/mcp")._command()
        assert cmd[cmd.index("--system-prompt") + 1] == "PROMPT"

    def test_model_only_passed_when_set(self):
        assert "--model" not in ClaudeCliSession("s", "u")._command()
        assert "--model" in ClaudeCliSession("s", "u", model="claude-opus-5")._command()


class TestSendTurn:
    def test_sends_user_message_as_json_line(self):
        s = _session_with(['{"type":"result","is_error":false}'])
        list(s.send_turn("hello"))
        assert '"role": "user"' in s._proc.written[0]
        assert "hello" in s._proc.written[0]
        assert s._proc.written[0].endswith("\n")

    def test_text_deltas_extracted_from_stream_event(self):
        s = _session_with([
            '{"type":"stream_event","event":{"type":"content_block_delta",'
            '"delta":{"type":"text_delta","text":"hi"}}}',
            '{"type":"result","is_error":false}',
        ])
        evs = list(s.send_turn("x"))
        assert [e.text for e in evs if e.kind == "text_delta"] == ["hi"]
        assert evs[-1].kind == "done"

    def test_tool_use_becomes_report_only_event(self):
        # Must NOT come back as "tool_calls" -- the CLI already ran it via
        # MCP; re-running it in our own loop would double-apply.
        s = _session_with([
            '{"type":"stream_event","event":{"type":"content_block_start",'
            '"content_block":{"type":"tool_use","id":"t",'
            '"name":"mcp__belfryscad__read_open_script"}}}',
            '{"type":"result","is_error":false}',
        ])
        evs = list(s.send_turn("x"))
        assert not any(e.kind == "tool_calls" for e in evs)
        running = [e for e in evs if e.kind == "tool_running"]
        assert running and running[0].text == "read_open_script"

    def test_error_result_surfaces(self):
        s = _session_with(['{"type":"result","is_error":true,"result":"boom"}'])
        evs = list(s.send_turn("x"))
        assert evs[-1].kind == "error" and "boom" in evs[-1].error

    def test_stdout_closing_without_result_is_an_error(self):
        s = _session_with([])
        evs = list(s.send_turn("x"))
        assert evs[-1].kind == "error" and "exited unexpectedly" in evs[-1].error

    def test_malformed_line_skipped(self):
        s = _session_with(["not json", '{"type":"result","is_error":false}'])
        assert list(s.send_turn("x"))[-1].kind == "done"

    def test_cancel_stops_the_process(self):
        # The CLI has no mid-turn cancel over stdin, so cancelling has to
        # drop the whole process -- otherwise its remaining output would
        # bleed into the next turn.
        import threading
        cancel = threading.Event()
        cancel.set()
        s = _session_with([
            '{"type":"stream_event","event":{"type":"content_block_delta",'
            '"delta":{"type":"text_delta","text":"never seen"}}}',
            '{"type":"result","is_error":false}',
        ])
        assert list(s.send_turn("x", cancel)) == []
        assert s._proc is None


class TestShortToolName:
    def test_strips_mcp_prefix(self):
        assert _short_tool_name("mcp__belfryscad__read_open_script") == "read_open_script"

    def test_plain_name_unchanged(self):
        assert _short_tool_name("Read") == "Read"


class TestTransportResolution:
    """Order the user asked for: env var, then the CLI, then a stored key."""

    def test_env_var_wins(self, monkeypatch):
        monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-env")
        monkeypatch.setattr(ai_chat, "find_claude_cli", lambda: "/usr/bin/claude")
        monkeypatch.setattr(ai_chat, "get_api_key", lambda p: "sk-stored")
        assert ai_chat.resolve_anthropic_transport() == ("http", "sk-env")

    def test_cli_used_when_no_env_var(self, monkeypatch):
        monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
        monkeypatch.setattr(ai_chat, "find_claude_cli", lambda: "/usr/bin/claude")
        monkeypatch.setattr(ai_chat, "get_api_key", lambda p: "sk-stored")
        assert ai_chat.resolve_anthropic_transport() == ("cli", "")

    def test_stored_key_is_the_last_resort(self, monkeypatch):
        monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
        monkeypatch.setattr(ai_chat, "find_claude_cli", lambda: None)
        monkeypatch.setattr(ai_chat, "get_api_key", lambda p: "sk-stored")
        assert ai_chat.resolve_anthropic_transport() == ("http", "sk-stored")

    def test_nothing_available(self, monkeypatch):
        monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
        monkeypatch.setattr(ai_chat, "find_claude_cli", lambda: None)
        monkeypatch.setattr(ai_chat, "get_api_key", lambda p: None)
        assert ai_chat.resolve_anthropic_transport() == ("none", "")

    def test_blank_env_var_ignored(self, monkeypatch):
        monkeypatch.setenv("ANTHROPIC_API_KEY", "   ")
        monkeypatch.setattr(ai_chat, "find_claude_cli", lambda: None)
        monkeypatch.setattr(ai_chat, "get_api_key", lambda p: "sk-stored")
        assert ai_chat.resolve_anthropic_transport() == ("http", "sk-stored")


class TestCopilotProcess:
    """The Copilot bridge against a real child process (#1225)."""

    def _session(self, tmp_path, body):
        import sys
        from belfryscad.window.ai_copilot_cli import CopilotCliSession
        fake = tmp_path / "fake_copilot.py"
        fake.write_text(body)
        s = CopilotCliSession("System line 1\nline 2", "http://127.0.0.1:9/mcp")
        cmd = s._command
        # The real binary's path is replaced; the flags are kept.
        s._command = lambda att=None: [sys.executable, str(fake)] + cmd(att)[1:]
        return s

    def test_prompt_goes_in_on_stdin_with_its_newlines(self, tmp_path, monkeypatch):
        import json
        monkeypatch.setattr("belfryscad.window.ai_copilot_cli.find_copilot_cli", lambda: "copilot")
        log = tmp_path / "seen.json"
        s = self._session(tmp_path, f"""
import json, sys
json.dump({{"argv": sys.argv[1:], "stdin": sys.stdin.read()}}, open({str(log)!r}, "w"))
print(json.dumps({{"type": "result", "sessionId": "S1", "exitCode": 0}}))
""")
        assert [e.kind for e in s.send_turn("hi\nthere")] == ["done"]
        seen = json.loads(log.read_text())
        assert seen["stdin"] == "System line 1\nline 2\n\nhi\nthere"
        assert "-p" not in seen["argv"] and "--allow-all-tools" in seen["argv"]
        list(s.send_turn("again"))
        seen = json.loads(log.read_text())
        assert seen["stdin"] == "again" and seen["argv"][-2:] == ["--session-id", "S1"]

    def test_stop_button_ends_the_cli_process(self):
        # The reader only sees the cancel flag between lines, so a CLI that
        # has gone quiet must be ended for Stop to work at all.
        import threading
        from types import SimpleNamespace
        stopped = []
        pane = SimpleNamespace(
            _cancel=threading.Event(), _say=lambda *a, **k: None,
            _worker=SimpleNamespace(_cli_session=SimpleNamespace(stop=lambda: stopped.append(1))))
        ai_chat.AIChatPane._cancel_turn(pane)
        assert pane._cancel.is_set() and stopped == [1]
        pane._worker = None                 # an HTTP turn, or none at all
        ai_chat.AIChatPane._cancel_turn(pane)


def test_the_bridge_token_goes_in_the_mcp_config():
    cmd = ClaudeCliSession("s", "http://x/mcp", mcp_token="t0k")._command()
    cfg = json.loads(cmd[cmd.index("--mcp-config") + 1])
    assert cfg["mcpServers"]["belfryscad"]["headers"] == {"Authorization": "Bearer t0k"}
def test_a_copilot_turn_starts(monkeypatch):
    # It raised UnboundLocalError on api_key, which only the crash log saw:
    # the pane showed the message and nothing after it.
    from belfryscad.window.ai_tools import AIToolContext
    pane = ai_chat.AIChatPane()
    pane._provider.setCurrentIndex(pane._provider.findData("copilot"))
    monkeypatch.setattr(ai_chat, "find_copilot_cli", lambda: "/usr/bin/copilot")
    monkeypatch.setattr(pane, "_ensure_copilot_session", lambda ctx, model: object())
    started = []
    monkeypatch.setattr(ai_chat, "_AIWorker", lambda *a, **k: started.append(k) or _NoWorker())
    monkeypatch.setattr(ai_chat, "QThread", _NoThread)
    pane.start_turn("hi", AIToolContext(library_dir=""))
    assert started and started[0]["user_text"] == "hi"


class _Sig:
    def connect(self, *a, **k):
        pass


class _NoWorker:
    def __getattr__(self, name):
        return _Sig()

    def moveToThread(self, t):
        pass


class _NoThread(_NoWorker):
    def setStackSize(self, n):
        pass

    def start(self):
        pass


# --- the CLI is found on PATH only, and runs in a folder of BelfrySCAD's own ---

def _plant(folder, name):
    """An executable `name` in `folder`, as PATH lookup would accept it."""
    import os
    import sys
    folder.mkdir(parents=True, exist_ok=True)
    p = folder / (name + (".cmd" if sys.platform == "win32" else ""))
    p.write_text("echo planted\n")
    p.chmod(0o755)
    return str(p)


def test_a_cli_in_the_working_directory_is_never_found(tmp_path, monkeypatch):
    # shutil.which on Windows looks in the working directory first, and "."
    # or an empty PATH entry means it everywhere: a claude.cmd inside an
    # opened project would run in place of the real one.
    import os
    from belfryscad.window.ai_cli import find_on_path
    project, real = tmp_path / "project", tmp_path / "bin"
    _plant(project, "claude")
    monkeypatch.chdir(project)
    monkeypatch.setenv("PATH", os.pathsep.join(["", ".", "project"]))
    assert find_on_path("claude") is None
    want = _plant(real, "claude")
    monkeypatch.setenv("PATH", os.pathsep.join(["", ".", str(real)]))
    # normcase: PATHEXT is upper case, and Windows file names ignore case.
    assert os.path.normcase(find_on_path("claude")) == os.path.normcase(want)


def test_the_cli_runs_in_an_empty_folder_of_its_own(tmp_path, monkeypatch):
    # Started in BelfrySCAD's own working directory, claude would read a
    # hostile project's .claude/settings.json, whose hooks are commands.
    import subprocess
    from belfryscad.window import ai_cli
    monkeypatch.setattr("belfryscad.settings.ai_cli_dir", lambda: str(tmp_path / "ai-cli"))
    monkeypatch.setattr(ai_cli, "find_claude_cli", lambda: "/usr/bin/claude")
    seen = {}

    class FakePopen:
        def __init__(self, cmd, **kw):
            seen.update(kw)
            raise OSError("not really starting it")

    monkeypatch.setattr(subprocess, "Popen", FakePopen)
    session = ai_cli.ClaudeCliSession("sys", "http://127.0.0.1:1/mcp")
    try:
        session._ensure_started()
    except OSError:
        pass
    assert seen["cwd"] == str(tmp_path / "ai-cli")
    assert (tmp_path / "ai-cli").is_dir()


def test_a_missing_cli_is_never_run_by_bare_name(monkeypatch):
    # A bare "claude" goes to CreateProcess, which looks in the working
    # directory on Windows.
    import pytest
    from belfryscad.window import ai_cli
    monkeypatch.setattr(ai_cli, "find_claude_cli", lambda: None)
    with pytest.raises(FileNotFoundError):
        ai_cli.ClaudeCliSession("sys", "http://127.0.0.1:1/mcp")._command()
