"""#1110: Customizer groups are collapsible sections in one list, not tabs."""
import json
import subprocess
import sys

DRIVER = '''
import json, os, tempfile
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PySide6.QtWidgets import QApplication, QToolButton
app = QApplication([])
from belfryscad.settings import use_scratch_settings
use_scratch_settings(tempfile.mkdtemp(prefix="belfryscad-test-"), seed=False)
from belfryscad.window.customizer import CustomizerPane
pane = CustomizerPane(); pane.resize(300, 600); pane.show()
# #1150: a section shown before it had a parent was a window of its own,
# a blank one flashing up per section on every rebuild.
from PySide6.QtCore import QObject, QEvent
class Windows(QObject):
    shown = []
    def eventFilter(self, obj, ev):
        if ev.type() == QEvent.Type.Show and obj.isWidgetType() and obj.isWindow() and obj is not pane:
            self.shown.append(type(obj).__name__)
        return False
windows = Windows(); app.installEventFilter(windows)
src = "/* [Size] */\\nw = 3;\\nh = 4;\\n/* [Look] */\\nr = 1;\\n/* [Extra] */\\nn = 2;\\n"
pane.set_source(src); app.processEvents()
def headers():
    return [b for b in pane._sections.widget().findChildren(QToolButton) if b.isCheckable()]
out = {"names": [b.text() for b in headers()]}
headers()[1].click(); app.processEvents()      # close Look
out["closed_after_click"] = sorted(pane._collapsed)
out["new_param_group"] = pane._current_tab_name()
pane.set_source(src + "/* [More] */\\nm = 1;\\n"); app.processEvents()   # a rebuild
out["after_rebuild"] = [(b.text(), b.isChecked()) for b in headers()]
pane.set_source("w = 3;\\n"); app.processEvents()
out["single_group_headers"] = len(headers())
out["windows_shown"] = windows.shown
print("RESULT" + json.dumps(out), flush=True)
from belfryscad.main import hard_exit; hard_exit(0)
'''


def test_groups_are_collapsible_sections():
    r = subprocess.run([sys.executable, "-c", DRIVER], capture_output=True, text=True, timeout=120)
    line = next((l for l in r.stdout.splitlines() if l.startswith("RESULT")), None)
    assert line, r.stdout + r.stderr
    out = json.loads(line[6:])
    assert out == {"names": ["Size", "Look", "Extra"], "closed_after_click": ["Look"],
                   "new_param_group": "Look",
                   "after_rebuild": [["Size", True], ["Look", False], ["Extra", True], ["More", True]],
                   "single_group_headers": 0, "windows_shown": []}, out


ROWS_DRIVER = '''
import json, os, tempfile
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PySide6.QtWidgets import QApplication, QAbstractSpinBox, QLabel
app = QApplication([])
from belfryscad.settings import use_scratch_settings
use_scratch_settings(tempfile.mkdtemp(prefix="belfryscad-test-"), seed=False)
from belfryscad.window.customizer import CustomizerPane
pane = CustomizerPane(); pane.resize(300, 800); pane.show()   # the issue's pane was ~310
src = ("/* [A] */\\n// Width of the shelf, in millimetres\\nshelf__width = 120; // [10:300]\\n"
       "/* [B] */\\ncount = 3;\\noffset = [1, 2, 3];\\n")
pane.set_source(src); app.processEvents()
page = pane._sections.widget()
spins = [s for s in page.findChildren(QAbstractSpinBox) if s.isVisible()]
edges = {(s.mapTo(page, s.rect().topRight()).x(), s.width()) for s in spins[:2]}
print("WIDTHS", page.width(), page.minimumSizeHint().width(), pane._sections.viewport().width(),
      [s.width() for s in spins], flush=True)
print("RESULT" + json.dumps({
    "labels": [l.text() for l in page.findChildren(QLabel) if l.isVisible()],
    "tip": page.findChildren(QLabel)[0].toolTip(),
    "aligned": len(edges) == 1,
    "hscroll": pane._sections.horizontalScrollBar().isVisible(),
    "fits": page.width() <= pane._sections.viewport().width(),
}), flush=True)
from belfryscad.main import hard_exit; hard_exit(0)
'''


def test_rows_show_names_and_line_up_across_sections():
    """#1217: name, then description; number boxes at one width and edge in
    every section; no horizontal scroll bar in a narrow pane."""
    r = subprocess.run([sys.executable, "-c", ROWS_DRIVER], capture_output=True, text=True, timeout=120)
    line = next((l for l in r.stdout.splitlines() if l.startswith("RESULT")), None)
    assert line, r.stdout + r.stderr
    out = json.loads(line[6:])
    assert out == {"labels": ["shelf width", "Width of the shelf, in millimetres", "count", "offset"],
                   "tip": "shelf__width", "aligned": True, "hscroll": False, "fits": True}, (out, r.stdout)
