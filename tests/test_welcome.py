"""The Welcome window (OpenSCAD's LaunchingScreen): recent files and
examples, one double-click away, shown at startup without a file.

The window is driven in a subprocess, since it needs a MainWindow and
MainWindow needs GL.
"""
import hashlib
import os
import json
import subprocess
import sys

import pytest

from belfryscad.window.main_window import example_categories, examples_dir


def test_example_categories_follow_the_manifest():
    manifest = json.loads((examples_dir() / "examples.json").read_text(encoding="utf-8"))
    got = {cat: [p.name for p in paths] for cat, paths in example_categories()}
    assert got == manifest


def test_the_window_opens_recents_and_examples(tmp_path):
    scad = tmp_path / "mine.scad"
    scad.write_text("cube(1);\n")
    driver = tmp_path / "_welcome.py"
    driver.write_text(f'''
import json, tempfile
from PySide6.QtWidgets import QApplication
app = QApplication([])
from belfryscad.settings import app_settings, use_scratch_settings
use_scratch_settings(tempfile.mkdtemp(prefix="belfryscad-welcome-"), seed=False)
app_settings().setValue("recentFiles", [{str(scad)!r}])
from belfryscad.window.main_window import MainWindow
w = MainWindow(); w.skip_unsaved_prompts = True
help_menu = next(m for m in w.menuBar().findChildren(type(w.menuBar().addMenu("x")))
                 if m.title().replace("&", "") == "Help")
out = {{"in_help": "Welcome Screen…" in [a.text().replace("&", "") for a in help_menu.actions()]}}

dlg = w.show_welcome()
out["recents"] = [dlg.recent_list.item(i).text() for i in range(dlg.recent_list.count())]
out["categories"] = [dlg.example_tree.topLevelItem(i).text(0)
                     for i in range(dlg.example_tree.topLevelItemCount())]
out["open_recent_enabled_before"] = dlg.open_recent_btn.isEnabled()
dlg.recent_list.setCurrentRow(0)
out["open_recent_enabled_after"] = dlg.open_recent_btn.isEnabled()
dlg.open_recent_btn.click()
out["opened"] = str(w._current_tab().file_path)

dlg = w.show_welcome()
leaf = dlg.example_tree.topLevelItem(0).child(0)
dlg.example_tree.itemActivated.emit(leaf, 0)
tab = w._current_tab()
out["example_tab_path"] = tab.file_path
out["example_suggested"] = tab.suggested_name
out["example_has_text"] = bool(tab.editor.toPlainText().strip())

dlg = w.show_welcome()
dlg.dont_show.setChecked(True)
out["pref"] = app_settings().value("app/showWelcome", True, type=bool)
dlg.close()
w.close()
print(json.dumps(out))
''', encoding="utf-8")  # the … in "Welcome Screen…"; Windows defaults to cp1252
    res = subprocess.run([sys.executable, str(driver)], capture_output=True, text=True,
                         env={"QT_QPA_PLATFORM": "offscreen", "PATH": "/usr/bin:/bin",
                              # Windows OpenSSL (Python 3.14) cannot start without it
                              "SYSTEMROOT": os.environ.get("SYSTEMROOT", ""),
                              "HOME": str(tmp_path),
                              # Path.home() on Windows reads USERPROFILE, not HOME
                              "USERPROFILE": str(tmp_path)})
    assert res.returncode == 0, res.stderr
    out = json.loads(res.stdout.strip().splitlines()[-1])
    assert out["in_help"]
    assert out["recents"] == ["mine.scad"]
    assert out["categories"] == [c for c, _ in example_categories()]
    assert out["open_recent_enabled_before"] is False and out["open_recent_enabled_after"] is True
    assert out["opened"] == str(scad.resolve()), res.stderr  # a slot's exception only reaches stderr
    # An example opens as an untitled, editable copy, not the bundled file.
    assert out["example_tab_path"] is None
    assert out["example_suggested"] == example_categories()[0][1][0].name
    assert out["example_has_text"]
    assert out["pref"] is False


def test_the_logo_mesh_and_icons_were_made_from_the_current_scad():
    """resources/belfryscad.scad is the source of every icon and of the
    Welcome window's live logo. Edit it without re-running
    `uv run python scripts/make_icons.py` and they are all stale."""
    import numpy as np
    from pathlib import Path
    from belfryscad.window import welcome

    data = np.load(welcome._LOGO_MESH)
    source = Path(__file__).parent.parent / "resources" / "belfryscad.scad"
    # As make_icons.py hashes it: git on Windows checks the file out as CRLF.
    text = source.read_text(encoding="utf-8").replace("\r\n", "\n")
    assert str(data["source_sha256"]) == hashlib.sha256(text.encode("utf-8")).hexdigest(), (
        "resources/belfryscad.scad changed: run `uv run python scripts/make_icons.py`")
    bodies = [k for k in data.files if k.startswith("v")]
    assert bodies and all(len(data["t" + k[1:]]) and data["c" + k[1:]].shape == (4,) for k in bodies)


@pytest.mark.parametrize("platform", ["darwin", "win32"])
def test_at_startup_the_main_window_waits_for_welcome(tmp_path, platform):
    """The main window appears only once Welcome is dismissed or bypassed.
    Off macOS it does not own Welcome: Windows gives an owned window no
    taskbar button, so the app looked as if it was not running (#1295)."""
    scad = tmp_path / "mine.scad"
    scad.write_text("cube(1);\n")
    driver = tmp_path / "_startup.py"
    driver.write_text(f'''
import gc, json, sys, tempfile
from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QApplication
app = QApplication([])
from belfryscad.settings import use_scratch_settings
use_scratch_settings(tempfile.mkdtemp(prefix="belfryscad-startup-"), seed=False)
from belfryscad.window.main_window import MainWindow
out = {{}}

def fresh():
    w = MainWindow(); w.skip_unsaved_prompts = True
    real, sys.platform = sys.platform, {platform!r}
    try:
        return w, w.show_welcome(startup=True)
    finally:
        sys.platform = real

# Dismissed by its close box.
w, dlg = fresh()
out["hidden_while_up"] = not w.isVisible() and dlg.isVisible()
out["owned"] = dlg.parentWidget() is w
dlg.close()
out["shown_after_close"] = w.isVisible()
w.close()

# New at startup goes to the empty document already there.
w, dlg = fresh()
tabs = w._tabs.count()
next(b for b in dlg.findChildren(type(dlg.open_recent_btn)) if b.text() == "New").click()
out["new_shows"] = w.isVisible()
out["new_adds_no_tab"] = w._tabs.count() == tabs
w.close()

# Open, cancelled: Welcome stays, the main window stays hidden.
w, dlg = fresh()
w._choose_files = lambda parent=None: []
dlg._open_files()
out["cancel_keeps_welcome"] = dlg.isVisible() and not w.isVisible()
# Then bypassed: a file arrives from elsewhere (Finder, a second launch).
w.open_file_by_path({str(scad)!r}, render=False)
out["bypass_shows"] = w.isVisible() and not dlg.isVisible()
out["bypass_opened"] = str(w._current_tab().file_path)
w.close()

# As main.py runs it: nobody keeps the dialog, and the app goes on after it.
w, dlg = fresh()
new = next(b for b in dlg.findChildren(type(dlg.open_recent_btn)) if b.text() == "New")
del dlg
# Garbage collected while it is still closing.
show = w.show
w.show = lambda: (gc.collect(), show())
quits = []
app.lastWindowClosed.connect(lambda: quits.append(1))
QTimer.singleShot(50, new.click)
QTimer.singleShot(400, app.exit)
app.exec()
out["unheld_shows"] = w.isVisible() and not quits
w.close()
print(json.dumps(out))
''', encoding="utf-8")
    res = subprocess.run([sys.executable, str(driver)], capture_output=True, text=True,
                         env={"QT_QPA_PLATFORM": "offscreen", "PATH": "/usr/bin:/bin",
                              # Windows OpenSSL (Python 3.14) cannot start without it
                              "SYSTEMROOT": os.environ.get("SYSTEMROOT", ""),
                              "HOME": str(tmp_path), "USERPROFILE": str(tmp_path)})
    assert res.returncode == 0, res.stderr
    out = json.loads(res.stdout.strip().splitlines()[-1])
    assert out["hidden_while_up"] and out["shown_after_close"]
    assert out["owned"] == (platform == "darwin")
    assert out["unheld_shows"]
    assert out["new_shows"] and out["new_adds_no_tab"]
    assert out["cancel_keeps_welcome"]
    assert out["bypass_shows"] and out["bypass_opened"] == str(scad.resolve())
