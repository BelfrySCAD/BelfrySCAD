"""Switching to a tab shows that tab's model (#1292).

Qt widgets, so it runs in a subprocess (offscreen)."""
import json
import os
import subprocess
import sys

DRIVER = r'''
import json, os, sys, tempfile, time
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PySide6.QtWidgets import QApplication
app = QApplication([])
from belfryscad.settings import app_settings, use_scratch_settings
use_scratch_settings(tempfile.mkdtemp(prefix="belfryscad-test-"), seed=False)
import numpy as np
import belfryscad.window.main_window as mw
from belfryscad.window.viewport import Measurement
d = os.path.realpath(tempfile.mkdtemp())
def path(name, text):
    p = os.path.join(d, name); open(p, "w").write(text); return p
w = mw.MainWindow(); w.skip_unsaved_prompts = True
started = []
real_render = w._render
w._render = lambda *a, **k: (started.append(1), real_render(*a, **k))[1]

def wait(cond, secs=60):
    end = time.time() + secs
    while not cond() and time.time() < end:
        app.processEvents(); time.sleep(0.01)
    assert cond(), "timed out"
def pump():
    for _ in range(10): app.processEvents(); time.sleep(0.005)
def settle():
    pump(); wait(lambda: not w._render_jobs); pump()
    wait(lambda: not w._render_jobs); pump()    # one a finished one started
def width():
    """The size in X of what is on screen, or None for nothing."""
    vs = [np.asarray(b.body.to_mesh().vert_properties[:, :3]) for b in w._bodies]
    return round(float(max(v[:, 0].max() for v in vs) - min(v[:, 0].min() for v in vs)), 3) if vs else None
def ruler(n):
    return Measurement("distance", [np.zeros(3), np.array([n, 0.0, 0.0])], ["vertex", "vertex"])
def measured():
    """What is measured, where MainWindow and the drawing agree."""
    assert w._measurements == w._viewport._measurements
    return [m.value() for m in w._measurements]
def click(tab):
    i = w._tabs.indexOf(tab)
    w._tabs.tab_bar.tabBarClicked.emit(i); w._tabs.tab_bar.setCurrentIndex(i); settle()
def renders(do):
    n = len(started); do(); settle(); return len(started) - n
def open_(name, text, **k):
    w.open_file_by_path(path(name, text), **k); settle(); return w._current_tab()

errors = []
sys.excepthook = lambda *e: errors.append(repr(e[1]))
out = {}
a = open_("a.scad", "cube(1);")
b = open_("b.scad", "cube(20);")
out["b_open"] = width()
cam = w._viewport._renderer.camera
cam.distance = 777.0; cam.azimuth = 12.0
w._measurements = [ruler(3)]; w._viewport.set_measurements(w._measurements)
out["kept_renders"] = renders(lambda: click(a))
out["a_shown"] = (width(), w._rendered_tab is a, measured(), round(cam.distance) != 777)
w._cycle_tab(1); settle()
out["b_shown"] = (width(), w._rendered_tab is b, measured(), cam.distance, cam.azimuth)

# A Render stays one: Export need not render again.
w._render(preview=False); settle()
click(a); click(b)
out["still_a_render"] = w._needs_render()

# Never previewed: previewed on the first switch, and only then.
c = open_("c.scad", "cube(5);", render=False)
out["reveal_leaves_the_screen"] = width()
out["first_switch"] = (renders(lambda: click(c)), width())
click(a)
out["second_switch"] = (renders(lambda: click(c)), width())

# A library draws nothing, so its view is empty; the other model keeps its own.
def said(): return w._console.toPlainText()
lib = open_("lib.scad", "module m() { cube(3); }", render=False)
w._measurements = [ruler(4)]; w._viewport.set_measurements(w._measurements)
out["library"] = (renders(lambda: click(lib)), width(), measured(),
                  "no geometry produced" in said() and "Nothing to show" not in said())
click(c)
out["after_library"] = (width(), measured())
out["library_again"] = (renders(lambda: click(lib)), width(), "Nothing to show" in said())
# A model that uses it stays, measurements and all: that is what its code is for.
user = open_("user.scad", "use <lib.scad>\nm();")
w._measurements = [ruler(6)]; w._viewport.set_measurements(w._measurements)
out["used"] = (renders(lambda: click(lib)), width(), w._rendered_tab is user, measured())
deep = open_("deep.scad", "module n() { cube(4); }", render=False)
path("mid.scad", "include <deep.scad>\nmodule mid() { n(); }")
click(user); user.editor.setPlainText("use <mid.scad>\nmid();")     # not saved
w._render(); settle()
out["used_first_time"] = (renders(lambda: click(deep)), width())
out["no_longer_used"] = (renders(lambda: click(lib)), width())
# So does one that has no file yet.
w._new_document(); new = w._current_tab()
new.editor.setPlainText(f"use <{lib.file_path}>\nm();"); w._render(); settle()
out["used_by_untitled"] = (renders(lambda: click(lib)), width())
# A script that fails has nothing to show either, but its own last model.
click(c)
bad = open_("bad.scad", "cube(", render=False)
out["failed"] = (renders(lambda: click(bad)), width())
bad.editor.setPlainText("cube(13);"); w._render(); settle()
bad.editor.setPlainText("cube("); w._render(); settle()
click(c); click(bad)
out["failed_later"] = width()
# Neither is a script for the demo player OpenSCAD code.
demo = open_("t.demo", "@open a.scad", render=False)
out["demo"] = renders(lambda: click(demo))

# Closing the tab in front shows the one behind it.
click(b)
x = open_("x.scad", "cube(9);")
w._close_tab(w._tabs.indexOf(x)); settle()
cur = w._current_tab()
out["after_close"] = (w._rendered_tab is cur) or cur in (lib, demo)
out["closed_forgotten"] = x.model is None and x not in w._model_tabs

# Its file changed while it was behind: shown, then previewed anew.
click(c); click(a)
path("c.scad", "cube(7);"); w._reload_one(c.file_path, force=True)
out["stale"] = (renders(lambda: click(c)), width())

# Switching away during a render leaves it be; the new tab shows after it.
click(a)
a.editor.setPlainText("cube(2);")
w._render()
i = w._tabs.indexOf(b)
w._tabs.tab_bar.tabBarClicked.emit(i); w._tabs.tab_bar.setCurrentIndex(i)
settle()
out["render_behind"] = (width(), w._rendered_tab is b)
click(a)
out["and_was_kept"] = width()
# To one that drew nothing: it says why the view is empty, once.
w._render(); click(lib)
out["library_behind"] = (width(), said().count("Nothing to show"))

# A first preview another tab's render cuts short is made on the next switch;
# one the user cancels is not.
for how in ("cut_short", "cancelled"):
    s = open_(how + ".scad", "for (i = [0:3000]) translate([i, 0, 0]) sphere(1);", render=False)
    i = w._tabs.indexOf(s)
    w._tabs.tab_bar.tabBarClicked.emit(i); wait(lambda: w._render_jobs)
    if how == "cut_short":
        w._tabs.setCurrentIndex(w._tabs.indexOf(b)); w._render()
    else:
        w._cancel_busy()
    settle(); s.editor.setPlainText("cube(8);"); click(a)
    out[how] = renders(lambda: click(s))

# The switched-to tab is previewed even if events are handled between the
# render landing and its thread ending.
late = open_("late.scad", "cube(11);", render=False)
w._tabs.setCurrentIndex(w._tabs.indexOf(b))
real_done = w._on_render_thread_done
def slow_done(tab):
    real_done(tab)
    app.processEvents()
w._on_render_thread_done = slow_done
w._render(); i = w._tabs.indexOf(late)
w._tabs.tab_bar.tabBarClicked.emit(i); w._tabs.tab_bar.setCurrentIndex(i)
settle()
w._on_render_thread_done = real_done
out["late"] = (width(), w._rendered_tab is late)

# A tab closed during its render is let go of.
gone = open_("gone.scad", "cube(12);", render=False)
w._render(); w._close_tab(w._tabs.indexOf(gone)); settle()
out["gone"] = gone in w._model_tabs

# Only so many models are held.
many = [open_(f"m{n}.scad", f"cube({n + 30});") for n in range(6)]
out["held"] = sum(t.model is not None for t in map(w._tabs.widget, range(w._tabs.count())))
out["dropped_is_previewed"] = (renders(lambda: click(many[0])), width())

# Preview on opening is off: a file that hangs must stay unrun.
app_settings().setValue("render/onOpen", False)
off = open_("off.scad", "cube(6);", render=False)
out["off"] = renders(lambda: click(off))
assert not errors, errors
print(json.dumps(out)); sys.stdout.flush(); from belfryscad.main import hard_exit; hard_exit(0)
'''


def test_switching_tabs_shows_their_models():
    env = dict(os.environ, QT_QPA_PLATFORM="offscreen")
    proc = subprocess.run([sys.executable, "-c", DRIVER], capture_output=True, text=True, env=env, timeout=180)
    assert proc.returncode == 0, proc.stderr[-3000:]
    out = json.loads(proc.stdout.strip().splitlines()[-1])
    assert out["b_open"] == 20
    assert out["kept_renders"] == 0
    assert out["a_shown"] == [1, True, [], True]
    assert out["b_shown"] == [20, True, [3], 777, 12]
    assert out["still_a_render"] is False
    assert out["reveal_leaves_the_screen"] == 20
    assert out["first_switch"] == [1, 5] and out["second_switch"] == [0, 5]
    assert out["library"] == [1, None, [], True]
    assert out["after_library"] == [5, [4]]
    assert out["library_again"] == [0, None, True]
    assert out["used"] == [0, 3, True, [6]]
    assert out["used_first_time"] == [1, 4] and out["no_longer_used"] == [0, None]
    assert out["used_by_untitled"] == [0, 3]
    assert out["failed"] == [1, None] and out["failed_later"] == 13
    assert out["demo"] == 0
    assert out["after_close"] and out["closed_forgotten"]
    assert out["stale"] == [1, 7]
    assert out["render_behind"] == [20, True] and out["and_was_kept"] == 2
    assert out["library_behind"] == [None, 1]
    assert (out["cut_short"], out["cancelled"]) == (1, 0)
    assert out["late"] == [11, True] and out["gone"] is False
    assert out["held"] == 4 and out["dropped_is_previewed"] == [1, 30]
    assert out["off"] == 0
