"""STEP export, done by an installed FreeCAD running without its window.

STEP holds true cylinders and planes, and only a CAD kernel can write one, so
this hands the model to FreeCAD's as `.csg`, the exact shapes the evaluator
resolved, and FreeCAD's own OpenSCAD importer rebuilds them. Bundling the
kernel itself (OpenCASCADE) was ruled out (#1173).

What that importer cannot do, or does differently, is finished here first:
see `prepare`. Qt-free; the caller passes `wait` to keep a window alive.
"""
from __future__ import annotations

import glob
import ntpath
import os
import posixpath
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from belfryscad.eval_stack import on_eval_stack


class Cancelled(Exception):
    """The caller's `wait` returned False."""


#: FreeCAD draws a circle of this many sides or more as a true circle
#: (its useMaxFN preference's default), and one of fewer as a polygon.
_ROUND = 16

# Calls FreeCAD hands to OpenSCAD (hull, minkowski), leaves out (projection)
# or sizes by a different rule (resize).
_NEVER = ("hull", "minkowski", "resize", "projection")
# Calls it always rounds, however few sides were asked for.
_ALWAYS_ROUND = ("sphere", "offset")

_CALL = re.compile(r"^(\t*)(\w+)\((.*)$", re.M)
_FN = re.compile(r"\$fn = ([^,)]+)")

# Runs inside FreeCAD. Its importer (26.3) asks a part for its shape before
# computing what the part is made of, which stops it at an extrusion inside an
# intersection(); recomputing the document instead of the part cures that. It
# also builds a polyhedron from loose triangles and merges its coplanar faces
# without checking either result, and both can come out the wrong size. The
# last fuse() is the outermost union(), i.e. the model: the document is also
# full of leftovers.
_SCRIPT = """\
import os, sys
d = os.environ["BELFRYSCAD_STEP_DIR"]
import FreeCAD
sys.path.append(os.path.join(FreeCAD.getHomePath(), "Mod", "OpenSCAD"))
import Part, importCSG
def check(obj):
    if hasattr(obj, "Shape") and obj.Shape.isNull():
        obj.Document.recompute()
importCSG.checkObjShape = check
old = importCSG.p_polyhedron_action
def p_polyhedron_action(p):
    shape = Part.Shape()
    shape.makeShapeFromMesh(([tuple(map(float, v)) for v in p[6]], [tuple(map(int, f)) for f in p[12]]), 1e-7)
    shells = [Part.Solid(shell) for shell in shape.Shells]
    solid = Part.makeCompound([x for x in shells if x.Volume > 0])
    holes = [Part.Solid(x.Shells[0].reversed()) for x in shells if x.Volume < 0]
    if holes:
        solid = solid.cut(holes)
    if len(solid.Solids) == 1:
        solid = solid.Solids[0]
    try:
        merged = solid.removeSplitter()
        if merged.isValid() and abs(merged.Volume - solid.Volume) <= 1e-4 * solid.Volume:
            solid = merged
    except Exception:
        pass
    part = importCSG.doc.addObject("Part::Feature", "polyhedron")
    part.Shape = solid
    p[0] = [part]
p_polyhedron_action.__doc__ = old.__doc__   # its grammar rule, and its place among them
p_polyhedron_action.co_firstlineno = old.__code__.co_firstlineno
importCSG.p_polyhedron_action = p_polyhedron_action
fuse, model = importCSG.fuse, []
def last_fuse(parts, name):
    model[:] = [fuse(parts, name)]
    return model[0]
importCSG.fuse = last_fuse
importCSG.open(os.path.join(d, "model.csg"))
model[0].Document.recompute()
out = os.path.join(d, "out.step")
Part.makeCompound(model[0].Shape.Solids).exportStep(out)
back = Part.Shape()
back.read(out)
with open(os.path.join(d, "volume"), "w") as f:
    f.write(repr(back.Volume))
"""


def find_freecad(platform=None, env=None, exists=os.path.exists, which=shutil.which, globber=glob.glob):
    """FreeCAD's command-line program, or None. As slicers.detect(), nothing
    outside BelfrySCAD's own Flatpak can be run from in there."""
    platform = platform or sys.platform
    env = os.environ if env is None else env
    if env.get("FLATPAK_ID"):
        return None
    if platform == "darwin":
        for root in ("/Applications", posixpath.join(env.get("HOME", ""), "Applications")):
            p = posixpath.join(root, "FreeCAD.app/Contents/Resources/bin/freecadcmd")
            if exists(p):
                return p
    elif platform.startswith("win"):
        roots = [env.get("ProgramFiles")]
        if env.get("LOCALAPPDATA"):
            roots.append(ntpath.join(env["LOCALAPPDATA"], "Programs"))
        for root in filter(None, roots):
            found = globber(ntpath.join(root, r"FreeCAD*\bin\FreeCADCmd.exe"))
            if found:
                return max(found, key=lambda p: tuple(int(n) for n in re.findall(r"\d+", p)))
    return next((p for c in ("freecadcmd", "FreeCADCmd", "freecad.cmd") if (p := which(c))), None)


def _evaluate(text: str, folder: Path, **options):
    from openscad_cpp_evaluator import Evaluator
    src = folder / "step.scad"
    src.write_text(text, encoding="utf-8")
    ev = Evaluator(**options)
    on_eval_stack(ev.evaluate, str(src), {})
    return ev


def _csg(geometry, folder: Path) -> tuple[str, list]:
    from openscad_cpp_evaluator import export_model
    out = folder / "step.csg"
    problems = export_model(str(out), geometry)
    return out.read_text(encoding="utf-8"), problems


def prepare(geometry, folder) -> tuple[str, list]:
    """(the model as `.csg` FreeCAD reads rightly, the calls in it that became
    flat faces).

    Those are turned into meshes by the evaluator, by re-running the text with
    simplify(0) -- which changes nothing -- put before each: a .csg export
    writes a simplify() as its finished shape."""
    folder = Path(folder)
    text, problems = _csg(geometry, folder)
    kinds = [k for p in problems for k in p.rstrip(".").partition(": ")[2].split(", ")]

    def sides(rest):
        m = _FN.search(rest)
        return float(m[1]) if m else 0.0

    def finish(m):
        name = m[2]
        kind = name + "()"
        if name == "linear_extrude" and "twist = " in m[3]:   # right only near the axis
            kind += " with twist"
        elif name not in _NEVER and not (name in _ALWAYS_ROUND and 0 < sides(m[3]) < _ROUND):
            return m[0]
        if kind not in kinds:
            kinds.append(kind)
        return f"{m[1]}simplify(0) {name}({m[3]}"

    marked = _CALL.sub(finish, text)
    if marked != text:
        text, _ = _csg(_evaluate(marked, folder).geometry, folder)

    def rounded(m):
        n = float(m[1])
        return "$fn = " + ("0" if n == 0 or n >= _ROUND else str(max(3, int(n))))
    return _FN.sub(rounded, text), sorted(kinds)


def for_freecad(text: str) -> str:
    """`text` as one solid, its polyhedra's faces turned round. Clockwise from
    outside, as OpenSCAD has them, FreeCAD builds a solid inside out and only
    marks it reversed, and joining that to anything goes wrong."""
    def turned(m):
        return re.sub(r"\[(\d+), (\d+), (\d+)\]", r"[\1, \3, \2]", m[0])
    return "union() {\n" + re.sub(r"faces = \[.*?\]\]", turned, text) + "}\n"


def _volume(text: str, folder: Path) -> float:
    """What FreeCAD's solid should measure: the model with fine circles where
    FreeCAD makes true ones."""
    fine = re.sub(r"slices = [^,)]+", "slices = 96", text.replace("$fn = 0,", "$fn = 96,"))
    said = []
    _evaluate("m = render() { union() {\n" + fine + "} };\necho(m.dim); echo(m.volume);\n", folder, echo_fn=said.append)
    dim, volume = (s.partition(": ")[2] for s in said[-2:])
    if dim != "3":
        raise RuntimeError("Current top level object is not a 3D object.")
    return float(volume)


def export_step(path: str, geometry, freecad: str | None = None, wait=None) -> list:
    """Write `geometry` to `path` as STEP; returns the warnings to surface.
    `wait` is called about 20 times a second while FreeCAD works; returning
    False stops it and raises Cancelled."""
    freecad = freecad or find_freecad()
    if freecad is None:
        raise RuntimeError("STEP export needs FreeCAD, which was not found on this computer. "
                           "It is free, from freecad.org.")
    with tempfile.TemporaryDirectory(prefix="belfryscad-step-") as d:
        folder = Path(d)
        text, flat = prepare(geometry, folder)
        problem = _convert(text, folder, freecad, wait)
        if problem:
            # FreeCAD's kernel fails to join some shapes that touch. Our own
            # finished mesh of the lot needs no joining.
            text, _ = _csg(_evaluate("simplify(0) union() {\n" + text.replace("$fn = 0,", "$fn = 96,") + "}\n",
                                     folder).geometry, folder)
            again = _convert(text, folder, freecad, wait)
            if again:
                raise RuntimeError(f"FreeCAD could not convert this model: {again}")
        shutil.copyfile(folder / "out.step", path)
    if problem:
        return [f"the whole model was written with flat faces, not true curves: FreeCAD could not build it exactly ({problem})."]
    return ["written with flat faces, not true curves: " + ", ".join(flat) + "."] if flat else []


def _convert(text: str, folder: Path, freecad: str, wait) -> str | None:
    """Have FreeCAD make folder/out.step of `text`. Returns what went wrong."""
    expected = _volume(text, folder)
    (folder / "model.csg").write_text(for_freecad(text), encoding="utf-8")
    script, log, measured = folder / "step.py", folder / "log", folder / "volume"
    script.write_text(_SCRIPT, encoding="utf-8")
    measured.unlink(missing_ok=True)
    # Our Python is not FreeCAD's, and its settings are not ours to use or
    # change: a cleared environment, and configuration files of its own.
    env = {k: v for k, v in os.environ.items() if not k.startswith("PYTHON")}
    env.update(BELFRYSCAD_STEP_DIR=str(folder), QT_QPA_PLATFORM="offscreen")
    with open(log, "wb") as f:
        proc = subprocess.Popen(
            [freecad, "-u", str(folder / "user.cfg"), "-s", str(folder / "system.cfg"), str(script)],
            stdin=subprocess.DEVNULL, stdout=f, stderr=subprocess.STDOUT, env=env, cwd=folder,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        try:
            while True:
                try:
                    proc.wait(0.05)
                    break
                except subprocess.TimeoutExpired:
                    if wait is not None and wait() is False:
                        raise Cancelled("STEP export cancelled.") from None
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait()
    if not measured.exists():   # its exit status says nothing: 0 after a traceback
        lines = [s.strip() for s in log.read_text(errors="replace").splitlines() if s.strip()]
        said = next((s for s in reversed(lines) if re.match(r"\w*(Error|Exception)\b", s)),
                    lines[-1] if lines else "it said nothing")
        # "Exception while processing file: <our temporary script> [the reason]"
        return re.sub(r"^Exception while processing file: .*? \[(.*)\]$", r"\1", said)
    volume = float(measured.read_text())
    if abs(volume - expected) > 0.01 * abs(expected):
        return f"its solid has a volume of {volume:.6g} mm³ where the model has {expected:.6g} mm³"
    return None
