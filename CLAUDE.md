# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project Overview

BelfrySCAD is a hybrid procedural CAD application combining OpenSCAD-style script-based modeling with live WYSIWYG 3D interaction. Its defining feature is **bidirectional synchronization** between source code and 3D geometry — editing code or dragging geometry keeps both views in sync.

**Status**: In active development. Core pipeline, rendering, editor, and several WYSIWYG features are implemented. Full design in `PRD.md`.

## Technology Stack

- **UI Framework**: PySide6 (Qt)
- **Code Editor**: `QPlainTextEdit` + `QSyntaxHighlighter` (PySide6 built-ins; text layer only — not semantically aware)
- **Parser**: openscad_cpp_parser (C++, Bison `lalr1.cc`; generates an AST with file/line/col/span metadata; parses full OpenSCAD syntax but has no knowledge of built-in functions/modules — the evaluator implements all built-ins). Not a dependency of this project directly: it is vendored at `external/openscad_cpp_parser` inside openscad_cpp_evaluator and built with it.
- **Evaluator**: openscad_cpp_evaluator (minimum version in `pyproject.toml`; C++ with nanobind bindings; walks the parser's AST and produces Manifold geometry — the two-pass resolve/generate pipeline, built-ins, `ManifoldCache`, profiling; GUI-agnostic, callback-injection API). The only OpenSCAD-side dependency in `pyproject.toml`, fetched from PyPI as a wheel; see its own `CLAUDE.md` for the full architecture reference.
- **CSG Kernel**: Manifold (union, difference, intersection, boolean ops)
- **Renderer**: ModernGL (GPU mesh rendering, camera controls)
- **Language**: Python

## Core Architecture

The pipeline flows strictly one direction during normal operation:

```
Source Code → Code Editor → openscad_cpp_parser (AST) → Evaluator → Manifold (CSG/mesh) → ModernGL → PySide6 UI
```

**The AST is the single source of truth** — not the rendered geometry, not the editor text.

### Critical Constraint: Strict Parser

The parser produces **no partial AST** — it either succeeds fully or fails entirely. Handle the no-AST state gracefully:
- Cache the last valid AST
- Display last valid geometry while code is invalid
- Never block the UI or break the viewport

### Bidirectional Loop

Dragging geometry in the viewport:
```
Drag event → ray cast → pick geometry ID → map ID to AST node (via span) → modify AST parameter → regenerate code + model
```

Requires every AST node to carry both its **source span** (file/line/col) and its **geometry ID(s)** from Manifold output. This mapping is the hardest design problem in the project. See `docs/wysiwyg.md` for the full interaction design and openscad_cpp_evaluator's own `CLAUDE.md` for the AST ↔ geometry ID mapping pattern.

## Key Design Requirements

- **Code ↔ Geometry mapping**: every geometry-producing AST node owns an `originalID`; the `originalID → AST node` table rebuilds on each render trigger.
- **Stability under invalid code**: UI must never crash or go blank.
- **Deterministic regeneration**: AST → geometry must be reproducible with no hidden rendering state. Every render trigger walks the whole tree, but unchanged subtrees skip actual Manifold work via a content-hash cache (`ManifoldCache`, see openscad_cpp_evaluator's `CLAUDE.md`) — a fresh AST/CSG tree is still built every render (no incremental *parsing*), but a node whose resolved content matches a previous render/debug pause reuses that prior result instead of recomputing it.
- **Performance**: <200ms model regeneration for small/medium models; 60 FPS viewport.

## File Format & Export

- **File format**: `.scad` (OpenSCAD-compatible plain text)
- **Language**: Full OpenSCAD language (variables, functions, modules, loops, conditionals, all built-in primitives and transforms)
- **Language extension — `$export_name`**: seeded with the input file's basename before
  the script runs, assignable by the script, and used (sanitised to `[A-Za-z0-9 _+.-]`, edge spaces stripped,
  everything else becoming one underscore each) as the Export dialog's default filename.
  Needed **no evaluator change**: `viewport_params` seeds arbitrary `$`-names and
  `Evaluator.dyn` returns them all. Seeded in the CLI and debugger too, so a script
  reading it never finds it undefined. See `belfryscad/export_name.py` and
  `docs/rendering.md`. Not part of upstream OpenSCAD.
- **Language extension — `render()` in expression position**: `obj = render() { cube(1); };`
  builds its children's geometry, measures it, and returns an `object()` with `_type = "geom"`
  (evaluator ≥1.59.0), `vertices`, `faces`, `volume`, `area`, `genus`, `boundingbox` and `dim` — then **discards the geometry**
  (nothing is drawn). This is the only way a script can inspect its own geometry.
  `polyhedron()` and `polygon()` accept the object directly, and `polyhedron()` also takes
  BOSL2's `[vertices, faces]` 2-list, so the mesh round-trips in one call. Two consequences
  worth knowing: **`render` is a reserved keyword** (it can no longer
  be a variable/module/function/argument/member name — LALR(1) leaves no alternative), and
  **`obj = render() cube(1);` does not parse** — a bare call's `child_statement` swallows the
  `;`, so the braced form is required. Not part of upstream OpenSCAD. Full reference in
  openscad_cpp_evaluator's `CLAUDE.md`; user-facing docs on the wiki's
  Language-Other-Modules page.
  **`render_module("name", args...)`** (evaluator ≥1.61.0, #1188) is the same measurement as a
  plain function call: it runs the user module `name` with the arguments, as a module call would bind
  them, and returns the same object. Being a function call, it **parses in OpenSCAD**, so a script
  can guard it with `!is_undef($_SUPPORTED_FEATURE) && supported_feature("render-module")` and
  fall back, which the `render()` expression's syntax cannot do. Evaluator ≥1.75.0 (feature level 2)
  also takes a module value there, `render_module(lib.mod.plate, 5)` for an imported library's.
- **Language extension — `children(separate=true)`**: the forwarded children are spliced into
  the surrounding block as **real statements**, one per child, instead of arriving as the single
  statement a `children()` call normally is. Everything follows from that:
  `module frame() { difference() children(separate=true); }` subtracts children 1..n from
  child 0; `$children` **counts** the spliced members; and `children(i)` indexes them, which is
  what makes a recursive n-ary module (forwarding "all the rest" to itself) possible at all.
  Accepted positionally (`children([0:2], true)`) and alongside an index. A forward that selects
  nothing contributes **zero** statements. No effect on `hull()`/`minkowski()`, which read bodies
  rather than operand groups.
  **`$children` therefore diverges from OpenSCAD**, but only for a block that types
  `separate=true` — every other shape counts identically (verified against the reference).
  OpenSCAD does not reject the argument: it warns `variable "separate" not specified as
  parameter` and renders anyway, so such a script runs there and produces different geometry.
  Implemented entirely in openscad_cpp_evaluator (`Evaluator::expandChildStatements` +
  `Op::CsgGroupChildren`); no parser or GUI change.
- **Language extension — `alpha_wrap()`**: `alpha_wrap(alpha, offset) { ... }` shrink-wraps the
  children in one closed, manifold skin that bridges gaps and holes narrower than about `2*alpha` (a ball of radius `alpha` cannot pass) and sits
  `offset` outside the input (defaults: alpha 1/20 of the bounding diagonal, offset alpha/30, as
  CGAL suggests). It wraps an open `polyhedron()`'s raw triangles too, so it doubles as a repair and
  a robust rounded outward offset. Our own implementation of Portaneri et al.'s algorithm, written
  from the paper and **not** from CGAL's GPL code; it lives in openscad_cpp_evaluator ≥1.50.0
  (`src/builtins/alpha_wrap.cpp`, see its `CLAUDE.md`), with no GUI change. #941.
  `alpha_wrap(alpha, offset, points=[...]);` wraps a point cloud instead -- `[x, y, z]` points with
  no faces, from a scan -- into one solid (evaluator ≥1.53.0, `supported_feature("alpha-wrap")` 2).
  **`points=` with children is an error**, not a union (#1037: no use was found for both, and
  refusing now lets it be allowed later without breaking a script). A cloud's default alpha is at
  least 1.5x its median point spacing, or the ball passes between the points and wraps each alone.
- **Language extension — `profile_time()`**: `profile_time("label") { ... }` prints
  `PROFILE: label: T ms (script S ms, geometry G ms)` -- the children's script code is timed in
  the resolve pass and their geometry in the generate pass, so the line arrives once geometry is
  built (or `script S ms (no geometry built)` from a resolve-only run). A ManifoldCache hit says
  `geometry cached` rather than vanishing, including a hit on an ancestor, which skips the
  profile_time() node entirely. `x = profile_time("label") expr;` prints `PROFILE: label: T ms`
  and evaluates to `expr`'s value. The label is optional (defaults to `line N of file`). Each
  time under 1 ms prints in microseconds (`4.7 µs`), so nothing reads `0.00 ms`.
  **`profile_time` is a reserved keyword** (the expression form would otherwise be a function
  call to LALR(1)), like `render`. Implemented in openscad_cpp_parser (`ProfileTimeOp`, the
  statement form a plain ModularCall) and openscad_cpp_evaluator
  (`src/builtins/profile_time.cpp`); `PROFILE:` lines go through the echo callback.
- **Language extension — feature detection**: `$_SUPPORTED_FEATURE` is `true` wherever
  `supported_feature()` can be called — a capability name, not a vendor one, so any evaluator
  adding the function is meant to set it. Check it before calling — you cannot safely call what
  you don't know exists — and write it `!is_undef($_SUPPORTED_FEATURE) && supported_feature(...)`,
  which is **silent** in OpenSCAD: `is_undef()` reads an unknown variable there without a warning,
  and `&&` short-circuits past the unknown call.
  `$_BELFRYSCAD` holds the evaluator version as
  `[major, minor, patch]`, and `supported_feature("name")` returns the level at which this build
  implements a named feature (`render-expr`, `polyhedron-vnf`, `separate-children`,
  `minkowski-diff`, `sphere-styles`, `export-name`, `simplify-op`, `expr-import`,
  `object-function`, `roof-op`, `discretization-by-error`, `profile-time`, `alpha-wrap`, `export-as`, `offset-3d`, `render-module`, `import-library`, `self` — one for every documented extension) or **0** for one it
  does not — including names it has never heard of, so probing for a future feature is safe.
  Both are `undef` in OpenSCAD, so the guard is portable. They exist because OpenSCAD ignores
  unknown *arguments*: `children(separate=true)` runs there and renders the wrong shape, with only
  a warning that does not stop it, so `assert(supported_feature(...))` is the only way a script can refuse.
  Version comes from `pyproject.toml` via CMake, so it tracks releases with no code change.
- **Language extension — libraries as objects, and `self`**: `b = import("BOSL2/std.scad");`
  gives a library as one value, `object(_type="lib", val=..., fn=..., mod=...)`, so two
  libraries, or a library and the script, never collide on a name. `b.cuboid(...);` calls the
  module, `b.cyl(...)` in an expression the function, `b.UP` the value; `b.mod.cuboid(...);`,
  `b.fn.cyl(...)` and `b.val.UP` are the explicit forms (BOSL2 has 226 names that are both a
  function and a module). The library is found as `use` finds one, loaded once per run, and
  nothing leaks either way; `_`-names are exported only with `privates=true`. A function or
  module literal read off an object, whose body uses `self`, is bound to that object, so
  `d = obj.draw; d(10);` works. A miss warns, naming the member. Implemented entirely in
  openscad_cpp_evaluator ≥1.73.0 (and `lib.mod.shape();` in openscad_cpp_parser); no GUI change
  beyond the `import()` signature. Not part of upstream OpenSCAD: guard it with
  `supported_feature("import-library")`. #1190.
- **Export**: 3MF (default), STL, OBJ, AMF, OFF, PLY, VRML, X3D, POV-Ray, SVG, PDF, DXF and CSG — all written by openscad_cpp_evaluator's `export.cpp`, which owns the colour pipeline and mesh repair; `exporters.py` is just the interface. Colour is carried by 3MF, AMF, OBJ (companion `.mtl`), PLY, VRML and X3D; STL and OFF are geometry only. **SVG, PDF and DXF are the odd ones out: the only 2D formats, the only ones that read `ColoredBody::section` instead of the Manifold, and the only ones that can refuse** — they write an all-2D model at 1:1 in millimetres (so a print measures what the script says) and raise `Current top level object is not a 2D object` for anything else, as OpenSCAD does. None of the mesh pipeline touches them, so they never warn about geometry. They differ in what a "page" is: **SVG cuts the page to fit the model; PDF centres the model on a fixed sheet** and draws a millimetre ruler labelled in MODEL coordinates around it, which is what lets a printed page reveal a printer's scaling error. **DXF** is OpenSCAD's own `export_dxf.cc` layout (every contour a closed `LWPOLYLINE` on layer 0) byte-for-byte, except that coordinates are written at full round-trip precision rather than OpenSCAD's 6 significant digits, since a DXF feeds a cutter; it has no options, so the options dialog shows nothing. PDF's page setup (size, orientation, ruler, grid) is asked by an **export options dialog that opens after the save dialog**, once the name and format are known — see `window/export_options.py`. CLI equivalents are `--pdf-paper-size`/`--pdf-orientation`/`--pdf-no-scale`/`--pdf-grid`. Keys are named as OpenSCAD names its own `-O export-pdf/...` settings, and an unknown one raises rather than being ignored. #367 (SVG) and #368 (PDF). AMF puts colour on the `<volume>`, so a welded multi-coloured solid is written as one object of several volumes. **POV-Ray** is a scene, not a mesh for a machine: one solid `mesh2` per object, framed by the **viewport's camera at export time** (`exporters.pov_camera(self._viewport_params())`; the CLI passes `--camera`, and none frames the bounding box), so it asks no print-type question. Its camera was checked by rendering in POV-Ray 3.7 against our own PNG of the same view: they agree to a pixel. **`exporters.export_model` forwards every option to the evaluator rather than restating them** — the restated copy lacked `svg_*`, so every GUI SVG export failed with a TypeError from #371 until the POV work found it; `test_every_formats_dialog_answers_survive_a_real_export` now pushes each format's dialog answers through a real export. **Never restate the format list** — the dialog (`_EXPORT_FORMATS`), the CLI (`headless._export_extensions`) and the evaluator's Python facade all read it from `exportExtensions()`. Three hand-written copies previously agreed with each other and not with the C++ writer table, so `.off` was writable by neither GUI nor CLI while every test passed (the tests compared the copies to each other). Fixed in #295 / evaluator 0.46.0. **CSG** is the CSG tree as plain OpenSCAD calls, exact shapes included (evaluator ≥1.74.0, its `export_csg.cpp`). **STEP is the one format the evaluator does not write**: `step_export.py` has an installed FreeCAD build it from that `.csg`, windowless, then checks the volume; OpenCASCADE is not bundled, by decision (#1173). See `docs/rendering.md`
- **Language extension — `export_as()`**: `export_as("jar") jar();` makes the children a
  part named `jar` in 3MF, OBJ and AMF, whatever its colour and however it touches the rest, so
  colour no longer has to double as the way parts are told apart (#918, #863). A named part is
  split into its connected pieces only when "One object per disconnected piece" is on, like unnamed
  geometry (evaluator ≥1.60.0, D#1186), and a name that comes out as several objects is numbered
  `jar_1`, `jar_2`, ...; unnamed geometry is split and named as before. Transforms, `color()` and modules carry the name; an `export_as()`
  inside a boolean/hull/extrude loses it and warns, as does one name used twice. Implemented
  entirely in openscad_cpp_evaluator ≥1.51.0 (`src/builtins/export_as.cpp`, `splitBodiesForExport`); no
  GUI change beyond the editor's completion and signature tables. Not part of upstream OpenSCAD,
  which drops an unknown module's children, so a portable script guards it with
  `supported_feature("export-as")`.
- **Language extension — 3D `offset()`**: `offset(r=)`, `offset(delta=)` and
  `offset(delta=, chamfer=true)` take a solid as well as a 2D shape, growing or shrinking it: every
  face moves `d` along its normal, `delta=` keeps edges sharp (no miter limit, as in 2D),
  `chamfer=true` cuts them flat and `r=` rounds them with a faceted ball inscribed in the true one,
  its sides counted from `$fn`/`$fa`/`$fs` as in 2D (so the default gives `r=1` five; set `$fn`).
  The first real child fixes the dimension, as for a boolean. Implemented entirely in
  openscad_cpp_evaluator ≥1.52.0 (`src/builtins/offset3d.cpp`; the construction, its Manifold
  workarounds and known limits are in its `CLAUDE.md`); no GUI change. Upstream OpenSCAD ignores a
  3D child of `offset()`, so a portable script guards it with `supported_feature("offset-3d")`.
- **Export object split**: top level is an implicit union, so every format writes the union, never the raw body list. The evaluator's `splitBodiesForExport` cuts it into objects that never share volume — one per colour (later `color()` wins an overlap), then one per connected component — and carries per-triangle colour where a CSG merge produced it. The GUI calls `exporters.export_model(path, evaluator.geometry)` and logs the warnings it returns. See `docs/rendering.md`'s Export section.
- **Export options**: asked **after** the save dialog, not in Preferences. The format is only known once the name is typed and the filter picked, and a native macOS save dialog cannot host extra controls — so `window/export_options.py` opens a small dialog for the chosen format, and shows nothing at all for a format with no options (`.off`). Cancelling it cancels the export. `export_fields(ext)` is plain data with no Qt in it (so what each format offers is testable without a widget) and `export_kwargs(ext, values, design)` turns the answers into `export_model` arguments. The `export/*` preference keys survive as the **defaults the dialog opens on**, rewritten by each export, so a second export in a session asks nothing new. This is also how `.stl` finally reaches ASCII from the GUI (`--export-format asciistl` was CLI-only) and how SVG's stroke width became reachable at all.
- **Export workflow**: if no current render exists, or what is on screen is a Preview, Export makes a Render first and continues once it lands (see Render Triggers)

## Render Triggers

No live preview. Full Manifold CSG processing runs on every trigger, in one of two modes, as OpenSCAD's F5 and F6 (#884):

- **Preview** (F5, `_render()`'s default): `$preview` is true and `#`/`%` objects are shown. **Every automatic trigger below is a Preview.**
- **Render** (F6, `_render(preview=False)`): `$preview` is false and the viewport shows the model as it exports -- a `#` object an ordinary solid, `#` operand copies (`highlight_ghost`) and `%` objects gone (`renderer.as_rendered`). Asked for explicitly, or made by **Export / Quick Export / Send to Slicer** whenever what is on screen is a Preview (`_needs_render`), which then continue once it lands (`_render_then`) -- rendering is threaded, so they used to start one and find nothing to write.

Triggers:

- The user selects **Preview** or **Render** (toolbar or Design menu)
- The user selects **Design ▸ Reload and Preview** (F4, as OpenSCAD's): reloads the tab only if its file changed on disk (asking first about unsaved edits), then previews even if nothing reloaded, since an included file may be what changed (#770)
- A **gizmo drag commits** (mouse-up), unless **Design ▸ Preview After Drag** is off (#838): then the code is edited and the moved part stays held on screen until F5/F6, for a model slow to preview. Only the drag's own preview is skipped; Undo and Redo of it still preview (`_render_after_drag`)
- An **"Edit as..." literal edit is saved** (Save button in the editable Path/Grid/Matrix/Affine viewers, opened from the code editor's right-click menu)
- A **file is opened** (`open_file_by_path` triggers `_render` after the tab is created), unless **Preferences ▸ Render ▸ Render a file when it is opened** is off -- so a file that hangs or floods the renderer can still be opened and fixed (#554)
- **`belfryscad --render FILE`** or **`--preview FILE`** without `-o` (#898): the file is rendered or previewed once open, whatever that preference says -- and handed to the BelfrySCAD already running, if any, which reloads it from disk first (the single-instance hand-off carries the mode). For an external editor that saves and then asks: `_render_from_command_line` also settles what Automatic Reload and Preview has queued or would yet notice about the file and its includes, or that Preview would land after, and replace, the Render asked for
- A **file is saved**, but only with **Design ▸ Automatic Reload and Preview** on (`_write_file`; a plain save is not a render, #395)
- The user stops editing **Customizer** fields for 2 seconds, with the pane's **Automatic update** box ticked (`MainWindow._customizer_render_timer`, a debounced single-shot `QTimer` restarted on every edit; the box is preference `customizer/autoUpdate`, on by default, and off leaves the values set but no render — #397. **A Customizer value never edits the source** (#1146, as in OpenSCAD): it is kept per tab in `FileTab.customizer_overrides` and appended to the parsed temp copy as a top-level assignment, which wins by OpenSCAD's last-assignment rule while every offset of the user's code stays put for drag-to-edit and error marks; `overrides.py` drops the evaluator's "was overwritten" warning for appended lines only, for `-D` too. **Write to Source** writes them in; see `docs/editor.md`'s CustomizerPane section)
- The user **switches to a tab** (a click, Next/Previous Tab, closing the one in front, reopening an open file; #1292) that has not been previewed since it was opened or its file or an include changed on disk, with **Render a file when it is opened** on. Any other tab's last model comes back at once with its camera and measurements, no render (`FileTab.model`, kept for the 4 tabs last shown; `_show_current_model`). A tab whose last preview drew nothing, as a library's, gets an empty view, unless the model on screen uses its file (`_uses`): then that model stays. Tabs the debugger, the AI or Go to Definition bring forward do not count: the model on screen is what they are about
- An **animation frame advances** (`MainWindow._on_animate_frame` renders per tick; a tick is skipped while a render is still in flight, since overlapping renders invoke the parser concurrently and can segfault)
- A **watched file changes on disk**, with **Design ▸ Automatic Reload and Preview** on (`_on_watched_file_changed`; skipped for a tab with unsaved edits, which are never overwritten). Every file an open tab reaches through `use`/`include`/`import()` is watched too -- scanned from the tab's **editor text** (`scad_deps.scan_dependencies(path, text)`, cached while the text is unchanged and refreshed at every render, so an unsaved new `include` counts) and **polled**, not file-watched: `_poll_dependencies` compares each one's (mtime, size) every 200 ms, as OpenSCAD polls, because a watcher drops a file deleted and recreated and its Windows behaviour is unverified (#770). A change to one renders the current tab if it reaches that file, once the burst of changes settles
- The user **accepts an AI proposal** in the chat pane (`_on_ai_proposal_accepted` goes through `replace_span` + `source_edited_externally`, the same path "Edit as..." uses)
- The **AI calls its `render` tool** (`AIToolContext.request_render`, wired to `_render_threadsafe`) — for a script it has not itself changed
- **Preferences ▸ Viewport ▸ Cut faces** is toggled (`_apply_preferences`): the rule for which colour a `difference()` cut face takes is baked into the geometry by the evaluator (`keep_minuend_color`), so the current design re-renders to show it (#412; see `docs/rendering.md`)

**"X-ray Flashlight"** (View menu, Ctrl+Shift+X) shines a beam wherever the
pointer is and composites what the model hides there OVER the intact model --
it never cuts the model, which is what keeps the beam from having a visible
edge. See `docs/rendering.md`; it is for solids with cavities, and perforated
lattices are explicitly out of scope.

**"Run Tests…"** (Design menu) asks for a directory of `.scadtest` files and opens the Testing pane, which is where coverage comes from — there is no per-render capture (see "Coverage" below); session-only, never persisted. **"Render with Profiling"** (Design menu) is a separate, explicitly opt-in diagnostic trigger — not part of this automatic/WYSIWYG set — that turns on per-call-site timing instrumentation for that one render. See openscad_cpp_evaluator's `CLAUDE.md` for the profiling instrumentation.

The viewport always shows the last render's result; it stays static while the user edits code.

**Script output during a render** (echo, warnings) is batched by `_RenderWorker` -- flushed every 100 ms, not one queued signal per message -- and capped at `_SHOWN_CAP` (1,000) messages per render, followed by a count of the rest; an `ERROR` always gets through. An identical message prints its first 10 copies, then one "(Message repeats N more times)" line, banded like the message and its N rewritten in place as copies arrive (`ConsoleWidget.append_repeat`/`set_repeat`); keyed on the whole text, so it catches non-adjacent repeats too, and the collapsed copies do not count toward the cap. One signal and console append per message let a warning flood stall the UI thread for 21 s at 60,000 warnings, past the ~5 s after which Windows greys a window out (#554). The same echo callback is the only point at which a running `evaluate()` can be interrupted -- raising there aborts it as `EvalError` -- so it is also where **Cancel** takes effect and where a render stops at **Stop rendering after N warnings** (Preferences ▸ Render, the only control for it: a Design ▸ Stop on First Warning toggle duplicated it for N=1 and, being separate, stopped renders with the preference at Never -- removed in #566, its setting migrated into the preference once). A render stopped this way says so and draws nothing -- except when the warning that reaches the limit is one about a shape drawn anyway (a non-manifold `polyhedron()`/`import()`, whose message says "drawing the object as"): then the render runs on so that shape is shown, keeping everything past the limit off the console, and ends with a note saying why. A script that prints nothing is stopped by the evaluator's own **`CancelSignal`** instead: `_RenderCancel` (the `threading.Event` every render gets) requests it on `set()`, and the evaluator checks it at every interpreted statement and loop pass, every 1,024 VM instructions and between top-level geometry nodes (openscad_cpp_evaluator 1.30.0) -- only a single Manifold operation already under way runs to its end.

## V1 Scope Boundaries

**In scope**: Script editing, real-time 3D rendering, basic WYSIWYG drag interaction, CSG operations, graceful invalid-code handling.

**Explicitly out of scope for v1**: Constraint solver, collaborative editing, cloud modeling, incremental/tolerant parsing, node-based visual programming, plugin system.

## Versioning

**A PR does not bump the version.** Merge as many as accumulate at the same version number.

**The bump belongs to the release.** When cutting one, set `version` in both `[project]` and `[tool.briefcase]` in `pyproject.toml` (kept identical), set `VERSION` and `DATE` (today, ISO) in `src/belfryscad/release.py` -- the About and Welcome windows show that date, and `tests/test_release.py` fails if the version moves without it -- add a `<release>` with the same version and date, and a one-line description, at the top of `resources/com.belfrydw.belfryscad.metainfo.xml` (the AppStream file software centres and Flathub read; the same test checks it), run `uv lock` to sync `uv.lock`'s pinned self-version, and commit that as its own change before tagging. Patch bump at minimum; use judgment for minor/major given everything the release covers — which is the point of bumping here rather than per PR, since the version can then describe the whole release instead of whichever change happened to land last.

### `briefcase update` leaves dependencies at their old versions

Plain `briefcase update` refreshes your app's own code and nothing else. A
pinned dependency stays at whatever version was last installed into the bundle,
however far `pyproject.toml`/`uv.lock` have moved on. Use **`briefcase update -r`**
(`--update-requirements`) after any dependency bump.

Nothing warns about this, and every surface lies convincingly: the build prints
`Built ... BelfrySCAD.app`, and the app reports its own bumped version, because
that comes from the app package.

Check what actually landed rather than trusting the build log:

```
find build/belfryscad/macos/app/BelfrySCAD.app -name "*.dist-info" -maxdepth 6 \
    | sed 's|.*/||' | grep -iE "belfryscad|openscad_cpp"
```

Better still, run the bundled binary against a script exercising the new
feature — `BelfrySCAD.app/Contents/MacOS/BelfrySCAD -o /tmp/out.stl probe.scad`
— since that is the only check that proves the code inside the bundle, not the
dev environment, is the code you shipped.

### The macOS bundle's Info.plist goes stale on every bump

`briefcase update` and `briefcase build` never rewrite `build/belfryscad/macos/app/BelfrySCAD.app/Contents/Info.plist` — only `briefcase create` generates it, from the `pyproject.toml` values as they stood at scaffold time. So after any version bump the bundle keeps reporting the *old* `CFBundleShortVersionString`, and the same applies to anything else the plist bakes in (`LSMinimumSystemVersion` from `[tool.briefcase.app.belfryscad.macOS] min_os_version`, the bundle identifier, the document-type declarations).

Nothing warns about this: the app reports its version from the installed package, not the plist. A stale `LSMinimumSystemVersion` matters most, because it can advertise a macOS version that the `openscad_cpp_evaluator` wheel does not support (it needs 13.3).

To refresh it, regenerate the scaffold rather than hand-editing the plist (a hand edit is silently discarded the next time anyone runs `create`):

```
mv build/belfryscad/macos/app build/belfryscad/macos/app.bak   # ~950MB, keep until verified
uv run briefcase create --no-input
uv run briefcase build
/usr/libexec/PlistBuddy -c "Print :CFBundleShortVersionString" \
    build/belfryscad/macos/app/BelfrySCAD.app/Contents/Info.plist
rm -rf build/belfryscad/macos/app.bak
```

`create` re-downloads every wheel (PySide6 alone is ~440MB), so this is a few minutes — worth doing before cutting any real release or notarized build, not on every routine local rebuild. `CFBundleVersion` stays at `1`; that is briefcase's build-number default and is unrelated to the version string.

## Documentation Generation

BelfrySCAD replaces both `openscad-docsgen` (`belfryscad --docsgen`) and
`openscad-mdimggen` (`belfryscad --mdimggen`): the same options, the same
markdown, but Examples and Figures render through this project's own
evaluator and offscreen renderer instead of launching the OpenSCAD binary
once per image. The GUI's **Docs**
pane (Window ▸ Show Docs) runs the identical code over the live editor buffer,
so a library author sees the formatted docs, the validation errors and the
rendered example images without saving or leaving the app.

A library previewed from a checkout that is **not** in the libraries folder
(a clone, a worktree, a PR review) would render its examples against the
*installed* copy of itself, silently -- its examples include it by name.
`belfryscad/libshim.py` detects that case (the script includes `<NAME/rest>`
and `rest` exists at or above it, so that directory is NAME) and redirects the
name to the checkout for the duration of each script. Covers the Docs pane,
`--docsgen`, `--mdimggen`, `--test` and the Testing pane, which all run
scripts through `ScriptRunner`. Coverage origins are `realpath`ed so a
redirected library is filed under its real checkout path.
See `docs/docsgen.md`.

`openscad_docsgen`'s parser, blocks, error log and output targets are
vendored **very nearly unchanged** under `src/belfryscad/docsgen/` — only its
two OpenSCAD-launching modules (`imagemanager.py`, `logmanager.py`) are
reimplemented, keeping the upstream names so nothing else needed editing, and
the parser carries six deliberate departures. `parse_lines` blanks `/* ... */`
block comments first (`block_comments.py`), because a `//` inside one is not
a documentation comment and upstream documents it anyway (#415). And an error
raised while reading a block's body now reports **the line at fault**:
`DocsGenException` carries an optional `line`, `_parse_block` builds `origin`
before the body loop rather than after it, and the handler prefers `e.line`.
Upstream builds `origin` after that loop, so its own handler reads an
unassigned local and dies with `UnboundLocalError` — the "body line has less
indentation" error could not be reported at all, in the CLI or the Docs pane.
A third departure: `parse_links` leaves **code spans alone**, so `` `{{r}}` ``
keeps its braces instead of being eaten as a link and reported as an Invalid
Link — a library has to be able to document its own inline syntax (#435).
That one *does* change a verdict, deliberately, because the old one was wrong:
it errored on legitimate content. Its cost was measured against all of BOSL2
before shipping — 42,963 doc lines, 106 carrying both a link and a code span,
exactly one behaving differently (`nurbs.scad` writes a link inside backticks,
which now renders literally).
A fourth, #560: an example's script also includes **the file it documents**, after the
`Includes:` lines, unless they already reach it (`docsgen/self_include.py`; reach decided
statically with `scad_deps` plus the libshim redirect, because a double include re-runs and
warns about every top-level assignment). Upstream includes only the `Includes:` lines, so a
library outside BOSL2's arrangement -- where `std.scad` reaches every core file and the rest
list themselves -- had every example fail on its own functions. The Docs pane includes a
temporary copy of the live buffer instead, so examples see unsaved edits. A full BOSL2 docs
build is unchanged by it.
A fifth: a `SynTags:` tag the rc file never defines is a docs error at that line naming the
tag, where upstream dies with a bare `KeyError` (all the Docs pane could show). Same verdict.
A sixth, BOSL2#2033: AlphaIndex and Topics list an `Alias:` under its own name; upstream
prints the main name for the alias's entry too, so the main name appears twice and the alias not
at all. Output only, no verdict change: on BOSL2 it rewrites exactly the 13 alias lines.
The first two alter no verdict at all: the same input passes or fails exactly
as upstream would have it. Keeping the parser otherwise byte-identical is what
makes the pane's verdict trustworthy: it is the same validation a real docs
build performs. Full
details, including the camera/`--viewall` semantics and the APNG animation
support, in `docs/docsgen.md`.

## Coverage

`belfryscad --test --coverage [--coverage-json PATH] [--coverage-min PERCENT]` runs every test
with the evaluator's coverage on (resolve pass only: the geometry pass runs no script code) and
merges the results in the main thread after the run — one line per file (`percent`, statements,
branches, bodies hit/total), a TOTAL line, worst file first, with the tests' own temp snippets
dropped (`docsgen.runner._TEMP_PREFIX`) so the report is about the library. It lives in
`belfryscad/coverage.py` (`CoverageReport`: merge by `(origin, start, end, kind)`, per-file
`FileSummary`, JSON round-trip, `format_report`) on top of openscad_cpp_evaluator ≥1.19.1's
`Evaluator(coverage=True).coverage_result`; the vocabulary (statement / branch arm / body) is the
evaluator's, see its `CLAUDE.md`. `--coverage-min` is the CI hook: exit 1 below the threshold even
when everything passed. **`/* nocov */`** in a `.scad` source excludes the largest span starting on its line and every span nested inside it — putting one on an `if (...) {` line takes the branch and both arms, on a plain statement takes that statement. Excluded spans are *dropped* rather than counted as covered, so they leave the percentage alone. The evaluator never sees the marker (its lexer skips comments), so `CoverageReport.drop_nocov` reads the source itself, after the test snippets are dropped. The GUI's Testing pane (Design ▸ Run Tests…) runs the same code on a
worker thread over a directory of suites, and its overlay reads the same `CoverageReport`; see
`docs/editor.md`. `merge_spans` abspaths every origin, so one library reached as `lib.scad` from
beside it and `../lib.scad` from a subdirectory is one file, not two half-covered ones.

**There is deliberately no `--coverage FILE.scad`:** coverage is about what a *suite* misses, and a
single script can be wrapped in a one-line `.scadtest`. `--coverage` without `--test` exits 2 with
that advice; `_parse_args` tolerates unknown arguments, so without the check it would open the GUI.

## Further Documentation

Detailed implementation notes live in `docs/`. AST Evaluator internals (scope processing, assignment order, built-ins reference, 2D/3D geometry handling, error format, `$variables` scoping, `include`/`use`, implementation quirks, and the Manifold provenance / AST ↔ geometry ID mapping API) now live in the separate `openscad_cpp_evaluator` package's own `CLAUDE.md`, not here.

- **`docs/wysiwyg.md`** — Viewport camera controls, selection model, transform gizmos, value overlay, and source rewrite rules for drag-to-edit.
- **`docs/debugger.md`** — `DebugSession` signals, call stack display, per-frame variable inspection, expression-level stepping, and `DebuggerPane` states.
- **`docs/rendering.md`** — Threaded rendering (`_RenderWorker`/`_RenderCallback`), cancellation, and progress indicator.
- **`docs/docsgen.md`** — `openscad_docsgen` documentation generation: the vendored parser, the evaluator-backed image/log backends that replace running the OpenSCAD binary, `belfryscad --docsgen`, and the GUI Docs pane.
- **`docs/editor.md`** — Code editor features (Find/Replace, Indent Guides, Column Guide, Code Folding, Go to Definition), Undo/Redo, console output, keyboard shortcuts, preferences, GUI layout, menu structure, and data viewers (ListViewer, VNFViewer, PathViewer, GridViewer, ProfileViewer).
