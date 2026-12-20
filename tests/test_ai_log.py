"""The AI traffic log (#1225): what it records, what it never records."""
import json
import sys

import pytest

from belfryscad.window import ai_log, ai_providers
from belfryscad.window.ai_providers import ChatMessage


@pytest.fixture
def log_file(tmp_path, monkeypatch):
    f = tmp_path / "ai-traffic.log"
    monkeypatch.setattr(ai_log, "path", lambda: str(f))
    monkeypatch.setattr(ai_log, "enabled", lambda: True)
    return f


def test_images_are_shortened_and_nothing_else(log_file):
    png = "iVBORw0KGgo" + "A" * 4000
    ai_log.log(">>", "http", json.dumps({
        "image": png, "url": f"data:image/png;base64,{png}", "text": "x " * 2000}))
    entry = json.loads(log_file.read_text().split("http: ", 1)[1])
    assert entry["image"] == entry["url"] == "[base64, 2 KB]"
    assert entry["text"] == "x " * 2000


def test_rotates_past_the_limit(log_file, monkeypatch):
    monkeypatch.setattr(ai_log, "_MAX", 100)
    for i in range(3):
        ai_log.log("<<", "http", "y" * 80)
    old = log_file.with_name("ai-traffic.1.log")
    assert old.exists() and log_file.read_text().count("\n") == 1


def test_http_logs_body_and_lines_but_never_the_key(log_file, monkeypatch):
    class Resp:
        def __enter__(self): return self
        def __exit__(self, *a): pass
        def __iter__(self):
            yield b'data: {"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"Hi"}}\n'
            yield b'\n'
    monkeypatch.setattr(ai_providers, "urlopen", lambda req, timeout: Resp())
    events = list(ai_providers.stream_anthropic(
        "", "sk-ant-SECRET", "claude-opus-5-5", [ChatMessage(role="user", text="hello")], []))
    assert events[0].text == "Hi"
    text = log_file.read_text()
    assert "POST https://api.anthropic.com/v1/messages" in text
    assert '"model": "claude-opus-5-5"' in text and '"text":"Hi"' in text
    assert "SECRET" not in text


def test_copilot_cli_logs_prompt_and_output(log_file, tmp_path, monkeypatch):
    from belfryscad.window.ai_copilot_cli import CopilotCliSession
    monkeypatch.setattr("belfryscad.window.ai_copilot_cli.find_copilot_cli", lambda: "copilot")
    fake = tmp_path / "fake.py"
    fake.write_text('import json, sys\nsys.stdin.read()\n'
                    'print(json.dumps({"type": "result", "sessionId": "S", "exitCode": 0}))\n')
    s = CopilotCliSession("System", "http://127.0.0.1:9/mcp")
    cmd = s._command
    s._command = lambda att=None: [sys.executable, str(fake)] + cmd(att)[1:]
    assert [e.kind for e in s.send_turn("hello")] == ["done"]
    text = log_file.read_text()
    assert ">> copilot-cli: System\n\nhello" in text and '"sessionId": "S"' in text
