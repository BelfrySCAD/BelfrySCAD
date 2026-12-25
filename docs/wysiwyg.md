# WYSIWYG Interaction Design

Detailed design for viewport interaction, selection, and gizmo-driven AST edits. See `CLAUDE.md` for the bidirectional sync overview and the AST ↔ geometry ID mapping pattern.

> ## ⚠ This is a design document, not a description of current behaviour
>
> Parts of it describe the intended end state and are **not implemented**.
> Those are marked inline:
>
> - **`[NOT IMPLEMENTED]`** — nothing in the code does this.
> - **`[DIFFERS]`** — something does this, but not the way described here; the
>   actual behaviour follows.
>
> Everything unmarked was checked against the code and is accurate as of
> BelfrySCAD 0.31.1. Please keep the markers current when implementing or
> changing any of it — unmarked text here reads as fact, and has repeatedly
> been taken as such.

## Camera Controls

| Input | Action |
|---|---|
| Left-button drag | Orbit (Turntable) |
| Shift+left-button drag | Orbit (trackball) |
| Option+left-button drag | Rotate lighting |
| Right-button drag | Pan |
| Scroll wheel | Zoom centered on the cursor (adjusts `$vpd` distance and, since the zoomed-toward point generally isn't `$vpt`, `$vpt` too — see `Viewport._zoom_to_cursor`/`Camera.zoom_to_point`) |
| Shift+scroll wheel | Adjust FOV (adjusts `$vpf`; clamped 1°–120°) |
| Trackpad click+drag | Orbit (Turntable) |
| Trackpad swipe | Pan. Told from a wheel by a scroll phase or a `TouchPad` device (`_is_swipe`), never by `pixelDelta()`, which Qt also fills for plain wheels on macOS and X11 |
| Magic Mouse swipe (macOS) | Zoom. Qt reports it exactly as a trackpad swipe and cannot count its fingers; only the trackpad also sends touch points, so a swipe with none behind it is the Magic Mouse's (`Viewport.event`, `_swipe_zooms`). Decided while the fingers are down and kept through the momentum |
| Cmd+swipe (Ctrl on Windows/Linux) | Swaps the swipe's pan and zoom |
| Trackpad pinch | Zoom, centered on the cursor (`ZoomNativeGesture`) |
| Trackpad two-finger twist | Roll (`RotateNativeGesture`; value is clockwise-positive on macOS, contrary to Qt's docs) |
| Trackpad two-finger double-tap | View All (`SmartZoomNativeGesture`) |

Every path that changes apparent scale calls `_on_zoom_changed()`, which is
what rebuilds screen-space vertex markers so they stay a constant size.
That includes the View menu's Zoom In/Out and their Cmd+]/Cmd+[ shortcuts
(`Viewport.zoom`), which write `cam.distance` directly — the very value
marker size derives from. Trackpad *pan* deliberately does not: it slides
the target without changing scale, and it fires a great many events.
| Click an orientation-cube patch | Swing to that view |
| Drag the orientation cube | Orbit (Turntable) |
| Double-click the model | Centre the view on that point (main viewport; angle and distance kept) |

**Turntable vs orbit (trackball)**: plain left-drag ("Turntable" mode) always keeps world-Z level — horizontal movement spins `Camera.azimuth` around world-Z, vertical movement tilts `Camera.elevation` (clamped ±89° to avoid `_look_at`'s gimbal-lock fallback at the exact pole). Shift+left-drag is a true trackball/arcball rotation (`Camera.orbit_free`) instead: each call re-derives the camera's *own current* up ("vertical") and right ("horizontal") axes from its current eye/target/roll, then rotates the eye around those two axes by the drag delta — horizontal movement orbits around the current up axis, vertical movement around the current right axis — with the target always staying centered in the viewport. Unlike Turntable mode, there is no elevation clamp: the view can tumble continuously through either pole with no jump (the *derived* azimuth number can flip when crossing a pole, which is expected and harmless since azimuth/elevation/roll are all re-derived fresh from the resulting orientation via `Camera._set_from_eye_and_up` rather than accumulated). This composes in the camera's own local frame from call to call, so successive small drags stack the way a physical trackball would, rather than being Euler angles applied against a fixed world frame. `roll` (the third, Y component of `$vpr`, applied via Rodrigues' rotation in `Camera._rolled_up` — verified pixel-for-pixel against real OpenSCAD.app's `--camera`/`$vpr` rendering) is what orbit_free's horizontal drag actually changes when the camera isn't level; it never affects eye position on its own, only the up vector fed to `_look_at`. Any named view preset (Top/Front/Iso/etc., `Viewport.set_view_preset`) resets `roll` to 0 — presets are always level.

**Outer-ring roll**: within Shift+drag, if the drag's current mouse position falls in the outer 20% of the viewport (by radial distance from center, normalized against the inscribed circle — `Viewport._outer_ring_roll_delta_deg`), the drag rolls the view around the target→camera axis like turning a dial rim instead of tilting it: `Camera.roll` changes by the mouse's actual angular sweep around the viewport center, 1:1, in whichever direction makes the on-screen content spin the same way the mouse is dragged (clockwise drag → clockwise-looking roll, from the viewer's own point of view — note this is the *opposite* sign of `Camera.roll` itself, since increasing `roll` rotates the *up vector* clockwise around the view axis, which makes the rendered scene appear to rotate counterclockwise). Falling back to the ordinary trackball tilt inside the inner 80% keeps a single Shift+drag able to both tilt and roll depending on where on the rim you grab it.

## Axis scale labels

`_render_axis_labels` draws each number as a textured billboard quad. The
pass keeps the depth **test** on — a label behind solid geometry is still
hidden by it — but turns the depth **mask** off.

That matters because a label's texture is mostly empty: the glyphs cover a
fraction of the quad. Blending hid the empty texels, but they still wrote
depth, and this pass runs *before* the background-ghost (`%`) and highlight
(`#`) passes. The whole rectangle therefore punched a depth hole those later
passes were rejected from, so a see-through body came out with a crisp
rectangle of background wherever a number sat in front of it — reported
against BOSL2's `highlight()` example, whose pink cube was cut open by the
scale numbers over it.

Discarding empty texels in `_LABEL_FRAG` is not enough on its own: an
antialiased edge texel is faint but not empty, so it still wrote depth and
still cut its own pixel out. Six pixels survived that way, which is what
sent the fix to the depth mask instead. The discard stays because skipping
empty texels is cheaper than blending nothing.

`test_headless_render.py` renders the same `#` body twice, with and without
scale labels, and fails on any pixel that is body without them and
background with them.

## Orientation cube

A chamfered cube about 45 px across, parked 6 px from the viewport's top-right corner (the widget itself is 58 px, sized to the chamfered cube's farthest vertex rather than a full cube's corner, so the margin is the real gap) (`window/orientation_cube.py`, `OrientationCube`; created only when `Viewport(orientation_cube=True)`: the main window, and every 3D data viewer since #793 — the 3D path and turtle editors, the VNF viewer, a 3D grid or heightfield and a 4×4 affine matrix. A 2D viewer passes `False`, since a cube has nothing to orient there). It mirrors the camera's orientation, including roll, and offers 26 clickable patches: 6 face squares labelled `X+`/`X-`/`Y+`/`Y-`/`Z+`/`Z-`, 12 edge bevels and 8 corner bevels. Clicking one turns it to face the viewer — an edge brings both its faces obliquely into view, a corner all three. `+X`/`+Y`/`+Z` are tinted with the same red/green/blue the axes use, mixed 55% toward the neutral face grey so the label still reads; the negative faces stay grey, mirroring how the axes only colour their positive halves.

**A plain QWidget painted with QPainter, not geometry in the GL scene.** The cube is a fixed-size 2D overlay, and everything it needs is easier and more exact in QPainter: labels are `drawText` rather than a texture per face; clicking is point-in-polygon against the very polygons that were drawn, rather than a colour-picking readback or a ray cast against bevel geometry; and nothing touches the ModernGL context, so there is no GL state to save, restore or get wrong. The projection is orthographic, which is what makes this work as well as it does — under an orthographic projection a square face always projects to a *parallelogram*, so a single affine `QTransform` maps a label's text box onto it exactly.

Two details that are easy to get wrong, and were:

- **Label orientation** must try both directions around each face quad, not just the four rotations of the stored corner order. That order winds outward for three faces and inward for the other three (the `(axis, u, v)` triple flips handedness with the face's sign), so filtering on `det > 0` alone silently dropped the labels on three faces entirely. Among the candidates that read forwards, the one whose "down" edge points most nearly along the face's fixed foot wins: Z- for the four vertical faces, Y- for `Z+`/`Z-`. The foot is fixed in model space rather than "most nearly down the screen" so a label never re-orients itself as the camera swings — that read as the label spinning. The score is by direction, not edge length, or a foreshortened foot edge loses to a longer sideways one at grazing views.
- **Hit-testing runs smallest-target-first** — corners (hit area grown 2.6×), then edges (1.35×), then everything at true size. The bevels are deliberately thin slivers, so their hit areas are grown about their own centres while what gets *painted* stays exactly the shape of the cube. The ordering is the whole point: an edge bevel grown by a third reaches right over the corner triangles at either end of it, so letting edges and corners compete on depth alone made a click aimed dead centre at a corner select the neighbouring edge — corners became *harder* to hit than with no growing at all.

**Click versus drag**: a press commits to nothing. It becomes a snap-to-view on release if the pointer never travelled more than 3 px, or an orbit the moment it does — so a shaky click still snaps, and a drag never also snaps at the end. Dragging uses `Viewport._orbit_turntable`, the same rule and sensitivity as dragging the model itself; the cube is a second handle on one camera, not a second camera.

**Right-click** the cube for a menu of the named views -- the View menu's, in its order and with its labels: Top, Bottom, Left, Right, Front, Back, Isometric, View All, Center (`Viewport.VIEW_MENU`, `_show_view_menu`). Each shows the View menu's shortcut for it as currently bound, read from `MainWindow._view_preset_actions` up the parent chain (so a 3D data viewer's cube shows the main window's) and set on the menu's own action with `WidgetShortcut` context, which displays it without binding it a second time. A view chosen there is set on the viewport the cube belongs to. **Double-click** the cube for Isometric: the pair's first click has already started the swing to the face under it, and the double-click's swing takes over from that one (`OrientationCube.mouseDoubleClickEvent`, which deliberately does not fall through to `mousePressEvent` as QWidget's default does, or the second click would snap to the face again).

## Reference axes

OpenSCAD's small corner axes (`GLView::showSmallaxes`), 6 px from the viewport's lower-left corner (`window/axis_indicator.py`, `AxisIndicator`, #881): X, Y and Z in the scene axes' red, green and blue, 30 px long, each tipped with OpenSCAD's stroked letter in the colour scheme's axes colour, turned with the camera under an orthographic projection and drawn farthest first. A click-through QPainter widget for the cube's reasons, created alongside it. **Preferences ▸ Viewport ▸ Orientation** shows the cube, the axes, or both (the default; `viewport/orientationIndicator`), applied to every viewport that has them (`Viewport.set_orientation_indicator`).

**Double-click** on the model, in the main viewport, makes the point under the cursor the camera's target, as OpenSCAD's `QGLView::mouseDoubleClickEvent` does: angle and distance stay, and a double-click on empty space does nothing. The point comes from `ray_cast_point`, the measuring tools' hit test. Not in the data viewers, whose editors give plain clicks on points their own meaning, nor while measuring.

## View animation

`Viewport.animate_camera_to(azimuth, elevation)` swings the camera over 350 ms on an `InOutCubic` curve rather than cutting. Both the orientation cube and every named View-menu preset (Ctrl+4…Ctrl+0) route through it, so the two ways to reach a view behave identically — and `Viewport.VIEW_PRESETS` holds angles the cube derives independently from its face normals (`orientation_cube.azimuth_elevation_for`), including the same just-shy-of-the-pole dodge for Top/Bottom, so both land on identical numbers.

Azimuth interpolates along the **shortest signed arc** (350° → 10° turns forward through 0, not backwards through 180°), roll interpolates to 0 so a rolled camera levels out on the way, and the animation lands exactly on the requested values rather than on whatever the last eased sample was. Any direct camera input — a viewport drag, a zoom, another cube click — calls `stop_view_animation()` and wins immediately rather than fighting an animation still writing azimuth/elevation underneath it. **View All** is framing rather than an orientation change, so it still applies at once.

## Selection

Command-click triggers:
```
ray cast → hit triangle → run_original_id lookup → AST node → highlight source span in the editor + visual highlight in viewport
```

Command-click always lands on the leaf geometry node (innermost primitive).

**A pick outside the edited file is refused.** An `originalID` maps to the node
that PRODUCED the geometry, which for anything a library builds is a node inside
that library -- including a plain `cube(10)` once BOSL2 is included, since BOSL2
overrides the primitives with its own modules. Those nodes carry byte offsets
into the *library* file, and every consumer here splices at
`node.position.start_offset` in the *user's* buffer: a `translate()` for a node
at offset 85256 of a 59-character script was appended to the end of it, wrapping
nothing. `MainWindow._editable_node_for_id` is the one lookup all of them go
through now, and it returns None unless `position.origin` is the file the
rendered tab is showing (`_tab_owns_origin`, matching `file_path` or the temp
copy the worker parsed, the same pair the coverage overlay matches on).

**With evaluator >=1.21.0 the pick resolves through the call chain.** Each
`id_to_node` entry carries `call_sites`: every frame behind the geometry,
innermost first, library frames included. A single `cuboid()` is 24 of them,
most inside BOSL2's own `attachable`/`_attach_transform` layers.

**Right-clicking the view lists that chain** (#927), as OpenSCAD's right-click after F5 does:
the shape under the pointer, its frames **outermost first**, each `name (where:line)` -- the name
read from the source at the frame's span (frames carry no name), a library file as `library
BOSL2/shapes3d.scad`, the rendered script by its tab name. Frames in the libraries folder go under a
trailing **Library Calls** submenu, so the top level lists only the user's own calls (#1157); a chain
wholly inside libraries stays flat. Names are read at the span's **byte** offset (`_indexed_span` for a
tab, raw bytes for a file on disk): read as character indices, an accented comment or a CRLF library
shifted them (`ranslate`, `?`). Choosing one selects the shape at that
level and shows the line (`_viewport_context_menu` -> `_select_at_level`, shared with Ctrl+Cmd+Up/Down
stepping). Only a right-click that did not pan opens it: the viewport holds a right-press menu event
until the release (`Viewport.event`), and the data viewers' viewports keep their own menus.
Hovering an entry highlights its call in the rendered tab, as OpenSCAD's does (`_preview_trace_line`);
a call in any other file highlights nothing, and dismissing the menu puts back the selection's own highlight.

`_selectable_span_for_id` picks the level and returns it with the tab that owns
it. The default is **the last frame in the rendered script** -- an ordinary user
wants their own line, not BOSL2's insides, even when a library file happens to
be open. Failing that it takes the innermost frame in any *other* open tab, so a
library a BOSL2 author has opened is still reachable when the chain never
re-enters the script. None when nothing is reachable: top-level geometry in a
`use`d file that is not open has no line to show.

Read through `getattr`, so an older evaluator (no `call_sites`) still refuses
rather than breaking.

**A read-only file selects but does not edit.** `_editable_span_for_id` is
everything selectable minus anything in a read-only tab, and installed libraries
open read-only (`_load_into_tab`). So stepping into BOSL2 shows the line that
built the shape without offering to change it. Unticking **Edit ▸ Read Only** is
the deliberate act that makes it editable -- which is what a BOSL2 author does.

The viewport is told which it has: `set_selection_editable` hides the transform
tools and disarms any running one, and arrow-key nudging declines, so a
read-only selection offers nothing that would fail. The viewport itself knows
nothing about tabs; `_on_selection_changed` tells it.

**The level query is pure.** `_span_at_level(orig_id, level=None)` reads no
shared state and writes none; `_selectable_span_for_id` is the only thing that
touches the stored level, and only when the picked id changes. Every scan over
the id map uses the pure one.

That split exists because the mutating version leaked: `_apply_pending_reselect`
walks every id looking for one span, and left the level set from whichever id it
touched last. Carried onto the next pick it was silently **clamped** into that
object's shorter list -- landing on the whole statement instead of the inner
call. With the statement selected there is no enclosing transform in front of
it, so `find_transform_chain` came back empty and a drag stacked a new wrapper
instead of updating the one that was there.

**Stepping through the chain.** ⌃⌘↑ walks the pick outwards, toward top level;
⌃⌘↓ walks it in, toward the callee -- the same sense as a debugger's stack pane.
It joins the ⌃⌘1/2/3 family already used for viewport-wide modes.

Two earlier choices were wrong, both because they were checked against the
*viewport's* bindings rather than the app's: ⌥↑/⌥↓ moves a **line** in the code
editor, and PageUp/PageDown pages the caret there. Separate widgets, so neither
clashed technically -- but a chord should not mean two unrelated things in one
app, which is the same reason the nudge helpers are shared rather than
re-derived per viewport.

`_selection_levels` builds the list: the node's own span when the user wrote it,
then every chain frame naming a file that exists. Consecutive frames naming the
same span collapse -- a `cuboid()` chain is 24 frames and repeats lines (BOSL2's
`translate` wrapper is itself a module), so stepping through duplicates would
just feel broken.

Stepping into a frame whose file is not open **opens it without rendering**
(`open_file_by_path(..., render=False)`). Rendering it would replace the very
geometry the selection belongs to. Installed libraries open read-only, so this
reveals BOSL2's layers without offering to edit them, and the console names the
file, line and level so the walk is legible.

Because the span is the innermost frame *in the script*, it sits inside any
enclosing `translate(...)` -- which is what lets the gizmo's backwards-looking
merge regex find that wrapper and update it rather than adding a second.

The consequence to know: geometry from a module called twice attributes to the
same line in that module's body both times, so a drag on either instance moves
both. Telling instances apart is what stepping *outwards* through the chain is
for (#455).

**[DIFFERS]** Selected objects are tinted green, not outlined — the fallback below is what shipped; no stencil-buffer outline exists (`SceneRenderer._highlight_color`, applied per-buffer in the draw loop).

> Original intent: outlined via a stencil buffer technique, falling back to mesh tinting if outline rendering proved too expensive.

Selecting a shape reveals the transform tool buttons (Translate, Rotate, Scale). They are **in the viewport**, stacked down its left edge under the perspective toggle — not on the main toolbar, where they first shipped: a tool that only applies to a selection reads better next to the selection than in a strip that is mostly view and render commands. `Viewport._tool_btns` is a dict of three checkable `QToolButton`s; `_sync_tool_buttons()` shows or hides them with the selection and disarms the active tool when the selection goes away, so no gizmo is ever left drawn over nothing.

Only one runs at a time, and clicking the running one turns it off (`Viewport._active_tool`, `-1` for none).

## Measurement

Three viewport measuring tools, toggled from the toolbar and mutually exclusive (a `QActionGroup` with `ExclusionPolicy.ExclusiveOptional`, so all may be off). All are disabled whenever there is no geometry to measure — `MainWindow._update_measure_actions_enabled()`.

| Tool | Picks | Reports |
|---|---|---|
| Linear | Two points | Distance between them |
| Angle | Three points | Angle at the second, the vertex |
| Edges and Faces (#1131) | Two points, edges or faces | Everything the pair defines (below) |

Each click ray-casts to a surface point (`SceneRenderer.ray_cast_point`), then `snap_at()`/`choose_snap()` snap it to a vertex or feature edge if one is near in *screen* space, falling back to the raw surface point. Priority is vertex, then edge, then face, with a hole's centre as below.

The edges offered are filtered by `feature_edges_of_triangle()`, which keeps an edge only if it is a boundary or its dihedral angle is sharp. Without that, a flat square face — two triangles — would offer its triangulation diagonal as a snap target, which moves when `$fn` changes and means nothing.

### Hole centres

A click inside a hole measures from the hole's **centre**, in all three tools (#1270). A through-hole has nothing under the cursor to hit, so such a click used to be refused as a miss. `MeshTopology.holes()` finds them: a hole is an inner boundary loop of a planar face, and its centre is the area centroid of that loop, so it is exact for a circle, a square, a slot or a window, and a stray vertex part-way along a side does not move it. The point lies in the plane of the face the hole is in. A rim that is a regular polygon of five or more sides also has a **diameter**, over its corners, as `circle(d=)` means it. A hole drilled into a curved surface has no planar rim and is not found.

`SceneRenderer._probe()` asks `hole_through()` which hole the cursor's ray enters, from the front and before it hits anything. That order is what leaves out a boss (the same loop in the plate's face, but the boss is hit first) and a flush inlay. `hole_centre_wins()` then decides:

- looking straight through, anywhere in the hole gives the centre, unless a vertex or edge is within snapping range;
- where the hole's wall or another part shows through it, the click must be within 14 px of the centre;
- either way the centre beats a vertex or edge only by being nearer on screen, so a hole a few pixels wide can still be picked.

A blind hole's floor keeps its own `face cp` in Edges and Faces. Finding the holes needs the `MeshTopology`, so Linear and Angle now build it on the first hover too; the holes add ~0.4 s for a 400K-triangle plate with 1,500 holes and almost nothing for a mesh without any.

### Edges and Faces

The viewport holds triangle soup, so `engine/mesh_features.py`'s `MeshTopology` recovers adjacency by matching corners by position (packed int64 keys and 1-D `np.unique`: ~0.1 s for 110K triangles, ~0.65 s for 680K). It is built on the first hover after a render and cached on the `MeshBuffer`, which the next render discards. A **face** is a connected set of coplanar triangles, so a cube side is one face and each facet of a `$fn` cylinder is its own: true to the mesh. An **edge** is a straight run of feature edges (the same 20° rule), so a cube edge split by a vertex on it still measures its full length.

`SceneRenderer.feature_at()` picks, in priority order: a vertex (highlighting the edges meeting there), an edge's midpoint, a face's centroid (the points are tagged `vertex`/`edge cp`/`face cp`, or `hole cp` for a hole's centre, which also reports its diameter), then the edge, then the face (its outline highlighted). The first selection is logged at once: an edge's length and ends, a face's normal, area and centroid. The second completes the measurement, and every line `mesh_features.measure()` has for the pair goes to the console under `Measurements:`:

| Pair | Reports |
|---|---|
| point–point | distance, dx/dy/dz |
| point–edge | shortest distance to the segment, and to its infinite line |
| point–face | signed distance to the face's plane (negative behind it) |
| edge–edge | shortest distance between the segments; their angle (0–90°, edges have no direction) |
| edge–face | angle to the plane; the distance too, when parallel |
| face–face | angle between the normals; the distance between the planes, when parallel |

The overlay draws each selection (a face with its normal as an arrow) and a dimension line between the closest points, labelled with the headline value.

Finished measurements draw as overlay lines (`Viewport.upload_lines`) with a `_MeasureLabel` per measurement. A label is dismissed by clicking it; Escape peels one measurement at a time rather than clearing them all.

## Nudging

**Typing in the view goes to the editor** (#841). A click in the main viewport gives it keyboard focus (for the arrow keys below), and text typed there used to go nowhere until the editor was clicked, which also moved its caret. Now any text key with no Ctrl/Cmd -- none of which the view uses itself -- moves the focus to the current tab's editor and is typed there, at the caret and selection the editor already had (`Viewport._forward_typing`, wired through `typing_target`; a data viewer's viewport has none). A read-only editor takes nothing. With nothing selected for them to nudge, the caret keys (arrows, Home/End, Page Up/Down) go to the editor the same way, so an arrow is a way back to it; those go even to a read-only editor (`_CARET_KEYS`).

Arrow keys move the selected object without arming any tool, matching the
editable data viewports key for key: 1 unit, 0.1 with Cmd, 10 with Shift
(`_key_nudge_magnitude`), along the two world axes the screen most nearly shows
(`_key_nudge_delta` with `_view_locked_axis`). Those three helpers moved from
`data_viewers.py` to `viewport.py` so both sides share one definition --
`data_viewers` already imports `viewport`, so the dependency only runs one way.

A nudge emits `translate_committed`, the same signal a gizmo drag emits on
mouse-up, so it is the same source rewrite and the same single undo step.

**With the Rotate tool armed the arrows turn instead of moving**, in steps of
90/15/1 degrees (`ROTATION_NUDGE_STEPS`, keyed by what `_key_nudge_magnitude`
returns, exactly as `_HEIGHT_NUDGE_STEPS` does for a heightfield). A 1-unit step
is right for a wall thickness and useless for an angle; the coarse/normal/fine
relationship is kept, so Shift and Cmd still mean one thing.

**Left is counter-clockwise and Right is clockwise, as the viewer sees it.**
That is rotation about the **view** axis -- the one `_view_locked_axis` picks out
as useless for *dragging*, because it is foreshortened to a point, and which is
for that very reason the natural one for keys: "turn this a quarter turn" is a
screen-plane operation, not a turntable one.

`_screen_roll_axis` returns that axis and the sign that makes a positive angle
read as counter-clockwise. The sign matters because a rotation looks CCW only
from the positive end of its axis, so viewing the same model from behind flips
it. Verified by rotating a marker from five viewpoints rather than by reasoning
about the right-hand rule.

Up/Down tip the model away from and toward the viewer, about the screen-right
axis from `_key_nudge_axes` (shared with the translate nudge).

### Nudging a number in the editor

The same idea without the viewport: **right-click a number or an expression in
the code editor and pick "Adjust Value..."**, and Up/Down step that value in
place.
Escape or a click anywhere ends it. This reaches what a gizmo cannot -- a
`$fn`, a wall thickness, a `left(wall/2)` whose value is not a literal at all --
and it is the whole of issue #459.

`find_value_span(source, offset)` decides what the caret is "on". The rules are
the ones a person would expect and each one exists because the obvious
alternative is wrong:

- **A vector nudges per component.** `translate([1, 2, 3])` with the caret on
  the `2` gives the `2`, not the vector. `_arg_spans` splits on commas with
  string, comment and bracket nesting respected, and -- unlike `_split_args`,
  which strips whitespace and so cannot say *where* an argument was -- returns
  real offsets.
- **The caret on a comma or a bracket takes the whole group.** Clicking
  precisely on a digit is not a reasonable thing to ask of a mouse.
- **An expression is a value.** `left(wall/2)` offers `wall/2`, and a step
  appends: `left(wall/2 + 1)`. `nudge_component` only recomputes when the text
  is a plain number; anything else keeps its meaning and grows a delta, so a
  nudged expression still tracks `wall`. The user asked for exactly this.
- **A named argument gives its value, not the binding.** `_split_argument_name`
  drops a leading `name =`, so `angle=90` steps to `angle=105` instead of
  growing an `angle=90 + 15`. A bare identifier and a single `=` are required,
  so `f(a == b)` stays whole.

`is_angle_value` decides the step size. An angle is a value inside a rotation
call (`ROTATION_CALLS`: `rotate`, and BOSL2's `rot`/`xrot`/`yrot`/`zrot`) *or*
one bound to an angle-named argument (`_ANGLE_ARGS`), which is what makes
`rotate_extrude(angle=90)` and `linear_extrude(twist=90)` behave -- the name is
the only signal there, since the call is not a rotation. An angle steps
90/15/1 degrees, everything else 10/1/0.1 units -- the same table the viewport's
rotate nudge uses, so there is one definition of what Shift and Cmd mean.

**The status bar says what is armed**, because arming is modal and leaves no
other mark on the window -- without it the arrow keys would silently mean
something new. `_nudge_status_text` names the value, the three step sizes and
Escape, and it is rebuilt on every step, so the value shown is the current one.
The modifiers are spelled by `_modifier_label`, which asks `QKeySequence` for
`Shift+Up`/`Ctrl+Up` and takes the arrow back off -- Qt renders a bare modifier
as the empty string, and asking Qt at all is what keeps Cmd-vs-Ctrl out of the
code. `focusOutEvent` disarms, so switching tabs does not leave the bar
promising arrow keys this editor no longer receives.

The window's `_on_value_nudged` pushes one `_GizmoCmd` per step with
`merge_id=1004`, so holding the key is a single undo. **The render is
debounced** (`_VALUE_NUDGE_RENDER_DELAY_MS`, 400ms): an arrow key repeats faster
than any real model renders. Re-arming after each step uses the *new* text's
length, since a step can change it (`45` to `-45`, `10` to `9.9`).

Read-only tabs offer no menu item, for the same reason they offer no gizmos.

## Transform Gizmos

When a tool is active, axis handles are drawn over the selected shape. Dragging a handle edits the AST directly:

| Tool | Handle | AST effect |
|---|---|---|
| Translate | Arrow per axis | Modify/insert `translate([x,y,z])` wrapper |
| Rotate | Arc per axis | Modify/insert `rotate(...)` wrapper, pivoting about the selection's centre |
| Scale | Handle per axis | Modify/insert `scale([x,y,z])` wrapper, pivoting about the selection's centre |
| Scale (Shift+drag) | Any axis handle | Scale all three components uniformly |
| Extrude | One +Z arrow | Modify/insert `linear_extrude(height=h)` |
| Extrude Centered | One +Z arrow | The same, with `center=true` |

### Extrude and Extrude Centered

Offered only for a **2D shape**, or a shape already **inside a
`linear_extrude`** (whose body is 3D, but whose height they edit):
`MainWindow._is_extrudable` asks the renderer whether every buffer of the
selection is a flat preview slab (`SceneRenderer.selected_is_2d`), and failing
that looks for the extrude in the source (`scad_format.find_extrude_call`).
Both draw and pick a single +Z arrow (`EXTRUDE_GIZMOS`).

**The drag previews the extrusion** (`Viewport._preview_extrusion`): the
selection is stretched along Z by a model matrix (`SceneRenderer.drag_extrude`,
`z -> k*z + off`) to the extrusion the drag would commit, and the new height is
shown beside the arrow's tip (`_extrude_label`) rather than at the bottom of
the view. A 2D shape starts at height 0 and grows up from its own plane; an
existing extrusion starts at its bounding-box height, with its shape at the
bottom -- or in the middle when it is `center=true`, which MainWindow reads from
the source (`scad_format.extrude_is_centered`) and passes with
`set_selection_extrudable`. Extrude Centered grows both ways from that plane.
Past zero the shape is left as it is and the label says so. The height is the
bounding box's, so under an outer `scale()` it is the scaled one -- the commit
still adds the drag to the height written in the source.

**2D shapes are drawn 0.01 thick** (`FLAT_PREVIEW_HEIGHT`), passed to the
evaluator as `flat_preview_height` by the render worker and the debugger, so
a 2D shape reads as the flat contour it is. OpenSCAD's preview slab is 1 unit
and everything else keeps that: docs images and `--viewall` framing depend on
it, and export always gets the 1-unit slab (a 2D-only script exports it).

The rewrite is `scad_format.extrude_edit`, tested in
`tests/test_extrude_edit.py`:

- **A new extrusion** wraps the node *outside* its transform chain, as a new
  translate would: `translate([10,0]) circle(4)` becomes
  `linear_extrude(height=10) translate([10,0]) circle(4)`. It needs an upward
  drag; a downward one says so in the status bar and writes nothing.
- **An existing one** has its height adjusted like a translate component --
  a number recomputed, an expression appended to (`h` becomes `h + 5`), a
  missing height taken as OpenSCAD's default 100 -- and every other argument
  (twist, slices, scale, convexity) kept as written. A numeric height is never
  taken to zero or below.
- **The tool sets `center`**: Extrude writes `false` into a `center` that is
  there and adds none where there is none; Extrude Centered writes `true`,
  adding `center=true` if needed. Positional arguments stay positional.

Selecting a 2D shape at all needed an evaluator change: a `CrossSection` has
no run IDs, so a 2D shape's preview slab mapped to no source until
openscad_cpp_evaluator gave each section an ID of its own
(`ColoredBody::sectionId`).

### A drag quantizes to the same numbers a nudge would

A drag used to round to a fixed 0.1 (1 degree for Rotate) whatever you held,
so dragging a part into place left `3.7` in the source where nudging it there
would have left `4`, and the modifiers meant nothing at all while dragging.
`_quantize(value, step)` now snaps every drag to the step the *keyboard* would
have used, read from the same tables:

| Tool | plain | Shift | Cmd |
|---|---|---|---|
| Translate | 1 | 10 | 0.1 |
| Rotate | 15° | 90° | 1° |
| Scale | ×0.1 | ×0.1 *(uniform)* | ×0.01 |

**Scale has no coarse step because Shift is already spent there** -- on the
scale gizmo it means "all three axes", and a modifier cannot mean two things
at once. `_SCALE_DRAG_STEPS` keys on the same magnitude anyway so the lookup
is uniform, it simply maps 10 and 1 to the same 0.1. A scale is a ratio, which
is also why it does not inherit the 10/1/0.1 of a distance: those would leap
past every useful value.

The modifiers are read **live** from `QApplication.keyboardModifiers()` on each
mouse-move, not captured at the press: a drag is long enough to change your
mind about how fine you want it partway through.

Two thresholds had to follow. `_commit_gizmo_drag` re-rounded a translate to
one decimal, which threw a 0.01 drag away; and it dropped a scale within 0.05
of 1.0, which threw away *every* Cmd-drag. The scale one now reads half the
smallest step out of the table rather than repeating a constant.

`_quantize` rounds its result to 4 places. That is against binary floating
point, not against the drag: 0.1 has no exact representation, so three steps
of it is `0.30000000000000004` and the source file would say so.

### Which way a ring turns

`_axis_ring_hit` reports the drag angle as
`arctan2(radial . perp2, radial . perp1)` in a per-ring plane frame, and
**`perp1 x perp2` must equal that ring's own axis**. That is what makes a
positive drag angle a positive `rotate()` -- the number actually written into
the source.

The Y ring had `perp1 = X, perp2 = Z`, and `X x Z` is *minus* Y, so dragging it
turned the model backwards while X and Z were correct. It is `Z, X` now
(`Z x X = Y`). A sign error in one frame of three is what a shared invariant
catches and three hand-written frames do not, so
`tests/test_rotate_ring_handedness.py` asserts the cross product for all three
rather than the one that was wrong.

### Handle size

`GIZMO_SCALE` (in `engine/renderer.py`) is the handle length as a fraction of
the camera distance, so the gizmo holds the same apparent size however far out
you are zoomed. Both the drawing and the two hit tests read it, and so does the
viewport's scale drag, which needs the same length to turn a drag into a ratio.
It was a bare `0.14` in those four places -- which is how a handle and the
region that picks it drift apart -- and is now `0.07`, half the old size.

**The pick tolerance is deliberately not derived from it**: both
`_pick_translate_axis` and `_pick_rotate_axis` accept a hit within 12 *screen
pixels* of the handle, so a smaller handle is drawn smaller without becoming
harder to grab.

## How Tool Choice Resolves Edit Ambiguity

The active tool declares which transform type to edit — no intent inference needed. For each tool activation on a selected node:

1. Search the AST for an existing transform wrapper of the matching type immediately enclosing the selected node
2. If found: update its vector argument via a **targeted source span replacement** (not full code regeneration)
3. If not found: insert a new wrapper around the selected node's source span

Step 1 is `scad_format.find_transform_call`, which scans *backwards* from the
node's span: over whitespace and comments, back through the matching `)` --
counting nesting and stepping over strings, so `translate([f("a)b"), 0, 0])`
closes where it actually closes -- and then checks the identifier in front of
it. `vector_arg` reads the argument, by keyword (`v` for translate/scale, `a`
for rotate) or position, padding a short vector the way OpenSCAD does: z=0 for
translate, z=1 for scale, so `scale([2,2])` does not come back flattened.

This replaced a regex that matched only a literal three-element
`translate([a, b, c])` anchored to the node. A named argument, a two-element
vector, a comment between wrapper and child, or anything nested all missed, and
step 3 then inserted a *second* wrapper instead of updating the first (#452).

The span does not always sit *after* its wrappers. The evaluator attributes
some bodies to the statement rather than to the call inside it, and then the
span **begins with** the very transform a drag should update -- scanning only
backwards finds nothing in front of it, and the drag wrapped the statement in a
second one. `transform_at` is the forward counterpart to `find_transform_call`,
tried when the backwards walk yields no wrapper of the right kind. When the
wrapper is at the span's own start the node does not shift, so `new_node_start`
is `call.start` rather than the shifted offset.

A vector that is not plain numbers -- `translate([x, 0, 0])`, `[1+1, 0, 0]` --
is found but deliberately **not** rewritten: the drag wraps instead, because
replacing an expression with a number would throw the user's own work away.

`translate/rotate/scale` share one implementation (`_commit_transform`); they
differed only in the op name and how an existing vector combines with the drag.
A merged rewrite replaces exactly the wrapper's own span, so a comment between
it and the node stays where the user put it. A named argument is normalised to
positional on rewrite.

**Re-selecting after a commit.** A drag or a nudge asks for its node back
through `_restore_selection_after_gizmo`, which only *records* the offset:
`_render()` starts a QThread and returns, so at that moment `id_to_node` is
still the map from before the edit, with spans at the old offsets. Searching it
there matched nothing and cleared the selection -- one nudge deselected the
object, and a second was impossible.

The request records **where the edit began**, not where the node is predicted
to land. Predicting an exact offset does not survive a body's span changing
level between renders: one attributed to its statement before the edit can be
attributed to the call inside it afterwards, a wrapper's width later, and the
prediction then missed by about 24 characters and the selection was cleared.
Bodies are ordered by position, so the first one whose span starts at or after
the edit is the statement that was edited, whatever level it ended up at.

The request also carries **which render must satisfy it**: `(render_id, offset)`,
the id of the render the edit itself started. A render already in flight when
the edit lands carries the id map from *before* it, and if that one finished
first it consumed the offset, matched nothing and cleared the selection. There
is usually only a stale render in flight for the *first* nudge after a click,
which is why it looked intermittent. An older render now leaves the request
pending; a later one still honours it, since it is rendering the same source.

`_on_render_done` consumes it (`_apply_pending_reselect`), past the `render_id`
guard so a superseded render never re-selects. It also refreshes
`set_selection_editable`, which is otherwise left at whatever the last *click*
set. The match is on the **editable**
span, since for library-built geometry the producing node's span is in another
file entirely.

**Two ordering constraints, not one.** It must run after `self.id_to_node =
id_to_node`, or it searches the pre-edit map; and after
`Viewport.load_geometry`, whose `SceneRenderer` call ends with
`self.selected_id = None`. Re-selecting before the upload drew the gizmo for an
instant and then had it wiped -- the arrows flickered and the object deselected
anyway. Both are asserted in `tests/test_selection_origin_guard.py`, along with
the premise that `load_geometry` really does clear the selection.

## Value Overlay

During translate/rotate/scale, a text readout of the current value is shown in the viewport (`Viewport._delta_label`, bottom-centre).

**[NOT IMPLEMENTED]** — the rest of this subsection. `_delta_label` is a read-only `QLabel`: it displays, it cannot be typed into or focused, and there is no commit/cancel path through it. (The same label is reused by data-viewer vertex drags to name the constrained plane.)

> The user can type an exact value instead of dragging; committing applies the same source rewrite rules as a drag commit.
>
> Enter commits; Escape cancels and reverts to the pre-interaction state. The ghost mesh updates on commit (Enter), not while typing. The text field only gets focus on click — no auto-focus on drag-start.
>
> Displayed value follows the source rewrite classification: absolute value for a literal number or a bare variable set to a number; delta for an expression.

## Transform Edit Rules

- **Nested transforms of the same type**: modify the innermost matching wrapper. The backwards scan starts at the node, so the innermost is the only one it reaches.
- **Transform composition order**: a new wrapper goes **outside** any the node is already wrapped in, and a merge updates the **outermost** wrapper of that type. This is what makes a world-aligned handle tell the truth — inserted inside, a drag on the world-x handle of `rotate([0,0,45]) cube(10)` moved the object along the *rotated* x (#453).

  `find_transform_chain` walks out while each enclosing call is one of `TRANSFORM_WRAPPERS` (translate, rotate, scale, mirror, resize, multmatrix, color) and **stops at anything else**. A `for` is a wrapper too, but hoisting a drag outside the loop would move every iteration rather than the one the user grabbed; the same goes for `if`, a `difference()` operand and a user module's call.

  An *inner* wrapper of the same type is deliberately left alone: merging into the `translate` in `rotate([0,0,45]) translate([1,0,0]) cube(10)` would move along the rotated axis, so a new outer one is added instead.
- **A released drag stays where it was dropped** until the render its edit started lands: `SceneRenderer.hold_drag` keeps the translate/rotate/scale preview on the selection, and the next `load_geometry` drops it. The part used to snap back to its old position for the whole render, seconds on a slow model, which read as the edit being lost (#817). The selection's bounding box follows the hold, so the gizmo and a second drag before the render lands use where the part now is. That second drag edits the code where the first left the part: the id map still describes the text before the first edit, and the render under way has already moved the parse path, so `_gizmo_target` uses `_gizmo_followup` (the text after the last gizmo edit and the node's offset in it) until the render lands. Without it the second drag's edit was dropped and the part jumped back (#838).
- **Rotate and scale pivot about the selection's bounding-box centre**, as the drag preview does. A bare `rotate()`/`scale()` pivots about the origin, so away from it the edit is `translate(c) rotate(a) translate(-c)`, and the part used to jump on release (#838). `c` is written to 4 decimal places (a 2D shape's at z=0), and a later drag about the same `c` updates the middle call instead of adding three more. `translate(-c)` is folded into the translate the part already sits in, when that is a vector of plain numbers, and dropped when the two cancel -- the usual case, since `c` is mostly where the part sits -- so a turn reads `translate(c) rotate(a) ...` rather than leaving `translate(-c) translate(t)` side by side (#1235). An expression is never folded. A later drag still finds the middle call: it only needs `translate(c)` outermost, since turning again about `c` changes nothing after it. A turn by an angle that is not a multiple of 90° usually moves the bounding-box centre, so the next drag about it wraps again. At the origin a plain `rotate()`/`scale()` is written and updated as before. Plain transforms on purpose: BOSL2's `rot(cp=)` would need the include. See `scad_format.transform_edit`.
- **Live drag preview** — **[NOT IMPLEMENTED]**. There is no ghost mesh; only the delta readout updates during a drag. The AST edit and re-render still happen on mouse-up, as one undo step.
  > Original intent: wireframe ghost copy of the mesh during drag.
- **Gizmo orientation**: handles are world-axis aligned (`Viewport._AXIS_DIRS` is the identity basis), at the selection's bounding-box centre, and since #453 the *edit* is world-aligned to match — a drag on the world-x handle moves the object along world x whatever it is wrapped in.

  Local-frame handles were the original intent and are not what shipped. They would need the object's accumulated transform, and nothing keeps it: bodies reach the renderer already baked into world space and `ColoredBody` carries no matrix, so it would have to be reconstructed from source or added to the evaluator. Aligning the edit to the handles instead needed neither, and leaves the two agreeing — which was the actual complaint.

## Source Rewrite Rules (Intent Preservation)

A drag commit keeps each component's **own text** and adjusts it:

| Component | Rewrite |
|---|---|
| A number (`10`, `1.5`) | Recomputed: `translate([10,0,0])` dragged +1 becomes `[11, 0, 0]` |
| An expression (`wall/2`) | The adjustment is appended: `wall/2 + 1`. The relationship survives |
| A delta this already added (`wall/2 + 1`) | Folded, not chained: another +1 gives `wall/2 + 2`, and -1 gives back `wall/2` |
| Untouched by this drag | **Left exactly as written.** `1e3` stays `1e3`, `1.500` stays `1.500` |

Scale multiplies instead of adding, and parenthesises: `scale([w+1,1,1])` doubled is `(w+1) * 2`, never `w+1 * 2`.

That last row matters as much as the others: the old rewrite pushed all three components through `f"{v:.4g}"` whatever the drag touched, so a drag along x reformatted y and z as a side effect.

**What is still not implemented** is the variable *declaration* case: nothing reads or writes a variable's declaration site, so `x = base/2` used in `translate([x,0,0])` has the delta appended inline rather than at the declaration.

> Original intent for that case:
>
> | Argument form | Rewrite strategy |
> |---|---|
> | Variable set to a literal (`x = 10`) | Update the literal at the variable's declaration site |
> | Variable set to an expression (`x = base/2`) | Append a delta at the declaration site: `x = base/2 + 5` |
>
> Editing a variable declaration affects all sites referencing it — intentional, preserving the user's parametric relationships.
