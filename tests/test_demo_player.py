"""File ▸ Play Demo Script… and Record Demo Script (#1082)."""
import json
import subprocess
import sys

import pytest

import random

from belfryscad.window.demo_player import DemoScriptError, parse, text_steps


def test_parse():
    assert parse(
        "@new\n@rate 20 // fast\ncube(1);\n\n  \n@enter\n@@x\n@pause key\n@pause 0.5\n"
        "@preview\n@render\n@view Front\n@rotate 30 20 over 1.5s\n@zoom 2\n@zoom 0.5 over 2\n@zoom 3 at 1 -2 .5\n"
    ) == [
        ("new",), ("rate", 20.0), ("type", "cube(1);\n"), ("type", "\n"), ("type", "@x\n"),
        ("pause", None), ("pause", 0.5), ("render", True), ("render", False),
        ("view", "front", None), ("rotate", 30.0, 20.0, 1500), ("zoom", 2.0, 500, None), ("zoom", 0.5, 2000, None),
        ("zoom", 3.0, 500, (1.0, -2.0, 0.5)),
    ]


def test_parse_editing_directives():
    assert parse("@type  a // b\n@goto 3 5\n@delete 4\n@speed 1.5\n@tab 2 // x.scad\n@scroll 40\n"
                 "@scroll 1 over 2s\n@goto start\n@goto END\n") == [
        ("type", " a // b"), ("goto", 3, 5), ("delete", 4), ("speed", 1.5), ("tab", 2),
        ("scroll", 40, 300), ("scroll", 1, 2000), ("goto", 1, 1), ("goto", None, None)]


@pytest.mark.parametrize("bad", ["@bogus", "@rate", "@rate 0", "@view sideways", "@pause soon", "@zoom -1",
                                 "@speed 0", "@goto 0 1", "@goto 1", "@delete 0",
                                 "@tab 0", "@tab", "@scroll 0", "@goto middle", "@zoom 2 at 1 2", "@zoom 2 to 1 2 3",
                                 "@editfontsize", "@editfontsize 5", "@editfontsize big", "@editfontsize 12 14",
                                 "@editfontsize 12 over 1s", "@viewport", "@viewport left", "@viewport 600",
                                 "@viewport middle 600", "@viewport left -1", "@viewport left 1.5",
                                 "@viewport left 600 700", "@viewport left 600 over 1s", "@viewportleft 600",
                                 "@projection", "@projection iso", "@projection ortho perspective",
                                 "@projection ortho over 1s", "@view ortho"])
def test_parse_rejects(bad):
    with pytest.raises(DemoScriptError, match="Line 2"):
        parse("ok\n" + bad)


DRIVER = '''
import json, os, tempfile
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PySide6.QtCore import QEvent, QEventLoop, Qt, QTimer
from PySide6.QtGui import QKeyEvent
from PySide6.QtWidgets import QApplication
app = QApplication([])
from belfryscad.settings import use_scratch_settings
use_scratch_settings(tempfile.mkdtemp(prefix="belfryscad-test-"), seed=False)
from belfryscad.window.main_window import MainWindow
renders = []
MainWindow._render = lambda self, *a, **k: renders.append(k.get("preview", True))
w = MainWindow(); w.show(); app.processEvents()
d = tempfile.mkdtemp()
p = os.path.join(d, "t.demo")
open(p, "w").write("@new\\n@rate 200\\ncube(1);\\n@pause key\\n@preview\\n@zoom 2 over 0.1s\\n@view top\\n@goto start\\n@type // \\n@goto end\\nsphere(2);\\n")
w._play_demo(p)
dist0 = w._viewport._renderer.camera.distance
def key(k):
    app.sendEvent(w._current_editor(), QKeyEvent(QEvent.Type.KeyPress, k, Qt.KeyboardModifier.NoModifier))
def run(ms):
    loop = QEventLoop(); QTimer.singleShot(ms, loop.quit); loop.exec()
run(300)
from PySide6.QtTest import QTest
for k in (Qt.Key.Key_F5, Qt.Key.Key_B, Qt.Key.Key_Period):  # a remote's other buttons
    QTest.keyClick(w._current_editor(), k)
run(50)
waiting = w._current_editor().toPlainText()
key(Qt.Key.Key_Space)          # @pause key continues
run(40)
key(Qt.Key.Key_Space)          # pause mid-demo
paused_at = w._current_editor().toPlainText()
run(300)
still = w._current_editor().toPlainText() == paused_at
key(Qt.Key.Key_Space)          # resume
run(1000)
out = {"tabs": w._tabs.count(), "waiting": waiting, "still": still,
       "text": w._current_editor().toPlainText(), "renders": renders,
       "zoomed": round(dist0 / w._viewport._renderer.camera.distance, 3),
       "done": w._demo_player is None}
print("RESULT" + json.dumps(out)); import sys; sys.stdout.flush()
from belfryscad.main import hard_exit; hard_exit(0)
'''


def test_play_demo():
    r = subprocess.run([sys.executable, "-c", DRIVER], capture_output=True, text=True, timeout=120)
    line = next((l for l in r.stdout.splitlines() if l.startswith("RESULT")), None)
    assert line, r.stdout + r.stderr
    out = json.loads(line[6:])
    assert out == {"tabs": 2, "waiting": "cube(1);\n", "still": True,
                   "text": "// cube(1);\nsphere(2);\n", "renders": [True], "zoomed": 2.0,
                   "done": True}


def _apply(text, cursor, steps):
    """What the player does to the text, without Qt."""
    for step in steps:
        if step[0] == "type":
            text = text[:cursor] + step[1] + text[cursor:]
            cursor += len(step[1])
        elif step[0] == "goto":
            lines = text.split("\n")
            line = min(step[1], len(lines)) - 1
            cursor = sum(len(l) + 1 for l in lines[:line]) + min(step[2] - 1, len(lines[line]))
        elif step[0] == "delete":
            text = text[:cursor] + text[cursor + step[1]:]
    return text, cursor


def test_text_steps_simple_cases():
    assert text_steps("", "cube(1);\nsph", 0) == (["cube(1);", "@type sph"], 12)
    assert text_steps("a\n", "a\n@x\n", 2) == (["@@x"], 5)
    assert text_steps("cube(1);\n", "cube(2);\n", 9) == (["@goto 1 6", "@delete 1", "@type 2"], 6)
    assert text_steps("same", "same", 4) == ([], 4)
    # #1108: a Return is written where it can be seen, not as a blank line
    assert text_steps("a\n", "a\n\n  \nb\n", 2) == (["@enter", "@type   ", "@enter", "b"], 8)


def test_recorded_edits_replay_to_the_same_text():
    rng = random.Random(1082)
    alphabet = "ab @\n/"
    text, cursor, played, pc = "", 0, "", 0
    for _ in range(300):
        i = rng.randint(0, len(text))
        j = min(len(text), i + rng.choice([0, 0, 1, 3]))
        new = text[:i] + "".join(rng.choice(alphabet) for _ in range(rng.randint(0, 4))) + text[j:]
        lines, cursor = text_steps(text, new, cursor)
        played, pc = _apply(played, pc, parse("\n".join(lines) + "\n") if lines else [])
        assert (played, pc) == (new, cursor)
        text = new


REC_DRIVER = '''
import json, os, tempfile, time
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PySide6.QtCore import QEventLoop, QTimer
from PySide6.QtGui import QTextCursor
from PySide6.QtWidgets import QApplication
app = QApplication([])
from belfryscad.settings import use_scratch_settings
use_scratch_settings(tempfile.mkdtemp(prefix="belfryscad-test-"), seed=False)
from belfryscad.window import demo_player
from belfryscad.window.main_window import MainWindow
demo_player.SETTLE_MS = 50
w = MainWindow(); w.show(); w.resize(900, 600); app.processEvents()
def run(ms):
    loop = QEventLoop(); QTimer.singleShot(ms, loop.quit); loop.exec()
first = w._current_editor()
w._record_demo()                           # records here: no new tab
tabs_recording = w._tabs.count()
first.textCursor().insertText("cube(1);\\n" + "//\\n" * 120)
w._demo_recorder.note_render(True)
run(300)                                   # a pause: not recorded (#1108)
w._file_new()
w._current_editor().textCursor().insertText("sphere(2);")
w._viewport.set_view_preset("top")
run(300)
w._tabs.setCurrentIndex(0)                 # back to the first tab
c = first.textCursor(); c.setPosition(3); first.setTextCursor(c)
run(300)
first.verticalScrollBar().setValue(40)     # scrolled by hand
run(300)
cam = w._viewport._renderer.camera
cam.azimuth = 100.0; cam.elevation = 10.0; w._viewport.camera_changed.emit()
run(200)
import numpy as np
cam.distance /= 2; cam.target = np.array([3.0, -1.0, 2.0], dtype=cam.target.dtype)
w._viewport.camera_changed.emit()
run(200)
cam.target = np.array([0.0, 0.0, 0.0], dtype=cam.target.dtype); w._viewport.set_distance(cam.distance * 2)
run(200)
w._record_demo()                           # stop: the script opens in a tab
script = w._current_editor().toPlainText()
first.setPlainText("")
first.verticalScrollBar().setValue(0)
renders = []
def fake_render(self, *a, **k):            # as the real one: an empty tab renders nothing
    if self._current_editor().toPlainText().strip():
        self._current_tab().previewed = True
        renders.append(k.get("preview", True))
MainWindow._render = fake_render
w._play_demo()                             # plays the tab in front
w._demo_player.set_speed(4)
t0 = time.monotonic()
while w._demo_player is not None and time.monotonic() - t0 < 60:
    run(50)
print("RESULT" + json.dumps({"script": script, "tabs_recording": tabs_recording,
                             "first": first.toPlainText()[:12], "cursor": first.textCursor().position(),
                             "scroll": first.verticalScrollBar().value(),
                             "last": w._tabs.widget(w._tabs.count() - 1).editor.toPlainText(),
                             "current": w._tabs.currentIndex(),
                             "renders": renders, "az": round(cam.azimuth), "el": round(cam.elevation),
                             "tabs": w._tabs.count()}), flush=True)
from belfryscad.main import hard_exit; hard_exit(0)
'''


def test_record_then_play():
    r = subprocess.run([sys.executable, "-c", REC_DRIVER], capture_output=True, text=True, timeout=180)
    line = next((l for l in r.stdout.splitlines() if l.startswith("RESULT")), None)
    assert line, r.stdout + r.stderr
    out = json.loads(line[6:])
    lines = [l.split("//")[0].strip() if l.startswith("@") else l for l in out["script"].splitlines()]
    assert out["tabs_recording"] == 1, out
    assert lines[0] == "@tab 1" and lines[4] == "cube(1);" and "@preview" in lines, out["script"]
    assert all(not l.startswith("@mainwin") for l in lines[4:]), out["script"]
    assert not any(l.startswith("@pause") for l in lines), out["script"]
    events = [l.split()[0] for l in lines if l.startswith("@")]
    assert events[events.index("@new"):] == ["@new", "@type", "@view", "@tab", "@goto", "@scroll", "@rotate", "@zoom", "@zoom"], out["script"]
    assert any(l.startswith("@zoom 2.00 at 3 -1 2 over") for l in lines), out["script"]
    assert lines[-1].startswith("@zoom 0.50 at 0 0 0 over"), out["script"]
    assert "@goto 1 4" in lines and "@scroll 41" in lines, out["script"]
    # first tab, the new one, the script, and the new one the demo opened
    assert (out["first"], out["cursor"], out["scroll"]) == ("cube(1);\n//\n", 3, 40), out
    assert (out["last"], out["current"], out["tabs"]) == ("sphere(2);", 0, 4), out
    assert out["renders"] == [True] and (out["az"], out["el"]) == (100, 10), out


SAVE_DRIVER = '''
import json, os, tempfile
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PySide6.QtWidgets import QApplication, QFileDialog
app = QApplication([])
from belfryscad.settings import use_scratch_settings
use_scratch_settings(tempfile.mkdtemp(prefix="belfryscad-test-"), seed=False)
from belfryscad.window.main_window import MainWindow
d = tempfile.mkdtemp()
asked, answers = [], [os.path.join(d, "notes.txt"), os.path.join(d, "plain"), ""]
QFileDialog.getSaveFileName = staticmethod(lambda *a: asked.append(a[2:]) or (answers.pop(0), ""))
w = MainWindow(); w.show(); app.processEvents()
w._save_file_as()                          # an extension typed: kept
w._save_file_as()                          # none typed: .scad
w._record_demo(); w._record_demo()         # a recording opens in a tab
w._save_file_as()
print("RESULT" + json.dumps({"asked": [[os.path.basename(a[0])] + list(a[2:]) for a in asked],
                             "saved": sorted(os.listdir(d)),
                             "label": w._current_tab().display_name()}), flush=True)
from belfryscad.main import hard_exit; hard_exit(0)
'''


def test_save_demo_as_opens_on_all_files():
    """#1107: macOS's save panel adds .scad when that filter is selected, so
    Save As opens on All Files; a name typed with no extension gets .scad."""
    r = subprocess.run([sys.executable, "-c", SAVE_DRIVER], capture_output=True, text=True, timeout=120)
    line = next((l for l in r.stdout.splitlines() if l.startswith("RESULT")), None)
    assert line, r.stdout + r.stderr
    out = json.loads(line[6:])
    assert all(a[-1] == "All Files (*)" for a in out["asked"]), out
    assert out["asked"][2][0] == "demo.demo", out
    assert out["saved"] == ["notes.txt", "plain.scad"], out
    assert out["label"].startswith("demo.demo"), out


def test_open_names():
    assert parse('@open "my part.scad"  // the base\n@OPEN sub/b.scad\n@close\n') == [
        ("open", "my part.scad"), ("open", "sub/b.scad"), ("close",)]
    assert parse("@export out/part.stl\n@EXPORT 'a b.3mf'\n") == [
        ("export", "out/part.stl"), ("export", "a b.3mf")]
    for bad in ("@export", "@export part.scad", "@export /tmp/x.stl", "@export notes.txt"):
        with pytest.raises(DemoScriptError, match="Line 1"):
            parse(bad)
    for bad in ("@open", "@open /etc/passwd", "@open ~/x.scad", "@open C:\\x.scad", "@open \\\\srv\\x",
                "@open a\x07.scad"):
        with pytest.raises(DemoScriptError, match="Line 1"):
            parse(bad)


def test_open_path_stays_in_the_scripts_folder(tmp_path):
    import os
    from belfryscad.window.demo_player import open_path
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / "a.scad").write_text("cube(1);\n")
    outside = tmp_path.parent / f"{tmp_path.name}-outside.scad"
    outside.write_text("secret\n")
    (tmp_path / "link.scad").symlink_to(outside)
    base = str(tmp_path)
    assert open_path(base, "sub/a.scad") == os.path.realpath(tmp_path / "sub" / "a.scad")
    assert open_path(base, "sub/../sub/a.scad") == os.path.realpath(tmp_path / "sub" / "a.scad")
    for name, why in (("../" + outside.name, "outside"), ("link.scad", "outside"),
                      ("sub", "no such file"), ("nope.scad", "no such file"), ("/etc/hosts", "relative")):
        with pytest.raises(DemoScriptError, match=why):
            open_path(base, name)
    with pytest.raises(DemoScriptError, match="save the script first"):
        open_path(None, "sub/a.scad")


def test_merge_lines():
    from belfryscad.window.demo_player import merge_lines
    assert merge_lines(["@goto 1 2", "@goto start", "@scroll 3", "@scroll 9", "@pause 1", "@pause 0.5",
                        "@pause key", "@pause 2", "@type ab", "@type  c", "x", "@type d"]) == [
        "@goto start", "@scroll 9", "@pause 1.5", "@pause key", "@pause 2", "@type ab c", "x", "@type d"]


OPEN_DRIVER = '''
import json, os, tempfile, time
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PySide6.QtCore import QEventLoop, QTimer
from PySide6.QtWidgets import QApplication
app = QApplication([])
from belfryscad.settings import use_scratch_settings
use_scratch_settings(tempfile.mkdtemp(prefix="belfryscad-test-"), seed=False)
from belfryscad.window.main_window import MainWindow
MainWindow._render = lambda *a, **k: None
def run(ms):
    loop = QEventLoop(); QTimer.singleShot(ms, loop.quit); loop.exec()
d = os.path.realpath(tempfile.mkdtemp())
os.mkdir(os.path.join(d, "parts"))
for n in ("start.scad", "parts/gear.scad"):
    open(os.path.join(d, n), "w").write("cube(1);\\n")
w = MainWindow(); w.show(); app.processEvents()
w.open_file_by_path(os.path.join(d, "start.scad"))
w._record_demo()                           # records relative to start.scad's folder
w.open_file_by_path(os.path.join(d, "parts/gear.scad"))
run(100)
w._record_demo()
script = w._current_editor().toPlainText()
p = os.path.join(d, "t.demo")
open(p, "w").write("@open parts/gear.scad\\n@goto end\\n@type !\\n@open ../escape.scad\\n@type never\\n")
w._play_demo(p)
t0 = time.monotonic()
while w._demo_player is not None and time.monotonic() - t0 < 20:
    run(50)
tab = w._current_tab()
print("RESULT" + json.dumps({"script": script, "file": os.path.relpath(tab.file_path, d).replace(os.sep, "/"),
                             "text": tab.editor.toPlainText()}), flush=True)
from belfryscad.main import hard_exit; hard_exit(0)
'''


def test_open_records_and_plays():
    r = subprocess.run([sys.executable, "-c", OPEN_DRIVER], capture_output=True, text=True, timeout=120)
    line = next((l for l in r.stdout.splitlines() if l.startswith("RESULT")), None)
    assert line, r.stdout + r.stderr
    out = json.loads(line[6:])
    assert "@open parts/gear.scad" in out["script"].splitlines(), out["script"]
    assert "@tab" not in out["script"].split("@open", 1)[1], out["script"]
    # opened and typed into, then stopped at the path that leaves the folder
    assert (out["file"], out["text"]) == ("parts/gear.scad", "cube(1);\n!"), out


CLOSE_DRIVER = '''
import json, os, tempfile, time
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PySide6.QtCore import QEventLoop, QTimer
from PySide6.QtWidgets import QApplication
app = QApplication([])
from belfryscad.settings import use_scratch_settings
use_scratch_settings(tempfile.mkdtemp(prefix="belfryscad-test-"), seed=False)
from belfryscad.window.main_window import MainWindow
MainWindow._render = lambda *a, **k: None
def run(ms):
    loop = QEventLoop(); QTimer.singleShot(ms, loop.quit); loop.exec()
d = os.path.realpath(tempfile.mkdtemp())
for n in ("a.scad", "b.scad", "c.scad", "mine.scad"):
    open(os.path.join(d, n), "w").write("cube(1);\\n")
w = MainWindow(); w.show(); app.processEvents()
def names(): return [os.path.basename(w._tabs.widget(i).file_path or "-") for i in range(w._tabs.count())]
for n in ("a.scad", "b.scad", "c.scad"):
    w.open_file_by_path(os.path.join(d, n))
w._record_demo()
w._close_tab(2)                            # the current one, c
w._close_tab(0)                            # another, a; b stays in front
run(100)
w._record_demo()
script = [l.split("//")[0].strip() for l in w._current_editor().toPlainText().splitlines()]
w._close_tab(w._tabs.currentIndex(), confirm=False)
w.open_file_by_path(os.path.join(d, "mine.scad"))
w._current_editor().textCursor().insertText("// mine\\n")        # your own edit
p = os.path.join(d, "t.demo")
open(p, "w").write("@close\\n@open a.scad\\n@type x\\n@close\\n")
w._play_demo(p)
t0 = time.monotonic()
while w._demo_player is not None and time.monotonic() - t0 < 20:
    run(50)
print("RESULT" + json.dumps({"script": script, "tabs": names()}), flush=True)
from belfryscad.main import hard_exit; hard_exit(0)
'''


def test_close_records_and_plays():
    r = subprocess.run([sys.executable, "-c", CLOSE_DRIVER], capture_output=True, text=True, timeout=120)
    line = next((l for l in r.stdout.splitlines() if l.startswith("RESULT")), None)
    assert line, r.stdout + r.stderr
    out = json.loads(line[6:])
    assert out["script"][4:] == ["@close", "@tab 1", "@close", "@tab 1"], out["script"]
    # mine.scad, with your edit, stays; a.scad, edited only by the demo, closes
    assert out["tabs"] == ["b.scad", "mine.scad"], out


def test_export_path_stays_in_the_scripts_folder(tmp_path):
    import os
    from belfryscad.window.demo_player import open_path
    (tmp_path / "out").mkdir()
    (tmp_path / "dir.stl").mkdir()
    (tmp_path / "link").symlink_to(tmp_path.parent)
    base = str(tmp_path)
    assert open_path(base, "out/a.stl", "export") == os.path.realpath(tmp_path / "out" / "a.stl")
    for name, why in (("../a.stl", "outside"), ("link/a.stl", "outside"), ("none/a.stl", "no such folder"),
                      ("dir.stl", "not a file"), ("a.scad", "not a format"), ("a.STL.txt", "not a format")):
        with pytest.raises(DemoScriptError, match=why):
            open_path(base, name, "export")


EXPORT_DRIVER = '''
import json, os, tempfile, time
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PySide6.QtCore import QEventLoop, QTimer
from PySide6.QtWidgets import QApplication
app = QApplication([])
from belfryscad.settings import use_scratch_settings
use_scratch_settings(tempfile.mkdtemp(prefix="belfryscad-test-"), seed=False)
from belfryscad.window.main_window import MainWindow
from belfryscad.window.preferences import load_preference
def run(ms):
    loop = QEventLoop(); QTimer.singleShot(ms, loop.quit); loop.exec()
d = os.path.realpath(tempfile.mkdtemp())
open(os.path.join(d, "a.scad"), "w").write("cube(1);\\n")
w = MainWindow(); w.show(); app.processEvents()
w.open_file_by_path(os.path.join(d, "a.scad"))
t0 = time.monotonic()
while w._render_busy() and time.monotonic() - t0 < 30:
    run(50)
p = os.path.join(d, "t.demo")
open(p, "w").write("@export out.stl\\n@export none/x.stl\\n@goto end\\n@type !\\n")
w._play_demo(p)
t0 = time.monotonic()
while w._demo_player is not None and time.monotonic() - t0 < 30:
    run(50)
out = {"stl": os.path.getsize(os.path.join(d, "out.stl")) > 0, "text": w._current_editor().toPlainText(),
       "last_format": load_preference("export/lastFormat", str)}
w._record_demo()
other = os.path.realpath(tempfile.mkdtemp())
w.write_export(os.path.join(d, "rec.3mf"))
w.write_export(os.path.join(other, "far.stl"))
w._record_demo()
out["script"] = w._current_editor().toPlainText().splitlines()[4:]
out["far"] = os.path.join(other, "far.stl")
print("RESULT" + json.dumps(out), flush=True)
from belfryscad.main import hard_exit; hard_exit(0)
'''


def test_export_plays_and_records():
    r = subprocess.run([sys.executable, "-c", EXPORT_DRIVER], capture_output=True, text=True, timeout=120)
    line = next((l for l in r.stdout.splitlines() if l.startswith("RESULT")), None)
    assert line, r.stdout + r.stderr
    out = json.loads(line[6:])
    # a refused @export is reported and the demo goes on
    assert (out["stl"], out["text"]) == (True, "cube(1);\n!"), out
    assert out["last_format"] != ".stl", out        # a demo's export isn't remembered
    assert out["script"] == ["@export rec.3mf", f"@export far.stl   // was {out['far']}"], out


def test_pane_and_set_directives():
    assert parse("@show Customizer\n@hide console\n@scroll customizer 40%\n@scroll docs end over 1s\n"
                 "@set width 30 // mm\n@set label \"a // b\"\n@set on true\n@set v [1, 2.5]\n") == [
        ("pane", "customizer", True, None), ("pane", "console", False, None), ("pane_scroll", "customizer", 40.0, 300),
        ("pane_scroll", "docs", 100.0, 1000), ("set", "width", 30), ("set", "label", "a // b"),
        ("set", "on", True), ("set", "v", [1, 2.5])]
    assert parse("@show customizer 300\n@mainwin size 1280 800\n@mainwin Position -20 100\n") == [
        ("pane", "customizer", True, 300), ("mainwin", "size", 1280, 800), ("mainwin", "position", -20, 100)]
    for bad in ("@hide customizer 300", "@show customizer 0", "@mainwin size 0 800", "@mainwin size 1280",
                "@mainwin where 1 2", "@show sidebar", "@scroll customizer 40", "@scroll customizer 140%", "@set width",
                "@set 9x 1", "@set w foo"):
        with pytest.raises(DemoScriptError, match="Line 1"):
            parse(bad)
    from belfryscad.window.demo_player import merge_lines
    assert merge_lines(["@set w 1", "@set w 2", "@set h 3", "@scroll 4", "@scroll customizer 5%",
                        "@scroll customizer 9%"]) == ["@set w 2", "@set h 3", "@scroll 4", "@scroll customizer 9%"]


PANE_DRIVER = '''
import json, os, tempfile, time
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PySide6.QtCore import QEventLoop, QTimer
from PySide6.QtWidgets import QApplication
app = QApplication([])
from belfryscad.settings import use_scratch_settings
use_scratch_settings(tempfile.mkdtemp(prefix="belfryscad-test-"), seed=False)
from belfryscad.window.main_window import MainWindow
from belfryscad.window.demo_player import pane_scrollbar
MainWindow._render = lambda *a, **k: None
def run(ms):
    loop = QEventLoop(); QTimer.singleShot(ms, loop.quit); loop.exec()
w = MainWindow(); w.resize(1200, 700); w.show(); app.processEvents()
src = "".join(f"p{i} = {i}; // [0:100]\\n" for i in range(40))
w._current_editor().setPlainText(src)
w._customizer_dock.show(); w._console_dock.show(); app.processEvents(); run(300)
pane = w._customizer_pane
w.resize(1300, 760); app.processEvents(); run(150)
rec_size = f"{w.width()} {w.height()}"     # Windows' minimum is wider than 1300
w._record_demo()
w._console_dock.hide(); app.processEvents()
pane._widgets["p3"][0].set_value(42); pane._on_widget_changed("p3", 42)
pane._on_widget_changed("p3", 43)
run(100)
w._record_demo()
script = [l.split("//")[0].strip() for l in w._current_editor().toPlainText().splitlines()]
w._close_tab(w._tabs.currentIndex(), confirm=False)
w._console_dock.show()
p = os.path.join(tempfile.mkdtemp(), "t.demo")
open(p, "w").write("@set p7 70\\n@set nope 1\\n@hide console\\n@mainwin size 1800 680\\n"
                   "@show customizer 333\\n@scroll customizer end over 0.1s\\n")
w._play_demo(p)
t0 = time.monotonic()
while w._demo_player is not None and time.monotonic() - t0 < 20:
    run(50)
bar = pane_scrollbar(w._customizer_dock)
print("RESULT" + json.dumps({"script": script, "text": w._current_editor().toPlainText().splitlines()[7],
                             "overrides": w._current_tab().customizer_overrides,
                             "console_hidden": w._console_dock.isHidden(),
                             "scrolled": bar.maximum() > 0 and bar.value() == bar.maximum(),
                             "size": [w.width(), w.height()], "cust_w": w._customizer_dock.width(),
                             "rec_size": rec_size}), flush=True)
from belfryscad.main import hard_exit; hard_exit(0)
'''


def test_panes_and_set_record_and_play():
    r = subprocess.run([sys.executable, "-c", PANE_DRIVER], capture_output=True, text=True, timeout=120)
    line = next((l for l in r.stdout.splitlines() if l.startswith("RESULT")), None)
    assert line, r.stdout + r.stderr
    out = json.loads(line[6:])
    # a set value is not recorded as typing
    # the window as it was when recording began, once, then what was done
    assert out["script"][2] == f"@mainwin size {out['rec_size']}" and out["script"][3].startswith("@mainwin position"), out
    assert out["script"][4:] == ["@hide console", "@set p3 43"], out
    # @set sets the value, as the control would; the source keeps its own (#1146)
    assert out == {**out, "text": "p7 = 7; // [0:100]", "overrides": {"p3": 43, "p7": 70}, "console_hidden": True, "scrolled": True,
                   "size": [1800, 680]}, out
    assert abs(out["cust_w"] - 333) <= 2, out


def test_remove_view_over_and_displays_parse():
    assert parse("@remove 3 width = 5, // mm\n@REMOVE 1  x\n@view top over 2s\n@view all over 0.5\n"
                 "@show Edges\n@hide axes\n@show crosshairs // Cmd+3\n") == [
        ("remove", 3, "width = 5, // mm"), ("remove", 1, " x"), ("view", "top", 2000), ("view", "all", 500),
        ("toggle", "edges", True), ("toggle", "axes", False), ("toggle", "crosshairs", True)]
    for bad in ("@remove 0 x", "@remove 3", "@remove x y", "@show edges 300", "@view top over"):
        with pytest.raises(DemoScriptError, match="Line 1"):
            parse(bad)


VIEW_DRIVER = '''
import json, os, tempfile, time
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PySide6.QtCore import QEventLoop, QTimer
from PySide6.QtWidgets import QApplication
app = QApplication([])
from belfryscad.settings import use_scratch_settings
use_scratch_settings(tempfile.mkdtemp(prefix="belfryscad-test-"), seed=False)
from belfryscad.window.main_window import MainWindow
MainWindow._render = lambda *a, **k: None
def run(ms):
    loop = QEventLoop(); QTimer.singleShot(ms, loop.quit); loop.exec()
def play(script):
    p = os.path.join(tempfile.mkdtemp(), "t.demo")
    open(p, "w").write(script)
    w._play_demo(p)
    t0 = time.monotonic()
    while w._demo_player is not None and time.monotonic() - t0 < 20:
        run(20)
w = MainWindow(); w.show(); app.processEvents()
w._record_demo()
w._act_show_edges.setChecked(True); w._act_show_axes.setChecked(False)
run(50)
w._record_demo()
recorded = [l.split("//")[0].strip() for l in w._current_editor().toPlainText().splitlines()][4:]
w._close_tab(w._tabs.currentIndex(), confirm=False)
w._act_show_edges.setChecked(False); w._act_show_axes.setChecked(True)
cam = w._viewport._renderer.camera
w._current_editor().setPlainText("cuboid([10, 20, 30], rounding=2, anchor=BOT);\\n")
seen = []
w._viewport.camera_changed.connect(lambda: seen.append(round(cam.azimuth)))
play("@rate 400\\n@remove 1 rounding=2, \\n@type chamfer=1, \\n@remove 1 nothing\\n"
     "@show edges\\n@hide axes\\n@show crosshairs\\n@view top over 0.3s\\n")
print("RESULT" + json.dumps({
    "recorded": recorded, "text": w._current_editor().toPlainText(),
    "edges": w._act_show_edges.isChecked(), "axes": w._act_show_axes.isChecked(),
    "cross": w._act_show_cross.isChecked(), "el": round(cam.elevation), "frames": len(set(seen))}), flush=True)
from belfryscad.main import hard_exit; hard_exit(0)
'''


def test_remove_displays_and_view_over_play_and_record():
    r = subprocess.run([sys.executable, "-c", VIEW_DRIVER], capture_output=True, text=True, timeout=120)
    line = next((l for l in r.stdout.splitlines() if l.startswith("RESULT")), None)
    assert line, r.stdout + r.stderr
    out = json.loads(line[6:])
    assert out["recorded"] == ["@show edges", "@hide axes"], out
    assert out["text"] == "cuboid([10, 20, 30], chamfer=1, anchor=BOT);\n", out
    assert (out["edges"], out["axes"], out["cross"], out["el"]) == (True, False, True, 90), out
    assert out["frames"] > 3, out      # swung, not cut


def test_super_parses():
    assert parse("@super on title.png\n@super ON my title.png over 2s // fade\n"
                 "@super off \"my title.png\" over 0.5\n@super off title.png\n") == [
        ("super", True, "title.png", None), ("super", True, "my title.png", 2000),
        ("super", False, "my title.png", 500), ("super", False, "title.png", None)]
    for bad in ("@super on", "@super on /etc/a.png", "@super on ~/a.png", "@super", "@super up a.png"):
        with pytest.raises(DemoScriptError, match="Line 1"):
            parse(bad)


SUPER_DRIVER = '''
import json, os, tempfile, time
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PySide6.QtCore import QEventLoop, QTimer
from PySide6.QtGui import QColor, QImage
from PySide6.QtWidgets import QApplication
app = QApplication([])
from belfryscad.settings import use_scratch_settings
use_scratch_settings(tempfile.mkdtemp(prefix="belfryscad-test-"), seed=False)
from belfryscad.window.main_window import MainWindow
from belfryscad.window.demo_player import _Superimpose
MainWindow._render = lambda *a, **k: None
def run(ms):
    loop = QEventLoop(); QTimer.singleShot(ms, loop.quit); loop.exec()
w = MainWindow(); w.resize(900, 600); w.show(); app.processEvents()
d = tempfile.mkdtemp()
img = QImage(10, 10, QImage.Format.Format_RGB32); img.fill(QColor("red")); img.save(os.path.join(d, "t.png"))
open(os.path.join(d, "x.png"), "w").write("not an image")
p = os.path.join(d, "t.demo")
open(p, "w").write("@super on t.png over 0.4s\\n@pause 0.3\\n@mainwin size 1000 700\\n@pause 0.3\\n"
                   "@super on x.png\\n@super on gone.png\\n@super off nope.png\\n"
                   "@super off t.png over 0.4s\\n@pause 0.3\\n")
w._play_demo(p)
seen = []
t0 = time.monotonic()
while w._demo_player is not None and time.monotonic() - t0 < 20:
    o = w.findChildren(_Superimpose)
    seen.append([round(o[0]._opacity, 2), o[0].width(), o[0].height()] if o else None)
    run(30)
app.processEvents(); run(50)
print("RESULT" + json.dumps({"seen": seen, "left": len(w.findChildren(_Superimpose)),
                             "win": [w.width(), w.height()]}), flush=True)
from belfryscad.main import hard_exit; hard_exit(0)
'''


def test_super_fades_in_follows_the_window_and_fades_out():
    r = subprocess.run([sys.executable, "-c", SUPER_DRIVER], capture_output=True, text=True, timeout=120)
    line = next((l for l in r.stdout.splitlines() if l.startswith("RESULT")), None)
    assert line, r.stdout + r.stderr
    out = json.loads(line[6:])
    shown = [s for s in out["seen"] if s]
    opacities = [s[0] for s in shown]
    assert 0 < min(o for o in opacities if o > 0) < 1 and max(opacities) == 1.0, opacities  # faded in
    assert shown[-1][0] < 1, opacities                                                          # faded out
    assert [out["win"][0], out["win"][1]] in [s[1:] for s in shown], out                        # followed the resize
    assert out["seen"][-1] is None and out["left"] == 0, out                                    # then removed


def test_editfontsize_parses():
    assert parse("@editfontsize 14\n@EditFontSize 8.7 // fit 720p\n@editfontsize 6\n") == [
        ("editfontsize", 14.0), ("editfontsize", 8.7), ("editfontsize", 6.0)]


FONT_DRIVER = '''
import json, os, tempfile, time
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PySide6.QtCore import QEventLoop, QTimer
from PySide6.QtWidgets import QApplication
app = QApplication([])
from belfryscad.settings import use_scratch_settings
use_scratch_settings(tempfile.mkdtemp(prefix="belfryscad-test-"), seed=False)
from belfryscad.window.main_window import MainWindow
MainWindow._render = lambda *a, **k: None
def run(ms):
    loop = QEventLoop(); QTimer.singleShot(ms, loop.quit); loop.exec()
w = MainWindow(); w.show(); app.processEvents()
d = tempfile.mkdtemp(); p = os.path.join(d, "t.demo")
open(p, "w").write("@new\\n@editfontsize 8.7\\n@pause 0.3\\n@editfontsize 20\\n")
w._play_demo(p)
sizes = []
t0 = time.monotonic()
while w._demo_player is not None and time.monotonic() - t0 < 20:
    s = w._current_editor().font().pointSizeF()
    if not sizes or sizes[-1] != s:
        sizes.append(s)
    run(20)
ed = w._current_editor()
if sizes[-1] != ed.font().pointSizeF():
    sizes.append(ed.font().pointSizeF())    # the last step ends the demo
ed.step_font_size(1)          # Cmd+ after a demo size still steps from it
print("RESULT" + json.dumps({"sizes": sizes, "after_step": ed.font().pointSizeF()}), flush=True)
from belfryscad.main import hard_exit; hard_exit(0)
'''


def test_editfontsize_sets_the_editor_text_size():
    r = subprocess.run([sys.executable, "-c", FONT_DRIVER], capture_output=True, text=True, timeout=120)
    line = next((l for l in r.stdout.splitlines() if l.startswith("RESULT")), None)
    assert line, r.stdout + r.stderr
    out = json.loads(line[6:])
    assert out["sizes"] == [13.0, 8.7, 20.0], out      # the default, the fraction kept, then a whole size
    assert out["after_step"] == 21.0, out


def test_viewport_parses():
    assert parse("@viewport left 600\n@Viewport RIGHT 1500 // to x = 1500\n@viewport top 0\n@viewport bottom 900\n") == [
        ("viewport", "left", 600), ("viewport", "right", 1500), ("viewport", "top", 0), ("viewport", "bottom", 900)]


VIEWPORT_DRIVER = '''
import json, os, tempfile, time
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PySide6.QtCore import QEventLoop, QPoint, QTimer
from PySide6.QtWidgets import QApplication
app = QApplication([])
from belfryscad.settings import use_scratch_settings
use_scratch_settings(tempfile.mkdtemp(prefix="belfryscad-test-"), seed=False)
from belfryscad.window.main_window import MainWindow
MainWindow._render = lambda *a, **k: None
logged = []
MainWindow.log = lambda self, text, *a, **k: logged.append(text)
def run(ms):
    loop = QEventLoop(); QTimer.singleShot(ms, loop.quit); loop.exec()
w = MainWindow(); w.show(); app.processEvents()
d = tempfile.mkdtemp(); p = os.path.join(d, "t.demo")
# The default layout: Editor on the left, Debugger on the right, Console at the bottom, nothing on top.
# The smallest text first: the editor is never narrower than 40 characters, at 13 points about 460px
# on macOS but 750px on Windows, which would stop the left edge short of 600 there.
open(p, "w").write("@mainwin size 1280 720\\n@editfontsize 6\\n@pause 0.3\\n@viewport left 600\\n@pause 0.4\\n"
                   "@viewport left 500\\n@pause 0.4\\n@viewport right 1000\\n@pause 0.4\\n"
                   "@viewport bottom 450\\n@pause 0.4\\n@viewport top 200\\n@pause 0.4\\n"
                   "@viewport left 1275\\n@pause 0.4\\n@hide editor\\n@viewport left 300\\n")
w._play_demo(p)
edges = {"left": [], "right": [], "bottom": []}
t0 = time.monotonic()
while w._demo_player is not None and time.monotonic() - t0 < 30:
    c = w._viewport.mapTo(w, QPoint(0, 0))
    for k, v in (("left", c.x()), ("right", c.x() + w._viewport.width()), ("bottom", c.y() + w._viewport.height())):
        if not edges[k] or edges[k][-1] != v:
            edges[k].append(v)
    run(20)
print("RESULT" + json.dumps({"edges": edges, "logged": [l for l in logged if "@viewport" in l]}), flush=True)
from belfryscad.main import hard_exit; hard_exit(0)
'''


def test_viewport_puts_each_edge_where_asked():
    r = subprocess.run([sys.executable, "-c", VIEWPORT_DRIVER], capture_output=True, text=True, timeout=120)
    line = next((l for l in r.stdout.splitlines() if l.startswith("RESULT")), None)
    assert line, r.stdout + r.stderr
    out = json.loads(line[6:])
    edges, logged = out["edges"], out["logged"]
    lefts = edges["left"]
    assert 600 in lefts and 500 in lefts and lefts.index(600) < lefts.index(500), out
    assert 1000 in edges["right"], out
    assert 450 in edges["bottom"], out
    # No pane on top; past what the panes' minimum sizes allow; no pane on the left once the
    # Editor is hidden: each says where the edge stopped.
    assert len(logged) == 3, out
    assert logged[0].startswith("Demo: @viewport top 200:") and "no pane is docked on its top" in logged[0], out
    assert logged[1].startswith("Demo: @viewport left 1275:") and "minimum sizes" in logged[1], out
    assert logged[2].startswith("Demo: @viewport left 300:") and "no pane is docked on its left" in logged[2], out


BANDS_DRIVER = '''
import json, os, tempfile
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PySide6.QtGui import QColor, QImage, QPainter, QPixmap
from PySide6.QtWidgets import QApplication
app = QApplication([])
from belfryscad.settings import use_scratch_settings
use_scratch_settings(tempfile.mkdtemp(prefix="belfryscad-test-"), seed=False)
from belfryscad.window.main_window import MainWindow
from belfryscad.window.demo_player import _Superimpose, _window_bands
MainWindow._render = lambda *a, **k: None
w = MainWindow(); w.resize(1920, 1080); w.show(); app.processEvents()
top, bottom = _window_bands(w)
# authored at 1920x1080: red over the toolbars, blue over the status bar, green between
img = QImage(1920, 1080, QImage.Format.Format_RGB32); img.fill(QColor("green"))
p = QPainter(img)
p.fillRect(0, 0, 1920, top, QColor("red")); p.fillRect(0, 1080 - bottom, 1920, bottom, QColor("blue"))
p.end()
w.resize(1280, 720); app.processEvents()
o = _Superimpose(w, QPixmap.fromImage(img)); app.processEvents()
shot = o.grab().toImage()
col = [shot.pixelColor(640, y).name() for y in range(shot.height())]
print("RESULT" + json.dumps({"bands": [top, bottom], "now": list(_window_bands(w)), "col": col}), flush=True)
from belfryscad.main import hard_exit; hard_exit(0)
'''


def test_super_keeps_the_toolbar_and_status_bar_rows_at_their_height():
    r = subprocess.run([sys.executable, "-c", BANDS_DRIVER], capture_output=True, text=True, timeout=120)
    line = next((l for l in r.stdout.splitlines() if l.startswith("RESULT")), None)
    assert line, r.stdout + r.stderr
    out = json.loads(line[6:])
    top, bottom = out["bands"]
    assert top > 0 and bottom > 0 and out["now"] == [top, bottom], out   # fixed whatever the size
    col = out["col"]
    def run_of(colour):
        ys = [y for y, c in enumerate(col) if c == colour]
        return ys[0], ys[-1] + 1
    # Exact edges, give or take the one row smoothing blends at each seam.
    assert abs(run_of("#ff0000")[0]) <= 0 and abs(run_of("#ff0000")[1] - top) <= 1, (top, col[:top + 3])
    assert abs(run_of("#0000ff")[0] - (len(col) - bottom)) <= 1 and run_of("#0000ff")[1] == len(col), bottom


def test_projection_parses():
    assert parse("@projection ortho\n@Projection ORTHOGRAPHIC // flat\n@projection perspective\n") == [
        ("projection", True), ("projection", True), ("projection", False)]


PROJECTION_DRIVER = '''
import json, os, tempfile, time
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PySide6.QtCore import QEventLoop, QTimer
from PySide6.QtWidgets import QApplication
app = QApplication([])
from belfryscad.settings import use_scratch_settings
use_scratch_settings(tempfile.mkdtemp(prefix="belfryscad-test-"), seed=False)
from belfryscad.window.main_window import MainWindow
MainWindow._render = lambda *a, **k: None
def run(ms):
    loop = QEventLoop(); QTimer.singleShot(ms, loop.quit); loop.exec()
w = MainWindow(); w.show(); app.processEvents()
cam = w._viewport._renderer.camera
def state():
    return [cam.orthographic, w._act_perspective.isChecked(), w._perspective_pref]
def play(text):
    d = tempfile.mkdtemp(); p = os.path.join(d, "t.demo")
    open(p, "w").write(text)
    w._play_demo(p)
    t0 = time.monotonic()
    while w._demo_player is not None and time.monotonic() - t0 < 20:
        run(20)
before = state()
play("@projection ortho\\n")
ortho = state()
play("@projection perspective\\n@projection ortho\\n")
again = state()
w._act_perspective.setChecked(True)          # the user picks perspective from the View menu
user = state()
print("RESULT" + json.dumps({"before": before, "ortho": ortho, "again": again, "user": user}), flush=True)
from belfryscad.main import hard_exit; hard_exit(0)
'''


def test_projection_sets_the_view_but_not_the_saved_preference():
    r = subprocess.run([sys.executable, "-c", PROJECTION_DRIVER], capture_output=True, text=True, timeout=120)
    line = next((l for l in r.stdout.splitlines() if l.startswith("RESULT")), None)
    assert line, r.stdout + r.stderr
    out = json.loads(line[6:])
    assert out["before"] == [False, True, None], out    # perspective, the default
    assert out["ortho"] == [True, False, True], out     # orthographic, menu unticked, preference kept
    assert out["again"] == [True, False, True], out     # a second demo still remembers the first preference
    assert out["user"] == [False, True, None], out      # the user's own choice is what gets saved
