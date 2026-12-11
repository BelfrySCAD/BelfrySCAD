"""#1200: a regexp that can match nothing must not freeze the find bar.

Typing `.` `.` then `^` (regexp on) locked the whole application up: the
scan resumed from each match, and a zero-width match such as `^` puts the
resume point back where it started, so `_on_search_changed` looped forever
building the same match again. `\\b`, `a*` and `(?=x)` have the same shape.

The scan now steps one character past an empty match. The driver below runs
in a subprocess with a timeout, because the failure mode is a hang inside Qt
and there is nothing to assert on a process that never returns.
"""
import json
import os
import subprocess
import sys

DRIVER = r'''
import json
from PySide6.QtWidgets import QApplication

app = QApplication([])
from belfryscad.window.editor import CodeEditor

TEXT = "alpha beta\ngamma alpha\n"


def scan(pattern, regex):
    ed = CodeEditor()
    ed.setPlainText(TEXT)
    bar = ed._find_bar
    bar.open_find()
    bar._btn_regex.setChecked(regex)
    bar._find_input.setText(pattern)
    app.processEvents()
    return {"count": len(bar._matches),
            "hits": [m.selectedText() for m in bar._matches],
            "current": bar._current}


print(json.dumps({
    "caret": scan("^", True),
    "zero_or_more": scan("a*", True),
    "word_boundary": scan(r"\b", True),
    "plain": scan("alpha", False),
}))
'''


def _scan():
    r = subprocess.run([sys.executable, "-c", DRIVER],
                       capture_output=True, text=True, timeout=60,
                       env={**os.environ, "QT_QPA_PLATFORM": "offscreen"})
    assert r.returncode == 0, r.stderr[-1500:]
    return json.loads(r.stdout.strip().splitlines()[-1])


def test_patterns_that_can_match_nothing_return():
    out = _scan()
    # `^` is a zero-width match; Qt reports one per line, and every hit is
    # empty. What matters is that the scan ended instead of repeating it.
    assert out["caret"]["count"] >= 1
    assert set(out["caret"]["hits"]) == {""}
    # `\b` and `a*` match many places and still end.
    assert out["word_boundary"]["count"] >= 1
    assert out["zero_or_more"]["count"] >= 1
    # The normal path is unchanged: every alpha, in document order.
    assert out["plain"]["count"] == 2
    assert out["plain"]["hits"] == ["alpha", "alpha"]
    assert out["plain"]["current"] == 0
