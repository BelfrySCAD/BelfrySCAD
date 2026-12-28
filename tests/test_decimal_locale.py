"""A desktop whose language writes 1.5 as "1,5" must not change how a script's numbers are read:
creating a Qt application switches the whole process to the desktop's number format, and the parser
then read 1.5 as 1. Each case runs in a subprocess, since the format is process-wide."""

import locale
import os
import subprocess
import sys

import pytest

EVALUATE = """
import os, tempfile
def evaluate():
    from openscad_cpp_evaluator import Evaluator
    path = os.path.join(tempfile.mkdtemp(), "m.scad")
    with open(path, "w") as f:
        f.write("echo(1.5, 2.25 * 2);")
    Evaluator(echo_fn=lambda m: print(m, flush=True)).evaluate(path)
"""

GUI = EVALUATE + """
import belfryscad.window.main_window as mw
from belfryscad import main
def window():
    evaluate()
    os._exit(0)
mw.MainWindow = window
main._run_gui([], testing=True)
"""

# No GL needed: the application is made before the GL context is.
OFFSCREEN = EVALUATE + """
import moderngl
from belfryscad.headless_render import _make_offscreen_renderer
def no_gl(**kwargs):
    raise RuntimeError("no GL in this test")
moderngl.create_context = no_gl
_make_offscreen_renderer(None)
evaluate()
"""


def _comma_locale():
    saved = locale.setlocale(locale.LC_NUMERIC)
    try:
        for name in ("de_DE.UTF-8", "de_DE.utf8", "fr_FR.UTF-8", "fr_FR.utf8"):
            try:
                locale.setlocale(locale.LC_NUMERIC, name)
            except locale.Error:
                continue
            if locale.localeconv()["decimal_point"] == ",":
                return name
    finally:
        locale.setlocale(locale.LC_NUMERIC, saved)
    return None


@pytest.mark.parametrize("driver", [GUI, OFFSCREEN], ids=["gui", "offscreen"])
def test_decimals_survive_a_comma_locale(driver):
    name = _comma_locale()
    if name is None:
        pytest.skip("no locale with a decimal comma is installed")
    env = dict(os.environ, LC_ALL=name, QT_QPA_PLATFORM="offscreen")
    run = subprocess.run([sys.executable, "-c", driver], capture_output=True, text=True, env=env, timeout=120)
    assert "ECHO: 1.5, 4.5" in run.stdout, run.stdout + run.stderr
