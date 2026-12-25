"""STEP export through an installed FreeCAD (belfryscad/step_export.py)."""
import stat
import sys

import pytest

from belfryscad import exporters, step_export

FREECAD = step_export.find_freecad()


def geometry_for(src, tmp_path):
    from openscad_cpp_evaluator import Evaluator
    f = tmp_path / "m.scad"
    f.write_text(src)
    ev = Evaluator()
    ev.evaluate(str(f), {})
    return ev.geometry


# --- finding it --------------------------------------------------------
def test_macos_looks_in_either_applications_folder():
    p = "/Users/me/Applications/FreeCAD.app/Contents/Resources/bin/freecadcmd"
    assert step_export.find_freecad("darwin", {"HOME": "/Users/me"}, exists={p}.__contains__,
                                    which=lambda c: None) == p


def test_windows_takes_the_newest_version():
    def globber(pattern):
        assert pattern.endswith(r"FreeCAD*\bin\FreeCADCmd.exe")
        return [r"C:\PF\FreeCAD 26.3\bin\FreeCADCmd.exe", r"C:\PF\FreeCAD 1.0\bin\FreeCADCmd.exe"]
    assert "26.3" in step_export.find_freecad("win32", {"ProgramFiles": r"C:\PF"}, globber=globber,
                                              which=lambda c: None)


def test_linux_looks_on_the_path_and_a_flatpak_cannot():
    which = {"FreeCADCmd": "/usr/bin/FreeCADCmd"}.get
    assert step_export.find_freecad("linux", {}, which=which) == "/usr/bin/FreeCADCmd"
    assert step_export.find_freecad("linux", {"FLATPAK_ID": "x"}, which=which) is None


# --- what FreeCAD is handed --------------------------------------------
def test_shapes_freecad_gets_wrong_are_finished_here(tmp_path):
    g = geometry_for("cylinder(h=5, r=3); hull() { cube(1); translate([9,0,0]) sphere(1); } "
                     "sphere(2, $fn=6); resize([4,0,0], auto=true) cube([1,2,3]);", tmp_path)
    text, kinds = step_export.prepare(g, tmp_path)
    assert "cylinder($fn = 0," in text
    assert text.count("polyhedron(") == 3
    assert not any(k in text for k in ("hull(", "sphere(", "resize("))
    assert kinds == ["hull()", "resize()", "sphere()"]


def test_circles_are_round_from_16_sides_and_polygons_below(tmp_path):
    g = geometry_for("cylinder(h=5, r=3, $fn=64); cylinder(h=5, r=3, $fn=6);", tmp_path)
    text, kinds = step_export.prepare(g, tmp_path)
    assert "$fn = 0," in text and "$fn = 6," in text and "$fn = 64" not in text
    assert kinds == []


def test_a_twisted_extrusion_is_finished_and_a_straight_one_is_not(tmp_path):
    g = geometry_for("linear_extrude(5, twist=90, slices=9) translate([9,0]) square(2); linear_extrude(5) square(2);",
                     tmp_path)
    text, kinds = step_export.prepare(g, tmp_path)
    assert text.count("linear_extrude(") == 1 and kinds == ["linear_extrude() with twist"]


def test_faces_run_counter_clockwise_for_freecad():
    """Clockwise, as OpenSCAD has them, FreeCAD builds the solid inside out,
    flips a flag to make its volume positive, and joins it as a hole."""
    text = "cube(1);\npolyhedron(points = [[0, 1, 2]], faces = [[0, 1, 2], [3, 10, 4]], convexity = 1);\n"
    assert step_export.for_freecad(text) == (
        "union() {\ncube(1);\npolyhedron(points = [[0, 1, 2]], faces = [[0, 2, 1], [3, 4, 10]], convexity = 1);\n}\n")


def test_a_2d_model_is_refused(tmp_path):
    with pytest.raises(RuntimeError, match="not a 3D object"):
        step_export.export_step(str(tmp_path / "m.step"), geometry_for("square(3);", tmp_path), freecad="unused")


# --- running it --------------------------------------------------------
def fake_freecad(tmp_path, body):
    """A stand-in for freecadcmd: the same command line, no FreeCAD."""
    f = tmp_path / "freecadcmd"
    f.write_text(f"#!{sys.executable}\nimport os, sys, time\n{body}\n")
    f.chmod(f.stat().st_mode | stat.S_IXUSR)
    return str(f)


def test_without_freecad_it_says_what_is_missing(tmp_path, monkeypatch):
    monkeypatch.setattr(step_export, "find_freecad", lambda: None)
    with pytest.raises(RuntimeError, match="needs FreeCAD"):
        exporters.export_model(str(tmp_path / "m.step"), geometry_for("cube(1);", tmp_path))


@pytest.mark.skipif(sys.platform == "win32", reason="the stand-in is a shebang script")
def test_a_failure_carries_freecads_words_and_leaves_the_old_file(tmp_path):
    out = tmp_path / "m.step"
    out.write_text("old")
    cad = fake_freecad(tmp_path, "print('ValueError: Null input shape'); sys.exit(0)")
    with pytest.raises(RuntimeError, match="Null input shape"):
        step_export.export_step(str(out), geometry_for("cube(1);", tmp_path), freecad=cad)
    assert out.read_text() == "old"


@pytest.mark.skipif(sys.platform == "win32", reason="the stand-in is a shebang script")
def test_a_wait_that_says_no_stops_freecad(tmp_path):
    cad = fake_freecad(tmp_path, "time.sleep(60)")
    with pytest.raises(step_export.Cancelled):
        step_export.export_step(str(tmp_path / "m.step"), geometry_for("cube(1);", tmp_path), freecad=cad,
                                wait=lambda: False)
    assert not (tmp_path / "m.step").exists()


@pytest.mark.skipif(sys.platform == "win32", reason="the stand-in is a shebang script")
@pytest.mark.parametrize("exact", ["raise ValueError('no')", "open(d + '/volume', 'w').write('0')"])
def test_a_wrong_solid_is_replaced_by_the_finished_mesh(exact, tmp_path):
    cad = fake_freecad(tmp_path, f"""d = os.environ['BELFRYSCAD_STEP_DIR']
open(d + '/out.step', 'w').write('x')
if 'cylinder' in open(d + '/model.csg').read():
    {exact}
else:
    open(d + '/volume', 'w').write('141.28')""")
    out = tmp_path / "m.step"
    problems = step_export.export_step(str(out), geometry_for("cylinder(h=5, r=3, $fn=99);", tmp_path), freecad=cad)
    assert out.exists()
    assert any("whole model" in p for p in problems)


@pytest.mark.skipif(sys.platform == "win32", reason="the stand-in is a shebang script")
def test_a_solid_wrong_both_ways_is_refused(tmp_path):
    cad = fake_freecad(tmp_path, "d = os.environ['BELFRYSCAD_STEP_DIR']\n"
                                 "open(d + '/out.step', 'w').write('x'); open(d + '/volume', 'w').write('0.5')")
    with pytest.raises(RuntimeError, match="volume"):
        step_export.export_step(str(tmp_path / "m.step"), geometry_for("cube(1);", tmp_path), freecad=cad)
    assert not (tmp_path / "m.step").exists()


# --- the real thing ----------------------------------------------------
@pytest.mark.skipif(FREECAD is None, reason="FreeCAD is not installed")
@pytest.mark.parametrize("src,curves", [
    ("difference() { cube([40,40,6]); for (x=[10,30]) translate([x,20,-1]) cylinder(d=8, h=25); }", 2),
    # FreeCAD's own importer stops at each of these two (#1173)
    ("intersection() { cube(4); linear_extrude(5) square(3); cube(2); }", 0),
    ("union() { cube(4); difference() { translate([9,0,0]) cylinder(h=4, r=3); translate([9,0,-1]) cylinder(h=9, r=1); } }", 2),
    ("cube(3); translate([2,2,2]) cube(3);", 0),
    ("hull() { cube(2); translate([9,0,0]) sphere(2); } translate([0,20,0]) minkowski() { cube(4); sphere(1); }", 0),
    # a mesh joined to a cylinder, and one with a hollow inside
    ("union() { hull() { cube(9); translate([0,0,9]) cube(4); } translate([5,5,5]) cylinder(h=9, r=2); }", 1),
    ("simplify(0) difference() { cube(9); translate([2,2,2]) cube(5); } translate([20,0,0]) cube(1);", 0),
    ("translate([20,0,0]) resize([10,0,0], auto=true) cube([1,2,3]); linear_extrude(2) text(\"8oO\");", 0),
])
def test_real_freecad_writes_the_same_solid(src, curves, tmp_path):
    out = tmp_path / "m.step"
    problems = exporters.export_model(str(out), geometry_for(src, tmp_path))
    assert not [p for p in problems if "whole model" in p]
    text = out.read_text()
    assert text.startswith("ISO-10303-21;")
    assert text.count("CYLINDRICAL_SURFACE") == curves


# --- in the window -----------------------------------------------------
WINDOW_DRIVER = '''
import json, os, sys, tempfile, time
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PySide6.QtCore import QEventLoop, QTimer
from PySide6.QtWidgets import QApplication, QProgressDialog
app = QApplication([])
from belfryscad.settings import use_scratch_settings
use_scratch_settings(tempfile.mkdtemp(prefix="belfryscad-test-"), seed=False)
from belfryscad import step_export
step_export.find_freecad = lambda: sys.argv[1]
from belfryscad.window.main_window import MainWindow
d = os.path.realpath(tempfile.mkdtemp())
open(os.path.join(d, "a.scad"), "w").write("cube(1);\\n")
w = MainWindow(); w.show(); app.processEvents()
w.open_file_by_path(os.path.join(d, "a.scad"))
t0 = time.monotonic()
while w._render_busy() and time.monotonic() - t0 < 30:
    loop = QEventLoop(); QTimer.singleShot(50, loop.quit); loop.exec()
seen = []
def cancel():
    seen.extend(p.labelText() for p in w.findChildren(QProgressDialog) if p.isVisible())
    for p in w.findChildren(QProgressDialog): p.cancel()
QTimer.singleShot(1500, cancel)
t0 = time.monotonic()
problem = w.write_export(os.path.join(d, "out.step"))
print("RESULT" + json.dumps({"problem": problem, "seen": seen, "took": time.monotonic() - t0,
                             "file": os.path.exists(os.path.join(d, "out.step"))}), flush=True)
from belfryscad.main import hard_exit; hard_exit(0)
'''


@pytest.mark.skipif(sys.platform == "win32", reason="the stand-in is a shebang script")
def test_cancel_in_the_window_stops_the_export_quietly(tmp_path):
    import json
    import subprocess
    cad = fake_freecad(tmp_path, "time.sleep(60)")
    r = subprocess.run([sys.executable, "-c", WINDOW_DRIVER, cad], capture_output=True, text=True, timeout=120)
    line = next((s for s in r.stdout.splitlines() if s.startswith("RESULT")), None)
    assert line, r.stdout + r.stderr
    out = json.loads(line[6:])
    assert out["seen"] == ["FreeCAD is writing the STEP file…"]
    assert out["problem"] is None and not out["file"] and out["took"] < 30
