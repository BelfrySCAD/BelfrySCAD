"""Tests for belfryscad.window.ai_chat's pure helpers.

`diff_to_html`, and the worker's tool round (`_AIWorker._run_tool_calls`,
called directly with no thread or event loop) -- the rest of the module is
live Qt widgets and a worker thread, verified via throwaway scripts instead
(see feedback_gl_qt_tests_crash_pytest).
"""
import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import threading

from belfryscad.window import ai_chat
from belfryscad.window.ai_chat import _AIWorker, diff_to_html
from belfryscad.window.ai_providers import (
    ChatMessage, ToolCall, _anthropic_messages, _openai_messages,
)
from belfryscad.window.ai_tools import ToolImage


class TestDiffToHtml:
    # Asserted by hue family rather than by exact hex: the palette is chosen
    # for contrast against whatever background the diff is drawn on (see
    # scripts/verify_diff_contrast.py), and pinning the literals here made
    # these tests fail for a change that improved what they were guarding.
    @staticmethod
    def _hues(html):
        import re
        import colorsys
        out = []
        for hexc in re.findall(r"color:(#[0-9A-Fa-f]{6})", html):
            r, g, b = (int(hexc[i:i + 2], 16) / 255 for i in (1, 3, 5))
            h, _s, v = colorsys.rgb_to_hsv(r, g, b)
            out.append((h * 360, v))
        return out

    def _has_hue(self, html, low, high):
        return any(low <= h <= high for h, _v in self._hues(html))

    def test_added_line_is_green(self):
        html = diff_to_html("+cube(2);")
        assert "cube(2);" in html
        assert self._has_hue(html, 80, 160), self._hues(html)

    def test_removed_line_is_red(self):
        html = diff_to_html("-cube(1);")
        hues = self._hues(html)
        assert any(h <= 20 or h >= 340 for h, _v in hues), hues

    def test_hunk_header_is_blue(self):
        html = diff_to_html("@@ -1 +1 @@")
        assert self._has_hue(html, 190, 260), self._hues(html)

    def test_file_headers_are_not_treated_as_add_remove(self):
        # "---"/"+++" start with - and + but are headers, not a giant
        # deletion/addition -- they must match before the 1-char tests.
        html = diff_to_html("--- a.scad\n+++ a.scad")
        assert "background-color" not in html, html
        assert not self._has_hue(html, 80, 160), self._hues(html)

    def test_context_line_unstyled(self):
        html = diff_to_html(" sphere(3);")
        assert "background-color" not in html and "color:" not in html, html

    def test_html_is_escaped(self):
        html = diff_to_html("+echo(\"<b>&</b>\");")
        assert "&lt;b&gt;" in html and "&amp;" in html
        assert "<b>" not in html.replace("<b>&amp;", "")

    def test_blank_line_kept_as_a_row(self):
        # An empty diff line still needs to occupy a row, or line numbers
        # visually drift against the real file.
        assert diff_to_html("").count("<div") >= 1

    def test_monospace_wrapper(self):
        assert "Menlo" in diff_to_html("+x")


class TestToolRound:
    """#1225: a model calling several tools at once got HTTP 400 from
    Anthropic. Every result must directly follow the assistant turn that
    asked for it, so a screenshot's picture waits until all are in."""

    @staticmethod
    def _round(monkeypatch, calls, cancel=None):
        def fake_run_tool(_ctx, name, _args):
            if name == "screenshot":
                return ToolImage(data_b64="QUJD", caption="view")
            return f"{name} done"
        monkeypatch.setattr(ai_chat, "run_tool", fake_run_tool)
        worker = _AIWorker("anthropic", "", "", "m", [], None,
                           cancel or threading.Event())
        assistant = ChatMessage(role="assistant", tool_calls=calls)
        return [assistant] + worker._run_tool_calls(calls)

    CALLS = [ToolCall("t1", "screenshot", {}), ToolCall("t2", "read", {}),
             ToolCall("t3", "screenshot", {})]

    def test_results_come_first_then_pictures(self, monkeypatch):
        msgs = self._round(monkeypatch, self.CALLS)
        assert [(m.role, m.tool_call_id) for m in msgs[1:]] == [
            ("tool", "t1"), ("tool", "t2"), ("tool", "t3"),
            ("user", None), ("user", None)]
        assert all(m.images for m in msgs[4:])

    def test_anthropic_wire_answers_every_call_in_the_next_message(self, monkeypatch):
        wire = _anthropic_messages(self._round(monkeypatch, self.CALLS))
        asked = [b["id"] for b in wire[0]["content"] if b["type"] == "tool_use"]
        answered = [b["tool_use_id"] for b in wire[1]["content"]]
        assert wire[1]["role"] == "user"
        assert answered == asked
        assert all(m["content"][0]["type"] == "image" for m in wire[2:])

    def test_openai_wire_tool_messages_follow_the_call(self, monkeypatch):
        wire = _openai_messages(self._round(monkeypatch, self.CALLS))
        assert [m["role"] for m in wire] == [
            "assistant", "tool", "tool", "tool", "user", "user"]

    def test_cancel_stops_the_round(self, monkeypatch):
        cancel = threading.Event()
        cancel.set()
        assert self._round(monkeypatch, self.CALLS, cancel)[1:] == []


class TestTurnHistory:
    """#1225: what a turn leaves in the conversation. Only its text was kept,
    so on the next turn the model saw itself saying it read a file it had
    never asked for, and said so."""

    @staticmethod
    def _turn(monkeypatch, replies, history, cancel=None, after_tools=None):
        from belfryscad.window.ai_providers import StreamEvent
        seen = []

        def fake_stream(_b, _k, _m, msgs, _t, _s, _c):
            seen.append(list(msgs))
            text, calls, stop = replies.pop(0)
            yield StreamEvent(kind="text_delta", text=text)
            if calls:
                yield StreamEvent(kind="tool_calls", tool_calls=calls)
            yield StreamEvent(kind="done", stop_reason=stop)

        def fake_run_tool(_ctx, name, _args):
            if after_tools:
                after_tools()
            if name == "screenshot":
                return ToolImage(data_b64="QUJD", caption="view")
            return f"{name} done"
        monkeypatch.setitem(ai_chat.PROVIDERS, "fake", fake_stream)
        monkeypatch.setattr(ai_chat, "run_tool", fake_run_tool)
        worker = _AIWorker("fake", "", "", "m", history, None, cancel or threading.Event())
        errors = []
        worker.errored.connect(errors.append)
        worker._run_loop()
        return worker, seen, errors

    def test_tool_calls_and_results_are_remembered(self, monkeypatch):
        calls = [ToolCall("t1", "read", {}), ToolCall("t2", "screenshot", {})]
        worker, _, _ = self._turn(monkeypatch, [("Reading. ", calls, "tool_use"),
                                                ("It is a cube.", [], "end_turn")],
                                  [ChatMessage(role="user", text="What is it?")])
        assert [(m.role, m.text) for m in worker.history] == [
            ("user", "What is it?"), ("assistant", "Reading. "),
            ("tool", "read done"), ("tool", "view (image attached below)"),
            ("user", ""), ("assistant", "It is a cube.")]
        assert worker.history[1].tool_calls == calls

    def test_cancel_mid_round_leaves_no_unanswered_call(self, monkeypatch):
        cancel = threading.Event()
        calls = [ToolCall("t1", "read", {}), ToolCall("t2", "read", {})]
        worker, _, _ = self._turn(monkeypatch, [("Reading. ", calls, "tool_use")],
                                  [ChatMessage(role="user", text="hi")],
                                  cancel=cancel, after_tools=cancel.set)
        assert [(m.role, m.text, m.tool_calls) for m in worker.history] == [
            ("user", "hi", []), ("assistant", "Reading. ", [])]

    def test_cut_off_reply_is_reported_and_its_call_not_run(self, monkeypatch):
        ran = []
        worker, _, errors = self._turn(
            monkeypatch, [("Here is the whole fi", [ToolCall("t1", "read", {})], "max_tokens")],
            [ChatMessage(role="user", text="hi")], after_tools=lambda: ran.append(1))
        assert errors == ["The reply was cut off at the length limit."] and ran == []
        assert worker.history[-1].text == "Here is the whole fi"

    def test_pane_prunes_pictures_and_stale_thinking_signatures(self):
        from types import SimpleNamespace
        history = [ChatMessage(role="user", text="look", images=[("QUJD", "image/png")]),
                   ChatMessage(role="assistant", blocks=[
                       {"type": "thinking", "thinking": "before", "signature": "valid"},
                   ]),
                   ChatMessage(role="tool", text="view (image attached below)", tool_call_id="t"),
                   ChatMessage(role="user", text="", images=[("QUJD", "image/png")]),
                   ChatMessage(role="assistant", blocks=[
                       {"type": "thinking", "thinking": "stale", "signature": "invalid"},
                       {"type": "redacted_thinking", "data": "stale", "signature": "invalid"},
                       {"type": "text", "text": "A cube."},
                       {"type": "tool_use", "id": "next", "name": "read", "input": {}},
                   ]),
                   ChatMessage(role="assistant", blocks=[
                       {"type": "thinking", "thinking": "only", "signature": "invalid"},
                   ])]
        pane = SimpleNamespace(_echo=lambda *a: None, _reply_text="", _messages=[],
                               _worker=SimpleNamespace(history=history), _thread=None,
                               _set_streaming=lambda on: None)
        pane._worker.deleteLater = lambda: None
        ai_chat.AIChatPane._on_done(pane)
        assert pane._messages == history[:3] + history[4:5]
        assert pane._messages[1].blocks == [
            {"type": "thinking", "thinking": "before", "signature": "valid"},
        ]
        assert [block["type"] for block in pane._messages[-1].blocks] == ["text", "tool_use"]
