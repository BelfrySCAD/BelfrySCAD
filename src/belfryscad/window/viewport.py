from __future__ import annotations
import math
import sys
import time
from pathlib import Path
import numpy as np
from dataclasses import dataclass, field

from PySide6.QtOpenGLWidgets import QOpenGLWidget
from PySide6.QtWidgets import QApplication, QLabel, QMenu, QPushButton
from PySide6.QtCore import (Qt, QPoint, QSize, Signal, QTimer, QVariantAnimation,
                             QEasingCurve, QEvent)
from PySide6.QtGui import (QMouseEvent, QWheelEvent, QNativeGestureEvent,
                            QPainter, QPixmap, QIcon, QInputDevice, QTouchEvent,
                            QContextMenuEvent, QGuiApplication, QKeyEvent, QImage)

from belfryscad.engine.renderer import (Camera, light_from_pointer, EXTRUDE_GIZMOS, GIZMO_SCALE, SceneRenderer,
                                        _project_to_screen)
from belfryscad.window.debugger import _debug_icon

_ICONS_DIR = Path(__file__).parent.parent / "resources" / "icons"

# Ignore near-zero scroll deltas, which otherwise jitter the camera.
_WHEEL_DEADSPOT = 5
# One mouse-wheel notch (angleDelta 120) zooms by this factor, matching
# OpenSCAD's Camera::zoom.
_WHEEL_ZOOM_BASE = 0.9

# Trackpad axis conventions vary by platform, and on macOS the pan sign
# also flips with the user's "natural scrolling" preference -- which Qt
# folds into pixelDelta() rather than exposing separately. Both were
# settled on a real trackpad, not derived: Qt's RotateNativeGesture
# value() turned out to be clockwise-positive on macOS, the same sense
# _outer_ring_roll_delta_deg already uses, so it needs no flip on the way
# into `cam.roll -= ...` (an earlier -1.0 here rotated the wrong way).
# These stay named constants because they're the only plausible thing to
# change if a future Qt or platform reverses either convention.
_TRACKPAD_PAN_SIGN = 1.0


# A swipe counts as the trackpad's if trackpad touch points arrived this
# recently: macOS sends them while fingers rest on the pad, ahead of and
# alongside the scroll, and none at all for a Magic Mouse (probed).
_TRACKPAD_TOUCH_WINDOW = 0.5


def _swipe_zooms(is_mac: bool, trackpad_touched: bool) -> bool:
    """A swipe zooms when it is a Magic Mouse's -- on macOS, a swipe with no
    trackpad touch points behind it -- and pans otherwise. Elsewhere a
    swipe is always a trackpad's, so it pans."""
    return is_mac and not trackpad_touched


def _is_swipe(event: QWheelEvent) -> bool:
    """A trackpad / Magic Mouse swipe rather than a wheel: it has a scroll
    phase (macOS, Wayland) or comes from a TouchPad device (X11, macOS).
    Not pixelDelta() -- see Viewport.wheelEvent."""
    return (event.phase() != Qt.ScrollPhase.NoScrollPhase
            or event.pointingDevice().type() == QInputDevice.DeviceType.TouchPad)
_ROTATE_GESTURE_SIGN = 1.0


def _recolored_icon_pixmap(name: str, size: int, color: Qt.GlobalColor, prefix: str = "debug") -> QPixmap:
    """Render a `{prefix}-{name}.svg` icon at `size`x`size`, recolored solid
    `color` (keeping the original alpha/shape) — most of these icons are
    a normal dark-gray for menus/toolbars, but the viewport's dark
    translucent overlays need them in white for contrast."""
    if prefix == "debug":
        icon = _debug_icon(name)
    else:
        path = _ICONS_DIR / f"{prefix}-{name}.svg"
        icon = QIcon(str(path)) if path.exists() else QIcon()
    pixmap = icon.pixmap(size, size)
    recolored = QPixmap(pixmap.size())
    # icon.pixmap(size, size) returns a pixmap sized size*devicePixelRatio
    # in raw pixels on a HiDPI screen, with devicePixelRatio() set so its
    # LOGICAL size is still size x size -- but a freshly-constructed
    # QPixmap always defaults devicePixelRatio to 1.0, so without this,
    # `recolored`'s logical size silently becomes size*dpr x size*dpr
    # instead of size x size. drawPixmap below then only fills the
    # top-left 1/dpr fraction of `recolored`'s canvas (the rest stays
    # transparent), and every consumer that fits this into a fixed
    # logical-pixel icon slot (setIconSize, QLabel.setPixmap) shrinks
    # that already-too-small glyph even further -- reproduced only on a
    # HiDPI/Retina display (dpr > 1), never on a standard external
    # monitor (dpr == 1, where this mismatch is a no-op).
    recolored.setDevicePixelRatio(pixmap.devicePixelRatio())
    recolored.fill(Qt.GlobalColor.transparent)
    painter = QPainter(recolored)
    painter.drawPixmap(0, 0, pixmap)
    painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_SourceIn)
    painter.fillRect(recolored.rect(), color)
    painter.end()
    return recolored


#: The plane frame each rotation ring measures its drag angle in, as
#: `arctan2(radial . perp2, radial . perp1)`.
#:
#: **`perp1 x perp2` must equal the ring's own axis.** That is what makes a
#: positive angle a right-handed turn about it, which is what `rotate()`
#: writes. The Y ring had `X, Z` -- and `X x Z` is *minus* Y, so dragging it
#: turned the model backwards while X and Z were correct.
_RING_PERP1 = [
    np.array([0.0, 1.0, 0.0], dtype=np.float64),  # X ring: Y x Z = X
    np.array([0.0, 0.0, 1.0], dtype=np.float64),  # Y ring: Z x X = Y
    np.array([1.0, 0.0, 0.0], dtype=np.float64),  # Z ring: X x Y = Z
]
_RING_PERP2 = [
    np.array([0.0, 0.0, 1.0], dtype=np.float64),
    np.array([1.0, 0.0, 0.0], dtype=np.float64),
    np.array([0.0, 1.0, 0.0], dtype=np.float64),
]


def _outer_ring_roll_delta_deg(x: float, y: float, dx: float, dy: float,
                                width: float, height: float) -> float | None:
    """Shift+drag "Orbit" mode: if (x, y) -- the drag's new mouse position --
    falls in the outer 20% of the viewport's inscribed circle, returns the
    on-screen (clockwise-positive) angle the mouse just swept around the
    viewport center, for rolling the view like a dial rim; otherwise None
    (drag is close enough to center for the normal trackball tilt instead).
    Screen y grows downward, so an increasing atan2(y, x) angle already
    reads as clockwise motion -- no extra sign flip needed here."""
    cx, cy = width / 2.0, height / 2.0
    radius = min(width, height) / 2.0
    if radius <= 0:
        return None
    nx, ny = (x - cx) / radius, (y - cy) / radius
    if (nx * nx + ny * ny) ** 0.5 < 0.8:
        return None
    old_x, old_y = x - dx, y - dy
    angle_old = math.atan2(old_y - cy, old_x - cx)
    angle_new = math.atan2(y - cy, x - cx)
    delta = (angle_new - angle_old + math.pi) % (2 * math.pi) - math.pi
    return math.degrees(delta)


class _MeasureLabel(QLabel):
    """A measurement's floating readout. Clicking it dismisses that
    measurement -- the label is the only part of a measurement big enough
    to aim at, so it is what the click has to land on."""

    clicked = Signal(object)

    def __init__(self, parent=None):
        super().__init__("", parent)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setToolTip("Click to dismiss this measurement")

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self.clicked.emit(self)
            event.accept()
            return
        super().mousePressEvent(event)


#: Every distinct paintGL traceback -> [count, first, last] (ISO times), for
#: the SIGUSR1 state dump: a 3D view whose drawing fails every frame keeps
#: its last picture and looks frozen while the app runs on (#703).
PAINT_ERRORS: dict[str, list] = {}


def _now_iso() -> str:
    import datetime
    return datetime.datetime.now().isoformat(timespec="seconds")


def point_literal(p) -> str:
    """`[10, 0, 2.5]`: an OpenSCAD vector, to 4 decimals, trailing zeros
    dropped. Snapped points carry float noise a script doesn't want."""
    def num(c):
        t = f"{float(c):.4f}".rstrip("0").rstrip(".")
        return "0" if t in ("", "-0") else t
    return "[" + ", ".join(num(c) for c in p) + "]"


@dataclass
class Measurement:
    """One finished measurement, in world space.

    Points are kept rather than the derived number so the overlay can be
    redrawn from any camera angle, and so a measurement reads the same
    however the view moves. They do NOT survive a re-render: a point
    snapped to a vertex that no longer exists would still draw, and a
    plausible wrong number is worse than none.
    """
    kind: str                 # "distance" | "angle" | "features"
    points: list              # 2 for a distance, 3 for an angle (middle = vertex);
                              # for features, the ends of its dimension line
    snaps: list               # how each point was snapped: vertex/edge/face
    # "features" only (#1131): the two selections, the console report and
    # the label's text, all fixed when it is taken.
    features: list = field(default_factory=list)
    lines: list = field(default_factory=list)
    head: str = ""

    def value(self) -> float:
        """Length, or degrees at the middle point."""
        if self.kind == "distance":
            return float(np.linalg.norm(self.points[1] - self.points[0]))
        a = self.points[0] - self.points[1]
        b = self.points[2] - self.points[1]
        na, nb = float(np.linalg.norm(a)), float(np.linalg.norm(b))
        if na == 0 or nb == 0:
            return float("nan")     # a leg of no length has no angle
        cos = float(np.dot(a, b)) / (na * nb)
        return float(np.degrees(np.arccos(max(-1.0, min(1.0, cos)))))

    def where(self) -> str:
        """The points, as literals to copy into a script (#1118)."""
        if self.kind == "features":
            return ""
        p = [point_literal(x) for x in self.points]
        if self.kind == "distance":
            return f"from {p[0]} to {p[1]}"
        return f"at {p[1]} between {p[0]} and {p[2]}"

    def label(self) -> str:
        if self.kind == "features":
            return self.head
        v = self.value()
        if self.kind == "distance":
            d = self.points[1] - self.points[0]
            return (f"{v:.3f}  (dx {d[0]:.3f}, dy {d[1]:.3f}, dz {d[2]:.3f})")
        if v != v:      # NaN
            return "angle undefined (a leg has zero length)"
        la = float(np.linalg.norm(self.points[0] - self.points[1]))
        lb = float(np.linalg.norm(self.points[2] - self.points[1]))
        return f"{v:.3f}\u00b0  (legs {la:.3f}, {lb:.3f})"


# Arrow-key nudging, shared by this viewport and every editable data
# viewport. They live here rather than with the data viewers because
# those modules already import this one.
def _view_locked_axis(camera) -> int:
    """Return 0/1/2 (X/Y/Z) for whichever world axis is most nearly parallel
    to the camera's current view direction — the one axis a 2D mouse drag
    can't usefully control (foreshortened to ~a point), so 3D vertex-
    dragging locks it and moves the vertex only within the plane spanned by
    the other two (most-perpendicular-to-view) axes."""
    forward = camera.target - camera.eye_position()
    norm = np.linalg.norm(forward)
    if norm > 0:
        forward = forward / norm
    return int(np.argmax(np.abs(forward)))


def _key_nudge_magnitude(modifiers) -> float:
    """Arrow-key nudge step size for the held modifiers: Cmd (`Control` on
    macOS) for a fine 0.1-unit nudge, Shift for a coarse 10-unit nudge,
    neither for the default 1-unit nudge. Shared by every editable
    viewport's `keyPressEvent`."""
    if modifiers & Qt.KeyboardModifier.ControlModifier:  # Cmd on macOS
        return 0.1
    if modifiers & Qt.KeyboardModifier.ShiftModifier:
        return 10.0
    return 1.0


def _key_nudge_axes(camera, lock_axis: int):
    """The world axes the arrow keys drive: (screen-right, screen-up).

    Shared so a translate nudge and a rotate nudge read the screen the same
    way -- Left/Right always means the same world axis whichever tool is
    armed.
    """
    free_axes = [a for a in range(3) if a != lock_axis]
    cam_right = camera.view_matrix()[0, :3]
    right_axis = max(free_axes, key=lambda a: abs(cam_right[a]))
    up_axis = free_axes[0] if right_axis == free_axes[1] else free_axes[1]
    return right_axis, up_axis


def _screen_roll_axis(camera):
    """(axis, sign) for turning the model the way the viewer sees it.

    CW/CCW *on screen* is rotation about the VIEW axis -- the one
    `_view_locked_axis` picks out as useless for dragging, because it is
    foreshortened to a point. Turning about it is exactly what a keyboard
    can do well: the object spins in the screen plane.

    `sign` makes a positive angle read as counter-clockwise. A rotation is
    CCW when seen from the positive end of its axis, so an axis pointing
    INTO the screen has to be driven negatively to look CCW to someone in
    front of it.
    """
    forward = camera.target - camera.eye_position()
    norm = np.linalg.norm(forward)
    if norm > 0:
        forward = forward / norm
    axis = int(np.argmax(np.abs(forward)))
    return axis, (-1.0 if forward[axis] > 0 else 1.0)


#: Rotation's own nudge steps, keyed by what `_key_nudge_magnitude` returns.
#: Its 10/1/0.1 are world units, sized for distance; an angle wants quarter
#: turns, 15-degree increments and single degrees. Same coarse/normal/fine
#: relationship, so the modifiers still mean one thing -- only the quantity
#: changes with what is being nudged, exactly as _HEIGHT_NUDGE_STEPS does
#: for a heightfield.
ROTATION_NUDGE_STEPS = {10.0: 90.0, 1.0: 15.0, 0.1: 1.0}


#: Scale's own drag steps, keyed the same way. A scale is a ratio, so the
#: 10/1/0.1 of a distance would leap straight past every useful value.
#: Shift is not in the table: on the scale gizmo it already means "all three
#: axes", and a modifier cannot mean two things at once.
_SCALE_DRAG_STEPS = {10.0: 0.1, 1.0: 0.1, 0.1: 0.01}


def _quantize(value: float, step: float) -> float:
    """`value` snapped to the nearest multiple of `step`.

    What makes a drag land on the same numbers a nudge would, so a source
    file does not end up with a hand-dragged 3.7000000000000002 beside a
    nudged 4. The final round is against binary floating point: 0.1 has no
    exact representation, so 3 * 0.1 is not 0.3 without it."""
    return round(round(value / step) * step, 4)



def _key_nudge_delta(camera, lock_axis: int, key, magnitude: float = 1.0) -> np.ndarray | None:
    """World-space delta (`magnitude` world units, from `_key_nudge_magnitude`)
    for arrow-key vertex nudging, confined to the same axis-locked plane
    Cmd+drag uses (`_view_locked_axis`/`_ray_plane_axis_locked`) rather
    than a fixed pair of world axes -- important once the locked plane
    isn't the always-top-down XY plane a 2D viewport uses, e.g. a 3D
    grid/path orbited to look along +/-X or +/-Y instead of +/-Z. Unlike a
    drag (which can move freely to anywhere in that plane), each key press
    changes exactly one coordinate: of the plane's two free axes,
    "Right"/"Left" moves along whichever one the camera's actual
    screen-right direction (`view_matrix()` row 0 -- the same row the
    gimbal-lock regression tests read) has the larger component in
    (sign-matched), and "Up"/"Down" does the same using screen-up (row 1)
    against the *other* free axis -- so a press always reads as a clean
    single-axis nudge in the table, oriented to match the screen
    regardless of camera orientation. Returns None for any other key."""
    free_axes = [a for a in range(3) if a != lock_axis]
    view = camera.view_matrix()
    cam_right = view[0, :3]
    cam_up = view[1, :3]

    def _snap(v, axis):
        delta = np.zeros(3)
        delta[axis] = magnitude if v[axis] >= 0 else -magnitude
        return delta

    right_axis, up_axis = _key_nudge_axes(camera, lock_axis)
    right_delta = _snap(cam_right, right_axis)
    up_delta = _snap(cam_up, up_axis)
    return {
        Qt.Key.Key_Right: right_delta,
        Qt.Key.Key_Left: -right_delta,
        Qt.Key.Key_Up: up_delta,
        Qt.Key.Key_Down: -up_delta,
    }.get(key)


#: Keys that move the editor's caret, forwarded by `Viewport._forward_typing`.
_CARET_KEYS = frozenset({Qt.Key.Key_Left, Qt.Key.Key_Right, Qt.Key.Key_Up, Qt.Key.Key_Down,
                         Qt.Key.Key_Home, Qt.Key.Key_End, Qt.Key.Key_PageUp, Qt.Key.Key_PageDown})


class _QtGLLoader:
    """moderngl's loader protocol, answered by Qt's own current context.

    Qt already knows whether it made an EGL or a GLX context, and has the
    library loaded. moderngl on Linux guesses instead, both ways wrongly:
    the first context dlopens `libEGL.so`/`libGL.so` -- unversioned names
    that only the -dev packages install, so a stock desktop gets no context
    at all -- and every later one assumes GLX, which native Wayland never
    has current. Either way the process segfaulted. See
    scripts/gl_context_probe.py and .github/workflows/linux-display.yml.
    """

    def __init__(self):
        from PySide6.QtGui import QOpenGLContext
        self._qctx = QOpenGLContext.currentContext()

    def load_opengl_function(self, name):
        return self._qctx.getProcAddress(name.encode())

    def __enter__(self):
        pass

    def __exit__(self, *args):
        pass

    def release(self):
        pass


def _attach_moderngl(require: int = 330):
    """A moderngl context on the QOpenGLWidget's context, current now."""
    import moderngl
    if not sys.platform.startswith("linux"):
        # ponytail: Linux only -- macOS and Windows attach correctly
        # through moderngl's own path, and this one is proven on Linux.
        return moderngl.create_context(require=require)
    # init_context takes a loader but returns nothing: it stores the result
    # as moderngl's process default, which is where get_context reads it.
    # Each viewport overwrites that default with its own; nothing here reads
    # it except to collect the context just made.
    moderngl.init_context(_QtGLLoader())
    ctx = moderngl.get_context()
    if ctx.version_code < require:
        raise ValueError(f"Requested OpenGL version {require}, got version {ctx.version_code}")
    return ctx


#: Every tool that draws a gizmo and takes a drag.
_GIZMO_TOOLS = (0, 1, 2) + EXTRUDE_GIZMOS


# A grabbed frame's formats with alpha, and the same bytes read as opaque.
_OPAQUE_FORMATS = {
    QImage.Format.Format_ARGB32: QImage.Format.Format_RGB32,
    QImage.Format.Format_ARGB32_Premultiplied: QImage.Format.Format_RGB32,
    QImage.Format.Format_RGBA8888: QImage.Format.Format_RGBX8888,
    QImage.Format.Format_RGBA8888_Premultiplied: QImage.Format.Format_RGBX8888,
}


def opaque_image(image: QImage) -> QImage:
    """The image with its alpha ignored, RGB untouched: what the viewport
    shows. The clear now writes alpha 1.0, but blending still writes the
    partial alpha of whatever translucent geometry (`%` ghosts, `#`
    highlight ghosts) it drew over that background, while the RGB already
    holds the scene blended against the background colour; so where a grab
    keeps alpha (Windows) those pixels came out transparent (#921).
    headless_render.paint_rgba does the same for -o out.png."""
    opaque = _OPAQUE_FORMATS.get(image.format())
    if opaque is not None:
        image.reinterpretAsFormat(opaque)
    return image


class Viewport(QOpenGLWidget):
    selection_changed   = Signal(int)                    # originalID or -1
    translate_committed = Signal(float, float, float)    # world-space delta
    selection_level_step = Signal(int)  # -1 deeper into the callee, +1 out toward top level
    context_menu_requested = Signal(QPoint, QPoint)      # a right-click, not a pan: (pos, global pos)
    rotate_committed    = Signal(int, float)             # axis (0/1/2), degrees
    extrude_committed   = Signal(float, bool)            # height delta, centred
    scale_committed     = Signal(int, float, bool)       # axis (0/1/2), factor, uniform
    camera_changed      = Signal()                       # emitted on any camera movement
    view_preset_chosen  = Signal(str)                    # set_view_preset's name (demo recording)
    size_changed        = Signal(int, int)               # emitted on viewport resize (w, h)
    busy_cancel_requested = Signal()                     # the busy overlay's close box was clicked (#530)
    #: A callable giving the code editor that text typed here goes to, or
    #: None (#841). The main window's viewport has one; a data viewer's has not.
    typing_target = None
    perspective_toggled = Signal(bool)                    # emitted on click, new perspective state
    measurement_taken   = Signal(object)                  # a finished Measurement
    measurement_dismissed = Signal(int)                   # index into the list
    measure_progress    = Signal(str)                     # prompt for the next click
    measure_log         = Signal(str)                     # a line for the console

    def __init__(self, parent=None, selectable: bool = True, pan_speed: float = 1.0,
                 orientation_cube: bool = False):
        super().__init__(parent)
        self.setMinimumSize(400, 300)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self._ctx = None
        self._renderer = SceneRenderer()
        self._last_mouse: QPoint | None = None
        self._mouse_button: Qt.MouseButton | None = None
        self._orbit_enabled: bool = True   # subclasses disable for locked 2D top-down views
        self._pan_speed = pan_speed   # data-viewer dialogs use 2x the main viewport's right-drag pan speed
        self.setMouseTracking(True)
        # Trackpad touch points tell a trackpad swipe from a Magic Mouse one
        # (wheelEvent). macOS only: elsewhere a widget accepting touch would
        # stop a touchscreen's drags from reaching it as mouse events.
        self._last_trackpad_touch = float("-inf")
        self._swipe_zoom_mode = False
        if sys.platform == "darwin":
            self.setAttribute(Qt.WidgetAttribute.WA_AcceptTouchEvents)
        self._frame_count: int = 0
        self._pending_load = None
        self._last_bb_min: np.ndarray | None = None
        self._last_bb_max: np.ndarray | None = None

        # Ctrl+click AST-id selection (main window only — data-viewer
        # subclasses pass selectable=False so Ctrl+drag orbits like any
        # other drag instead of attempting to select/ray-cast).
        self._selectable = selectable

        # Tool state
        self._active_tool: int = -1   # -1=none, 0=translate, 1=rotate, 2=scale,
                                      # 3=extrude, 4=extrude centred

        # Measurement. `_measure_mode` is None, "distance" or "angle";
        # `_measure_pending` collects the snapped points of the measurement
        # being taken. Finished ones live in MainWindow, not here -- the
        # viewport draws them but does not own the list.
        self._measure_mode = None
        self._measure_pending: list = []
        self._measure_hover = None
        # Measure Features (#1131): the selections made, and what the
        # cursor is over as (Feature, highlight segments).
        self._measure_pending_features: list = []
        self._measure_hover_feature = None
        self._measurements: list = []

        # Delta overlay label
        self._delta_label = QLabel("", self)
        self._delta_label.setStyleSheet(
            "QLabel { background: rgba(0,0,0,160); color: white;"
            " padding: 4px 10px; border-radius: 4px;"
            " font-family: Menlo; font-size: 13px; }"
        )
        self._delta_label.hide()
        # The extrude drag's height, beside the arrow rather than at the
        # bottom of the view: it is a length along that arrow.
        self._extrude_label = QLabel("", self)
        self._extrude_label.setStyleSheet(self._delta_label.styleSheet())
        self._extrude_label.hide()

        # Measurement readout, one label per finished measurement plus the
        # one being taken. Same treatment as the delta overlay.
        self._measure_labels: list = []

        # Orientation cube: the main window and every 3D data viewer; not a
        # 2D one, whose view is locked top-down and must not be turned.
        # A plain child QWidget, so it never touches the GL context.
        # Beside it, OpenSCAD's small reference axes in the lower-left
        # corner (#881); Preferences > Viewport chooses either or both.
        self._orientation_cube = None
        self._axis_indicator = None
        self._view_anim = None      # in-flight orientation-cube view swing
        if orientation_cube:
            from .orientation_cube import OrientationCube
            from .axis_indicator import AxisIndicator
            self._orientation_cube = OrientationCube(self)
            self._orientation_cube.view_requested.connect(self._on_orientation_cube_view)
            self._orientation_cube.orbit_requested.connect(self._on_orientation_cube_orbit)
            self._orientation_cube.preset_requested.connect(self.set_view_preset)
            self._orientation_cube.menu_requested.connect(self._show_view_menu)
            self._axis_indicator = AxisIndicator(
                self, label_color=lambda: self._renderer.axes_color)
            self._orientation_cube.stereo = self._axis_indicator.stereo = self._overlay_stereo
            self._overlay_key = None
            self.camera_changed.connect(self._sync_orientation_cube)
            self._sync_orientation_cube()
            from .preferences import load_preference
            self.set_orientation_indicator(load_preference("viewport/orientationIndicator"))

        # Gizmo drag state
        self._gizmo_drag_axis: int = -1
        self._drag_axis_world: np.ndarray = np.zeros(3, dtype=np.float32)
        self._drag_gizmo_center: np.ndarray = np.zeros(3, dtype=np.float32)
        self._drag_start_1d: float = 0.0

        # Busy overlay (render or debug)
        self._render_busy: bool = False
        self._debug_busy: bool = False
        self._debug_paused: bool = False
        self._busy_start: float = 0.0
        self._spinner_frames = ["   ", ".  ", ".. ", "..."]
        self._busy_label = QLabel("", self)
        self._busy_label.setStyleSheet(
            "QLabel { background: rgba(0,0,0,160); color: white;"
            " padding: 8px 18px; border-radius: 8px;"
            " font-family: Menlo; font-size: 18px; }"
        )
        self._busy_label.hide()
        # A close box on the busy overlay, so cancelling is discoverable
        # rather than only bound to Escape (#530). Its own widget rather
        # than text in the label: the label's text is rewritten ten times a
        # second by the spinner, and a clickable region has to survive that.
        # A QPushButton, like the perspective toggle above -- NOT a QLabel
        # with mousePressEvent reassigned. That was the first version, and
        # it was the only such monkeypatch in the codebase: binding a
        # Viewport method onto a child widget's Qt virtual gives the child
        # a Python reference back to its parent, and Windows CI died in
        # an unrelated MainWindow test with an access violation
        # (0xC0000005) during teardown. A real button has a real signal.
        self._busy_cancel = QPushButton("✕", self)
        # Named so a widget-tree scan can tell a viewport overlay from a
        # dialog action -- the perspective toggle never needed this only
        # because it carries an icon and no text.
        self._busy_cancel.setObjectName("busyCancel")
        self._busy_cancel.setFlat(True)
        self._busy_cancel.setStyleSheet(
            "QPushButton { background: rgba(0,0,0,160); color: white;"
            " border: none; padding: 8px 12px; border-radius: 8px;"
            " font-family: Menlo; font-size: 18px; }"
            "QPushButton:hover { background: rgba(200,40,40,220); }"
        )
        self._busy_cancel.setToolTip("Cancel (Esc)")
        # The whole window is under a wait cursor while busy; a pointing
        # hand here is what says this one thing is still clickable, which
        # is what the request asked for. Matches the perspective toggle.
        self._busy_cancel.setCursor(Qt.CursorShape.PointingHandCursor)
        self._busy_cancel.hide()
        self._busy_cancel.clicked.connect(self.busy_cancel_requested)
        self._busy_timer = QTimer(self)
        self._busy_timer.timeout.connect(self._update_busy_overlay)

        # Spin: 6 RPM = 36°/s at 30 FPS (33 ms) = 1.2°/tick
        self._spin_timer = QTimer(self)
        self._spin_timer.setInterval(33)
        self._spin_timer.timeout.connect(self._spin_tick)

        # Perspective/orthographic toggle (upper-left corner)
        self._persp_btn = QPushButton(self)
        self._persp_btn.setFlat(True)
        self._persp_btn.setFixedSize(40, 40)
        self._persp_btn.setIconSize(QSize(24, 24))
        self._persp_btn.setStyleSheet(
            "QPushButton { background: rgba(0,0,0,160); border: none; border-radius: 8px; }"
            "QPushButton:hover { background: rgba(0,0,0,200); }"
        )
        self._persp_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._persp_btn.move(12, 12)
        self._persp_btn.clicked.connect(self._on_perspective_button_clicked)
        self.refresh_perspective_icon()

        # Transform tools, stacked under the perspective toggle. Hidden
        # until something is selected: a gizmo needs a shape to act on, and
        # a button that does nothing is worse than one that is not there.
        self._tool_btns: dict = {}
        for row, (tool_id, icon_name, tip) in enumerate((
            (0, "translate", "Translate"),
            (1, "rotate", "Rotate"),
            (2, "scale", "Scale"),
            (3, "extrude", "Extrude"),
            (4, "extrude-centered", "Extrude Centered"),
        )):
            btn = QPushButton(self)
            btn.setFlat(True)
            btn.setCheckable(True)
            btn.setFixedSize(40, 40)
            btn.setIconSize(QSize(24, 24))
            btn.setStyleSheet(
                "QPushButton { background: rgba(0,0,0,160); border: none;"
                " border-radius: 8px; }"
                "QPushButton:hover { background: rgba(0,0,0,200); }"
                "QPushButton:checked { background: rgba(80,140,220,220); }"
            )
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            btn.setToolTip(tip)
            btn.setIcon(QIcon(_recolored_icon_pixmap(
                icon_name, 24, Qt.GlobalColor.white, prefix="tool")))
            btn.move(12, 12 + (row + 1) * 46)
            btn.clicked.connect(lambda _checked=False, t=tool_id: self._on_tool_button(t))
            btn.hide()
            self._tool_btns[tool_id] = btn

    # ------------------------------------------------------------------
    # GL lifecycle
    # ------------------------------------------------------------------

    def initializeGL(self):
        self._ctx = _attach_moderngl(330)
        self._renderer.initialize(self._ctx)
        if self._pending_load is not None:
            fn = self._pending_load
            self._pending_load = None
            try:
                fn()
            except Exception:
                # Not raised out of initializeGL: Qt's C++ caller cannot take
                # a Python exception, which stayed set and failed every event
                # after it until the app died (a VNF with bad face indices).
                # This view stays empty; the app goes on.
                import traceback
                print("Viewer load failed:", traceback.format_exc(), flush=True)

    def schedule_load(self, fn):
        """Schedule a geometry-load function to run once GL is initialized
        (immediately if it already is). Lets callers (e.g. a dialog
        constructing this widget) load geometry before `initializeGL` has
        necessarily run yet."""
        if self._ctx is not None:
            fn()
        else:
            self._pending_load = fn

    def resizeGL(self, w, h):
        if self._ctx:
            self._ctx.viewport = (0, 0, w, h)
            self._renderer.set_viewport(w, h)
        if self._orientation_cube is not None:
            self._orientation_cube.place_in(self.width())
            self._axis_indicator.place_in(self.height())
        if self._debug_paused or self._render_busy or self._debug_busy:
            self._position_busy_label()
        self.size_changed.emit(w, h)

    def paintGL(self):
        try:
            if getattr(self, "_orientation_cube", None) is not None:
                self._sync_overlay_stereo()
            fbo_id = self.defaultFramebufferObject()
            self._renderer.under_paint = getattr(self, "_paint_under", None)
            self._renderer.paint(qt_fbo_id=fbo_id, extra_paint=self._paint_extra)
            self._frame_count += 1
        except Exception:
            import traceback
            text = traceback.format_exc()
            seen = PAINT_ERRORS.get(text)
            if seen is None:
                # Once per distinct error: it repeats every frame, and a
                # terminal full of copies is where #703's got cut off.
                PAINT_ERRORS[text] = [1, _now_iso(), _now_iso()]
                print("paintGL error:", text, flush=True)
            else:
                seen[0] += 1
                seen[2] = _now_iso()

    def _paint_extra(self, mvp: np.ndarray):
        """Hook for subclasses (data-viewer dialogs) to draw their own
        overlay geometry — e.g. blinking selection markers — in the same
        eye's `mvp` as the main scene. No-op by default."""
        pass

    # ------------------------------------------------------------------
    # Measurement overlay
    # ------------------------------------------------------------------

    _MEASURE_RGB = (1.0, 0.85, 0.25)
    _PENDING_RGB = (0.55, 0.85, 1.0)

    def _measure_marker_size(self) -> float:
        """Cross size, scaled to the camera so it stays legible at any zoom
        without redrawing on every orbit."""
        return float(self._renderer.camera.distance) * 0.012

    def _measure_segments(self):
        """[(a, b, rgb)] for everything the measurement overlay draws."""
        segs = []

        def cross(p, rgb):
            r = self._measure_marker_size()
            for axis in range(3):
                d = np.zeros(3)
                d[axis] = r
                segs.append((p - d, p + d, rgb))

        def feature(f, rgb):
            for a, b in f.segments():
                segs.append((a, b, rgb))
            if f.kind == "point":
                cross(f.point, rgb)
            elif f.kind == "face":       # its normal, as an arrow off the centroid
                tip = f.point + f.face.normal * self._measure_marker_size() * 6
                segs.append((f.point, tip, rgb))

        for m in self._measurements:
            rgb = self._MEASURE_RGB
            if m.kind == "features":
                for f in m.features:
                    feature(f, rgb)
                if not np.allclose(m.points[0], m.points[1]):
                    segs.append((m.points[0], m.points[1], rgb))
                continue
            if m.kind == "distance":
                segs.append((m.points[0], m.points[1], rgb))
            else:
                segs.append((m.points[1], m.points[0], rgb))
                segs.append((m.points[1], m.points[2], rgb))
            for p in m.points:
                cross(p, rgb)

        # The one being taken: placed points, plus a rubber band to
        # whatever the cursor is currently over.
        if self._measure_mode == self.MEASURE_FEATURES:
            for f in self._measure_pending_features:
                feature(f, self._PENDING_RGB)
            if self._measure_hover_feature is not None:
                f, highlight = self._measure_hover_feature
                for a, b in highlight:
                    segs.append((a, b, self._PENDING_RGB))
                if f.kind == "point":
                    cross(f.point, self._PENDING_RGB)
            return segs
        placed = [p for p, _ in self._measure_pending]
        for p in placed:
            cross(p, self._PENDING_RGB)
        if self._measure_mode is not None and self._measure_hover is not None:
            hp = self._measure_hover[0]
            cross(hp, self._PENDING_RGB)
            if placed:
                anchor_pt = placed[1] if len(placed) >= 2 else placed[0]
                segs.append((anchor_pt, hp, self._PENDING_RGB))
                if len(placed) >= 2:
                    segs.append((placed[1], placed[0], self._PENDING_RGB))
        return segs

    def _rebuild_measure_overlay(self):
        """Push the overlay into the renderer's line buffers.

        Rebuilt rather than drawn per frame: the segment count is tiny, and
        a buffer means orbiting costs nothing.
        """
        if self._ctx is None:
            return
        self.makeCurrent()
        try:
            self._renderer.clear_lines()
            segs = self._measure_segments()
            if segs:
                rows = []
                for a, b, rgb in segs:
                    rows.append([a[0], a[1], a[2], *rgb])
                    rows.append([b[0], b[1], b[2], *rgb])
                self._renderer.upload_lines(np.array(rows, dtype=np.float32))
        finally:
            self.doneCurrent()
        self._refresh_measure_labels()

    def _on_measure_label_clicked(self, label):
        """Dismiss whichever measurement this label is currently showing.
        Resolved now rather than captured when the label was made: labels
        are reused as the list changes, so a stored index would go stale."""
        try:
            index = self._measure_labels.index(label)
        except ValueError:
            return
        if index < len(self._measurements):
            self.measurement_dismissed.emit(index)

    def _refresh_measure_labels(self):
        """One floating label per measurement, at the midpoint of what it
        measures."""
        while len(self._measure_labels) < len(self._measurements):
            lab = _MeasureLabel(self)
            lab.setStyleSheet(
                "QLabel { background: rgba(0,0,0,170); color: #ffd94a;"
                " padding: 2px 7px; border-radius: 4px;"
                " font-family: Menlo; font-size: 12px; }")
            lab.clicked.connect(self._on_measure_label_clicked)
            self._measure_labels.append(lab)
        for lab in self._measure_labels[len(self._measurements):]:
            lab.hide()

        w, h = self.width(), self.height()
        aspect = w / h if h > 0 else 1.0
        mvp = (self._renderer.camera.projection_matrix(aspect)
                @ self._renderer.camera.view_matrix())
        for m, lab in zip(self._measurements, self._measure_labels):
            anchor_pt = (m.points[0] + m.points[1]) / 2.0 if m.kind != "angle" \
                else m.points[1]
            clip = mvp.astype(np.float64) @ np.array(
                [anchor_pt[0], anchor_pt[1], anchor_pt[2], 1.0])
            if clip[3] <= 0:
                lab.hide()          # behind the camera
                continue
            ndc = clip[:2] / clip[3]
            x = (ndc[0] * 0.5 + 0.5) * w
            y = (1.0 - (ndc[1] * 0.5 + 0.5)) * h
            lab.setText(m.label())
            lab.adjustSize()
            lab.move(int(x - lab.width() / 2), int(y - lab.height() - 6))
            lab.show()
            lab.raise_()

    def paintEvent(self, event):
        super().paintEvent(event)   # triggers paintGL

    def closeEvent(self, event):
        self.makeCurrent()
        self._renderer.release()
        self._ctx = None
        self.doneCurrent()
        super().closeEvent(event)

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def load_geometry(self, bodies):
        self.makeCurrent()
        self._renderer.load_geometry(bodies)
        self.doneCurrent()
        self.update()

    def frame_scene(self, bb_min, bb_max, reframe: bool = True):
        # The clip planes are set from what is drawn (Camera.clip_planes), so
        # they need the bounds even when the camera is not refitted.
        self._renderer.camera.scene_bounds = (np.array(bb_min, dtype=np.float64),
                                              np.array(bb_max, dtype=np.float64))
        # Cache the bounds so "View All" can reframe from them directly (see
        # _frame_all) instead of only being able to derive bounds by scanning
        # live buffers — needed for data viewers whose geometry lives in
        # upload_lines/upload_points buffers, which carry no per-vertex CPU
        # arrays the way CSG MeshBuffers do.
        self._last_bb_min = bb_min.copy() if hasattr(bb_min, "copy") else bb_min
        self._last_bb_max = bb_max.copy() if hasattr(bb_max, "copy") else bb_max
        # reframe=False skips the actual camera re-fit (still updates the
        # cache above, so "View All" stays correct) -- used for a live
        # vertex drag/nudge rebuild, where re-fitting on every move would
        # zoom/recenter the view instead of just keeping the edited vertex
        # on-screen (see Camera.pan_to_keep_visible, called separately by
        # the data viewers' vertex-move handlers).
        if reframe:
            self._renderer.camera.frame_bounds(bb_min, bb_max, self._fit_aspect())
        if self._measurements:
            self._refresh_measure_labels()
        self.camera_changed.emit()
        self.update()

    # ------------------------------------------------------------------
    # Measurement
    # ------------------------------------------------------------------

    MEASURE_DISTANCE = "distance"
    MEASURE_ANGLE = "angle"
    MEASURE_FEATURES = "features"

    def set_measure_mode(self, mode):
        """Enter, switch or leave measurement. Anything half-picked is
        dropped: a leftover point from the other mode would silently become
        part of the next measurement."""
        self._measure_mode = mode
        self._measure_pending = []
        self._measure_hover = None
        self._measure_pending_features = []
        self._measure_hover_feature = None
        self.setCursor(Qt.CursorShape.CrossCursor if mode
                        else Qt.CursorShape.ArrowCursor)
        self.measure_progress.emit(self._measure_prompt())
        self._rebuild_measure_overlay()
        self.update()

    def measure_mode(self):
        return self._measure_mode

    def _measure_prompt(self) -> str:
        if self._measure_mode is None:
            return ""
        n = len(self._measure_pending)
        if self._measure_mode == self.MEASURE_FEATURES:
            return ("Measure: click a point, edge or face." if not self._measure_pending_features
                    else "Measure: click a second point, edge or face.  (Esc cancels)")
        if self._measure_mode == self.MEASURE_DISTANCE:
            return ("Measure: click the first point." if n == 0
                    else "Measure: click the second point.  (Esc cancels)")
        return [
            "Measure angle: click the first point.",
            "Measure angle: click the vertex -- the corner the angle is at.",
            "Measure angle: click the third point.  (Esc cancels)",
        ][min(n, 2)]

    def cancel_measurement(self):
        """Drop a half-taken measurement, staying in the mode."""
        if not self._measure_pending and not self._measure_pending_features:
            return False
        self._measure_pending = []
        self._measure_pending_features = []
        self.measure_progress.emit(self._measure_prompt())
        self._rebuild_measure_overlay()
        self.update()
        return True

    def set_measurements(self, measurements: list):
        """The finished measurements to draw. Owned by MainWindow."""
        self._measurements = list(measurements)
        self._rebuild_measure_overlay()
        self.update()

    def _do_features_click(self, pos) -> bool:
        from belfryscad.engine.mesh_features import describe, measure
        picked = self._renderer.feature_at(pos.x(), pos.y(), self.width(), self.height())
        if picked is None:
            self.measure_progress.emit("Measure: that click missed the model.")
            return True
        f = picked[0]
        pending = self._measure_pending_features
        pending.append(f)
        if len(pending) == 1:
            self.measure_log.emit(describe(f, 1))
        else:
            self._measure_pending_features = []
            lines, head, p, q = measure(pending[0], pending[1])
            report = [describe(pending[0], 1), describe(pending[1], 2)] + lines
            self.measurement_taken.emit(Measurement(
                self.MEASURE_FEATURES, [p, q], [x.tag or x.kind for x in pending],
                features=list(pending), lines=report, head=head))
        self.measure_progress.emit(self._measure_prompt())
        self._rebuild_measure_overlay()
        self.update()
        return True

    def _do_measure_click(self, pos) -> bool:
        if self._measure_mode == self.MEASURE_FEATURES:
            return self._do_features_click(pos)
        snap = self._renderer.snap_at(pos.x(), pos.y(), self.width(), self.height())
        if snap is None:
            # A click on empty space is not a measurement point. Silently
            # ignoring it beats snapping to a far-away vertex that merely
            # happens to be under the cursor.
            self.measure_progress.emit("Measure: that click missed the model.")
            return True
        point, kind = snap
        self._measure_pending.append((np.asarray(point, dtype=np.float64), kind))
        want = 2 if self._measure_mode == self.MEASURE_DISTANCE else 3
        if len(self._measure_pending) >= want:
            points = [p for p, _ in self._measure_pending]
            kinds = [k for _, k in self._measure_pending]
            self._measure_pending = []
            self.measurement_taken.emit(Measurement(self._measure_mode, points, kinds))
        self.measure_progress.emit(self._measure_prompt())
        self._rebuild_measure_overlay()
        self.update()
        return True

    def _on_tool_button(self, tool_id: int):
        """Only one tool runs at a time, and clicking the running one turns
        it off -- otherwise there would be no way to put the gizmo away
        without selecting something else."""
        already = self._active_tool == tool_id
        self.set_active_tool(-1 if already else tool_id)

    def set_selection_editable(self, editable: bool):
        """Whether the selected shape's source can be written to.

        False for a read-only file -- an installed library, until the user
        unticks Edit > Read Only. Selection still works there, because
        seeing which line built a shape is useful even when you are not
        going to change it; the gizmos and arrow-key nudging are what
        cannot apply."""
        self._selection_editable = bool(editable)
        if not self._selection_editable and self._active_tool in _GIZMO_TOOLS:
            self.set_active_tool(-1)
        self._sync_tool_buttons()
        self.update()

    def set_selection_extrudable(self, extrudable: bool, centered: bool = False):
        """Whether the extrude tools apply: the selection is a 2D shape, or
        is already inside a `linear_extrude` whose height they can change --
        and whether that one is `center=true`, which is where its shape sits
        in it, for the drag preview. Decided by MainWindow, which has the
        source to look in."""
        self._selection_extrudable = bool(extrudable)
        self._extrude_centered = bool(centered)
        if not self._selection_extrudable and self._active_tool in EXTRUDE_GIZMOS:
            self.set_active_tool(-1)
        self._sync_tool_buttons()
        self.update()

    def _sync_tool_buttons(self):
        """Show the tools only with an EDITABLE shape selected, and light
        whichever is running. A read-only selection offers no tools, which
        is the visible half of refusing the edit."""
        visible = (self._renderer.selected_id is not None
                   and getattr(self, "_selection_editable", True))
        extrudable = visible and getattr(self, "_selection_extrudable", False)
        for tool_id, btn in getattr(self, "_tool_btns", {}).items():
            shown = extrudable if tool_id in EXTRUDE_GIZMOS else visible
            btn.setVisible(shown)
            btn.setChecked(shown and self._active_tool == tool_id)

    def set_selection(self, orig_id):
        """Set (or clear, with None) the selected shape, keeping the tool
        buttons in step. A tool left running over a cleared selection would
        draw no gizmo and answer no clicks."""
        self._renderer.selected_id = orig_id
        self._renderer.selected_group = frozenset()   # MainWindow sets it per level
        if orig_id is None and self._active_tool in _GIZMO_TOOLS:
            self.set_active_tool(-1)
        self._sync_tool_buttons()
        self.update()

    def set_active_tool(self, tool_id: int):
        self._active_tool = tool_id
        self._renderer.show_gizmo = tool_id in _GIZMO_TOOLS
        self._renderer.gizmo_type = tool_id
        self._gizmo_drag_axis = -1
        self._renderer.active_gizmo_axis = -1
        self._sync_tool_buttons()
        self.update()

    def camera_info(self) -> dict:
        cam = self._renderer.camera
        return {
            "azimuth": cam.azimuth,
            "elevation": cam.elevation,
            "distance": cam.distance,
            "target": cam.target.tolist(),
            "fov": cam.fov,
        }

    def grabFramebuffer(self) -> QImage:
        """Opaque, as OpenSCAD's: frame dumps, Export as Image, Copy Image
        and the AI's view all come through here (`opaque_image`)."""
        return opaque_image(super().grabFramebuffer())

    def set_render_busy(self, busy: bool):
        self._render_busy = busy
        if busy:
            self._debug_busy = False
            self._busy_start = time.monotonic()
            self._update_busy_overlay()
            self._busy_label.show()
            self._busy_cancel.show()
            self._busy_timer.start(100)
        else:
            self._busy_timer.stop()
            self._busy_label.hide()
            self._busy_cancel.hide()

    def set_debug_busy(self, busy: bool):
        self._debug_busy = busy
        if busy:
            self._render_busy = False
            self._busy_start = time.monotonic()
            self._update_busy_overlay()
            self._busy_label.show()
            self._busy_cancel.show()
            self._busy_timer.start(100)
        else:
            self._busy_timer.stop()
            self._busy_label.hide()
            self._busy_cancel.hide()

    def set_debug_paused(self, paused: bool):
        self._debug_busy = False
        self._render_busy = False
        self._debug_paused = paused
        self._busy_timer.stop()
        if paused:
            self._busy_label.setPixmap(_recolored_icon_pixmap("pause", 24, Qt.GlobalColor.white))
            self._busy_label.adjustSize()
            self._position_busy_label()
            self._busy_label.show()
        else:
            self._busy_label.hide()

    def _position_busy_label(self):
        """Top edge, horizontally centred -- shared by the debug-paused
        indicator and the render/debug busy countdown overlay
        (_update_busy_overlay).

        It sat in the upper-RIGHT corner, which is where the orientation
        cube now lives, so both overlays were drawn partly behind it. Top
        centre is the nearest free strip: still clear of the model (the
        placement that was genuinely in the way was the old dead-centre
        one, not this), and clear of all three corner widgets -- the
        perspective button upper-left, the cube upper-right.

        Also re-called from resizeGL so the indicator stays inside the
        viewport -- its position is computed from self.width(), which goes
        stale the moment the viewport is resized while the label is
        showing; nothing else re-triggers a reposition mid-render/mid-pause."""
        margin = 12
        gap = 6
        self._busy_label.adjustSize()
        self._busy_cancel.adjustSize()
        # Centre the PAIR, so the countdown does not shift sideways when
        # the close box appears -- it is the same overlay, just wider.
        total = self._busy_label.width() + gap + self._busy_cancel.width()
        x = max(margin, (self.width() - total) // 2)
        y = margin
        self._busy_label.move(x, y)
        self._busy_cancel.move(x + self._busy_label.width() + gap, y)

    #: Set by lock_orthographic(): a 2D editor, whose view never leaves
    #: square-on top-down, where perspective only distorts what is traced.
    _ortho_locked = False

    def lock_orthographic(self):
        """Make this viewport orthographic for good: no perspective button,
        and View > Perspective leaves it alone (#882)."""
        self._ortho_locked = True
        self._renderer.camera.orthographic = True
        self._persp_btn.hide()
        self.refresh_perspective_icon()

    def _on_perspective_button_clicked(self):
        if self._ortho_locked:
            return
        cam = self._renderer.camera
        cam.orthographic = not cam.orthographic
        self.refresh_perspective_icon()
        if self._measurements:
            self._refresh_measure_labels()
        self.camera_changed.emit()
        self.perspective_toggled.emit(not cam.orthographic)
        self.update()

    def refresh_perspective_icon(self):
        """Sync the upper-left toggle button's icon/tooltip to the camera's
        current projection mode. Public so MainWindow can call it after
        changing camera.orthographic from elsewhere (the View menu's
        "Perspective" checkbox, or restoring a saved preference) -- the
        button's own click handler already keeps itself in sync."""
        orthographic = self._renderer.camera.orthographic
        name = "orthographic" if orthographic else "perspective"
        self._persp_btn.setIcon(QIcon(_recolored_icon_pixmap(name, 24, Qt.GlobalColor.white, prefix="view")))
        self._persp_btn.setToolTip("Orthographic (click for Perspective)" if orthographic
                                    else "Perspective (click for Orthographic)")

    def _update_busy_overlay(self):
        elapsed = time.monotonic() - self._busy_start
        frame = int(elapsed * 4) % len(self._spinner_frames)
        if self._debug_busy:
            self._busy_label.setText(f" Debugging {self._spinner_frames[frame]}")
        else:
            self._busy_label.setText(f" {int(elapsed)}s {self._spinner_frames[frame]}")
        self._busy_label.adjustSize()
        self._position_busy_label()

    # ------------------------------------------------------------------
    # Spin
    # ------------------------------------------------------------------

    def set_spinning(self, enabled: bool):
        if enabled:
            self._spin_timer.start()
        else:
            self._spin_timer.stop()

    def _spin_tick(self):
        cam = self._renderer.camera
        cam.azimuth = (cam.azimuth + 36.0 * 33 / 1000.0) % 360.0
        if self._measurements:
            self._refresh_measure_labels()
        self.camera_changed.emit()
        self.update()

    # ------------------------------------------------------------------
    # Camera view presets
    # ------------------------------------------------------------------

    # Where each named view puts the camera. Top and bottom stop a
    # ten-thousandth of a degree short of +-90, a leftover from when the
    # look-at basis fell back to a fixed +X at the pole; the camera's up
    # vector now follows the azimuth there too (#953), so the dodge is
    # harmless but no longer needed. The azimuth is what fixes their turn.
    #
    # The orientation cube derives the same numbers from its face normals
    # (orientation_cube.azimuth_elevation_for), including this same dodge, so
    # clicking TOP and pressing Ctrl+4 land on identical values.
    VIEW_PRESETS = {
        "top": (270.0, 89.9999),
        "bottom": (0.0, -89.9999),
        "front": (270.0, 0.0),
        "back": (90.0, 0.0),
        "left": (180.0, 0.0),
        "right": (0.0, 0.0),
        "iso": (295.0, 35.0),
    }

    def set_view_preset(self, preset: str):
        self.view_preset_chosen.emit(preset)
        cam = self._renderer.camera
        if preset == "all":
            # Framing, not an orientation change -- nothing to swing through.
            self.stop_view_animation()
            self._frame_all(cam)
            if self._measurements:
                self._refresh_measure_labels()
            self.camera_changed.emit()
            self.update()
            return
        if preset == "center":
            # OpenSCAD's View > Center: the origin back in the middle,
            # rotation and zoom left alone.
            self.stop_view_animation()
            cam.target = np.zeros(3, dtype=np.float32)
            if self._measurements:
                self._refresh_measure_labels()
            self.camera_changed.emit()
            self.update()
            return
        target = self.VIEW_PRESETS.get(preset)
        if target is None:
            return
        # Swung, not cut, so the model's new orientation is readable on the
        # way in -- same animation the orientation cube uses, so the two
        # routes to the same view behave identically.
        self.animate_camera_to(*target)

    def _sync_orientation_cube(self):
        """Mirror the camera's orientation into the cube. Cheap enough to run
        on every camera_changed (it is a 3x3 compare, then a repaint only if
        the rotation actually moved)."""
        if self._orientation_cube is not None:
            view = self._renderer.camera.view_matrix()
            self._orientation_cube.set_orientation(view)
            self._axis_indicator.set_orientation(view)

    def _overlay_stereo(self):
        """(camera, background) for the overlays in anaglyph mode, else None."""
        cam = self._renderer.camera
        return (cam, self._renderer.bg_color) if cam.anaglyph else None

    def _sync_overlay_stereo(self):
        """Repaint the overlays when anything their anaglyph depends on
        changed: they are separate widgets, so a GL repaint misses them."""
        cam = self._renderer.camera
        key = (cam.anaglyph, cam.anaglyph_style, tuple(cam.anaglyph_left_rgb),
               tuple(cam.anaglyph_right_rgb), tuple(self._renderer.bg_color),
               cam.viewer_ipd, cam.viewer_screen_dist, cam.stereo_depth_scale)
        if key != self._overlay_key:
            self._overlay_key = key
            self._orientation_cube.update()
            self._axis_indicator.update()

    def set_orientation_indicator(self, mode: str) -> None:
        """Preferences > Viewport > Orientation: "cube", "axes" or "both"."""
        if self._orientation_cube is not None:
            self._orientation_cube.setVisible(mode in ("cube", "both"))
            self._axis_indicator.setVisible(mode in ("axes", "both"))

    # The orientation cube's right-click menu: the View menu's named views,
    # in its order and with its labels.
    VIEW_MENU = (("&Top", "top"), ("&Bottom", "bottom"), ("&Left", "left"),
                 ("&Right", "right"), ("&Front", "front"), ("Bac&k", "back"),
                 None, ("Is&ometric", "iso"), None,
                 ("View &All", "all"), ("Ce&nter", "center"))

    def _show_view_menu(self, global_pos):
        """The named views, each showing the View menu's shortcut for it as
        it stands (shortcuts can be rebound) -- read from the nearest window
        up the parent chain that keeps them, so a 3D data viewer's cube
        shows the main window's. Chosen here, the view is set on THIS
        viewport, whichever window is active."""
        shortcuts = {}
        w = self
        while w is not None and not shortcuts:
            shortcuts = {p: a.shortcut() for p, a in getattr(w, "_view_preset_actions", {}).items()}
            w = w.parentWidget()
        menu = QMenu(self)
        for item in self.VIEW_MENU:
            if item is None:
                menu.addSeparator()
                continue
            label, preset = item
            act = menu.addAction(label)
            act.triggered.connect(lambda _=False, p=preset: self.set_view_preset(p))
            if preset in shortcuts:
                # Shown, not bound: the View menu's own action is the binding.
                act.setShortcut(shortcuts[preset])
                act.setShortcutContext(Qt.ShortcutContext.WidgetShortcut)
        menu.exec(global_pos)

    def _on_orientation_cube_view(self, azimuth: float, elevation: float):
        self.animate_camera_to(azimuth, elevation)

    def _on_orientation_cube_orbit(self, dx: float, dy: float):
        """Dragging the cube orbits the scene, using the same rule and the
        same sensitivity as dragging in the viewport itself -- the cube is a
        second handle on one camera, not a second camera."""
        self.stop_view_animation()
        self._orbit_turntable(dx, dy)
        if self._measurements:
            self._refresh_measure_labels()
        self.camera_changed.emit()
        self.update()

    def stop_view_animation(self):
        """Drop any in-flight view animation. Any direct camera input (a
        drag, a zoom, another click) must win immediately rather than fight
        an animation still writing azimuth/elevation underneath it."""
        anim = getattr(self, "_view_anim", None)
        if anim is not None:
            anim.stop()
            self._view_anim = None

    def animate_camera_to(self, azimuth: float, elevation: float,
                           duration_ms: int = 350):
        """Swing the camera round to an orientation instead of cutting to it.

        Interpolates azimuth/elevation/roll together, so a rolled camera
        also levels out on the way (the named views are always level). The
        azimuth leg takes the short way round -- lerping 350 -> 10 the naive
        way would spin the long way through 180.
        """
        cam = self._renderer.camera
        self.stop_view_animation()
        cam.fov = cam.DEFAULT_FOV

        start = (cam.azimuth, cam.elevation, cam.roll)
        # Shortest signed arc, so the cube and the model turn the same way
        # the user expects rather than taking the long way round.
        d_az = ((azimuth - cam.azimuth + 180.0) % 360.0) - 180.0
        delta = (d_az, elevation - cam.elevation, -cam.roll)
        if not any(abs(d) > 1e-9 for d in delta):
            return

        anim = QVariantAnimation(self)
        anim.setStartValue(0.0)
        anim.setEndValue(1.0)
        anim.setDuration(duration_ms)
        anim.setEasingCurve(QEasingCurve.Type.InOutCubic)

        def step(t: float):
            cam.azimuth = start[0] + delta[0] * t
            cam.elevation = start[1] + delta[1] * t
            cam.roll = start[2] + delta[2] * t
            if self._measurements:
                self._refresh_measure_labels()
            self.camera_changed.emit()
            self.update()

        def done():
            # Land exactly on the requested values rather than on whatever
            # the last eased sample happened to be.
            cam.azimuth, cam.elevation, cam.roll = azimuth, elevation, 0.0
            self._view_anim = None
            if self._measurements:
                self._refresh_measure_labels()
            self.camera_changed.emit()
            self.update()

        anim.valueChanged.connect(step)
        anim.finished.connect(done)
        self._view_anim = anim
        anim.start()

    def _fit_aspect(self) -> float | None:
        """Viewport width/height for Camera.frame_bounds, or None when the
        widget has no size yet (first load, before the first resize) -- in
        which case the bounding-sphere fit is the right fallback."""
        w, h = self.width(), self.height()
        return (w / h) if (w > 0 and h > 0) else None

    def _frame_all(self, cam):
        # Prefer the bounds cached by the last frame_scene() call (always
        # available for data viewers, whose line/point-only geometry has no
        # per-vertex CPU arrays to scan); fall back to deriving bounds live
        # from mesh buffers (today's main-window behavior, still needed for
        # the very first load before frame_scene has ever been called).
        if self._last_bb_min is not None and self._last_bb_max is not None:
            cam.frame_bounds(self._last_bb_min, self._last_bb_max, self._fit_aspect())
            return
        buffers = self._renderer._buffers
        if not buffers:
            return
        all_verts = np.concatenate([
            np.concatenate([b.cpu_v0, b.cpu_v1, b.cpu_v2], axis=0)
            for b in buffers
        ], axis=0)
        bb_min = all_verts.min(axis=0)
        bb_max = all_verts.max(axis=0)
        cam.frame_bounds(bb_min, bb_max, self._fit_aspect())

    def zoom(self, direction: int):
        """Zoom by one step -- the View menu's Zoom In/Out and their
        Cmd+]/Cmd+[ shortcuts."""
        factor = 1.03 if direction < 0 else 0.97
        self.set_distance(self._renderer.camera.distance * factor)

    def set_distance(self, distance: float):
        """Put the camera `distance` from its target (the demo player's
        @zoom, and zoom() above)."""
        cam = self._renderer.camera
        cam.distance = max(Camera.MIN_DISTANCE, distance)
        # This changes apparent scale exactly as the wheel does, so
        # screen-space markers need the same rebuild. Without it the
        # keyboard shortcuts zoomed the scene and left every vertex
        # indicator at its old world size, so they grew and shrank with
        # the model instead of staying put.
        self._on_zoom_changed()
        if self._measurements:
            self._refresh_measure_labels()
        self.camera_changed.emit()
        self.update()

    #: How much of the way a drag scrolls the view per mouse move once the
    #: point nears an edge. It pans on every move while the pointer sits
    #: there, so the whole way at once raced off (2026-11-05).
    DRAG_SCROLL_FRACTION = 0.25

    def follow_moved_point(self, pt: np.ndarray):
        """Keep a point being moved on screen: by a mouse drag, a quarter
        of the way per move (DRAG_SCROLL_FRACTION); by an arrow key, the
        whole way, so a nudge never leaves the point behind."""
        held = QApplication.mouseButtons() != Qt.MouseButton.NoButton
        self.scroll_to_visible(pt, self.DRAG_SCROLL_FRACTION if held else 1.0)

    def scroll_to_visible(self, pt: np.ndarray, fraction: float = 1.0):
        """Pan the camera target the minimum amount to keep `pt` within the
        visible area (used by data-viewer dialogs to keep a newly-selected
        vertex/face on screen), or `fraction` of that amount."""
        w, h = self.width(), self.height()
        if w <= 0 or h <= 0:
            return
        cam = self._renderer.camera
        aspect = w / h
        mvp = cam.projection_matrix(aspect) @ cam.view_matrix()
        clip = mvp @ np.array([pt[0], pt[1], pt[2], 1.0], dtype=np.float32)
        if clip[3] == 0:
            return
        ndc_x = clip[0] / clip[3]
        ndc_y = clip[1] / clip[3]
        threshold = 0.85
        dx_ndc = 0.0
        dy_ndc = 0.0
        if ndc_x > threshold:
            dx_ndc = ndc_x - threshold
        elif ndc_x < -threshold:
            dx_ndc = ndc_x + threshold
        if ndc_y > threshold:
            dy_ndc = ndc_y - threshold
        elif ndc_y < -threshold:
            dy_ndc = ndc_y + threshold
        if dx_ndc == 0.0 and dy_ndc == 0.0:
            return
        view = cam.view_matrix()
        right = view[0, :3].astype(np.float32)
        up = view[1, :3].astype(np.float32)
        half_h = cam.distance * math.tan(math.radians(cam.fov / 2))
        cam.target = (cam.target
                      + (right * dx_ndc * half_h * aspect
                         + up * dy_ndc * half_h) * fraction).astype(np.float32)
        if self._measurements:
            self._refresh_measure_labels()
        self.camera_changed.emit()
        self.update()

    # ------------------------------------------------------------------
    # Mouse input
    # ------------------------------------------------------------------

    def keyPressEvent(self, event):
        """Arrow keys nudge the selected object, the way they nudge a vertex
        in an editable data viewport.

        Same step sizes and the same screen-relative axes (`_key_nudge_*`),
        so the keys mean one thing across the app: 1 unit, or 0.1 with Cmd
        and 10 with Shift. Movement is confined to the plane facing the
        camera, which is the plane the arrow keys can point within.

        It commits through `translate_committed`, the signal a gizmo drag
        emits on mouse-up, so a nudge is the same source rewrite and the
        same single undo step -- and it needs no gizmo armed, which is the
        point: nudging a part a millimetre should not require arming a
        tool and finding a handle."""
        _chain_mods = (Qt.KeyboardModifier.ControlModifier
                       | Qt.KeyboardModifier.MetaModifier)
        if (self._renderer.selected_id is not None
                and (event.modifiers() & _chain_mods) == _chain_mods):
            # Ctrl+Meta+Up/Down walks the pick's call chain: up toward the
            # caller, down toward the callee, like a debugger's stack pane.
            # It joins the Ctrl+Meta+1/2/3 family (Spin, Perspective,
            # Stereo) already used for viewport-wide modes.
            #
            # Two earlier choices were wrong because they were checked
            # against the VIEWPORT's bindings rather than the app's: Alt+
            # Up/Down moves a LINE in the code editor, and PageUp/PageDown
            # pages the caret there. Separate widgets, so neither clashed
            # technically -- but a chord should not mean two unrelated
            # things in one app, which is the same reason the nudge helpers
            # are shared rather than re-derived per viewport.
            step = {Qt.Key.Key_Up: 1, Qt.Key.Key_Down: -1}.get(event.key())
            if step is not None:
                self.selection_level_step.emit(step)
                event.accept()
                return
        if (self._renderer.selected_id is not None
                and getattr(self, "_selection_editable", True)
                and self._active_tool == 1):
            # Rotate tool armed: the arrows turn the object instead of
            # moving it. Left/Right spins about the screen-UP axis and
            # Up/Down about the screen-RIGHT one -- the axis each key is
            # not moving along, which is what makes the object appear to
            # follow the key rather than turn edge-on to it.
            angle = ROTATION_NUDGE_STEPS[_key_nudge_magnitude(event.modifiers())]
            # Left/Right spin the model the way the viewer sees it: Left
            # counter-clockwise, Right clockwise. That is the VIEW axis, the
            # one dragging cannot use, which is what makes it the natural
            # one for keys -- "turn this a quarter turn" is a screen-plane
            # operation, not a turntable one.
            roll_axis, roll_sign = _screen_roll_axis(self._renderer.camera)
            # Up/Down tip it away from and toward the viewer, about the
            # screen-right axis, sign-matched so Up always tilts the top away.
            lock = _view_locked_axis(self._renderer.camera)
            right_axis, _up_axis = _key_nudge_axes(self._renderer.camera, lock)
            cam_right = self._renderer.camera.view_matrix()[0, :3]
            pitch_sign = -1.0 if cam_right[right_axis] >= 0 else 1.0
            turn = {
                Qt.Key.Key_Left: (roll_axis, roll_sign * angle),
                Qt.Key.Key_Right: (roll_axis, -roll_sign * angle),
                Qt.Key.Key_Up: (right_axis, pitch_sign * angle),
                Qt.Key.Key_Down: (right_axis, -pitch_sign * angle),
            }.get(event.key())
            if turn is not None:
                self.rotate_committed.emit(turn[0], float(turn[1]))
                event.accept()
                return
        if (self._renderer.selected_id is not None
                and getattr(self, "_selection_editable", True)):
            magnitude = _key_nudge_magnitude(event.modifiers())
            delta = _key_nudge_delta(self._renderer.camera,
                                     _view_locked_axis(self._renderer.camera),
                                     event.key(), magnitude)
            if delta is not None:
                self.translate_committed.emit(round(float(delta[0]), 4),
                                              round(float(delta[1]), 4),
                                              round(float(delta[2]), 4))
                event.accept()
                return
        if self._forward_typing(event):
            return
        super().keyPressEvent(event)

    def _forward_typing(self, event) -> bool:
        """Text typed here goes to the code editor, which takes the focus
        (#841): after clicking the view to turn it, typing used to do
        nothing until the editor was clicked, which also moved its caret.
        Only text with no Ctrl/Cmd -- every key the view uses itself, and
        every shortcut, is either not text or carries one. The editor's own
        caret and selection are left where they were.

        The caret keys go too, so an arrow key is a way back to the editor
        -- they reach here only when there is no selection to nudge. Unlike
        text, they go even to a read-only editor: getting back to it is
        the point."""
        editor = self.typing_target() if self.typing_target else None
        text = event.text()
        if (editor is None or event.modifiers() & (Qt.KeyboardModifier.ControlModifier
                                                   | Qt.KeyboardModifier.MetaModifier)):
            return False
        if event.key() not in _CARET_KEYS and (editor.isReadOnly() or not text
                                               or not text.isprintable()):
            return False
        editor.setFocus(Qt.FocusReason.OtherFocusReason)
        QApplication.sendEvent(editor, QKeyEvent(event.type(), event.key(), event.modifiers(),
                                                 text, event.isAutoRepeat(), event.count()))
        event.accept()
        return True

    def mousePressEvent(self, event: QMouseEvent):
        pos = event.position().toPoint()
        self.stop_view_animation()   # a click always beats an in-flight swing

        # Measurement owns the plain click while its mode is on, ahead of
        # selection and orbit -- otherwise every measuring click would also
        # spin the camera.
        if (self._measure_mode is not None
                and event.button() == Qt.MouseButton.LeftButton
                and not (event.modifiers() & Qt.KeyboardModifier.ControlModifier)):
            self._do_measure_click(pos)
            return

        # Cmd+click → selection (takes priority over everything). Data-viewer
        # subclasses set selectable=False so Ctrl+drag orbits instead — they
        # have their own plain-click pick logic and no AST/original-id concept.
        if self._selectable and event.modifiers() & Qt.KeyboardModifier.ControlModifier:
            self._do_selection(pos)
            return

        # Gizmo drag start (T/R tool active, gizmo visible, axis hit)
        if (self._active_tool in _GIZMO_TOOLS
                and self._renderer.show_gizmo
                and self._renderer.selected_id is not None):
            axis = self._renderer.pick_gizmo_axis(pos.x(), pos.y(),
                                                   self.width(), self.height())
            if axis >= 0:
                self._start_gizmo_drag(pos, axis)
                return

        self._last_mouse = pos
        self._mouse_button = event.button()
        if (event.button() == Qt.MouseButton.LeftButton
                and event.modifiers() & Qt.KeyboardModifier.AltModifier):
            # The light jumps to the pointer on the press, not the first move.
            self._renderer.light_view = light_from_pointer(
                pos.x(), pos.y(), self.width(), self.height())
            self.update()

    def mouseDoubleClickEvent(self, event: QMouseEvent):
        """OpenSCAD's double-click (#881): the point of the model under the
        cursor becomes the centre of the view, which keeps its angle and
        distance. Over empty space, nothing. The main viewport only: the
        data viewers' editors give plain clicks on points their own
        meanings."""
        if (event.button() != Qt.MouseButton.LeftButton or not self._selectable
                or self._measure_mode is not None):
            super().mouseDoubleClickEvent(event)
            return
        pos = event.position()
        origin, ray_dir = self._renderer.camera_ray(pos.x(), pos.y(), self.width(), self.height())
        hit = self._renderer.ray_cast_point(origin, ray_dir)
        if hit is None:
            return
        self.stop_view_animation()
        self._renderer.camera.target = np.asarray(hit[0], dtype=np.float32)
        if self._measurements:
            self._refresh_measure_labels()
        self.camera_changed.emit()
        self.update()

    def mouseReleaseEvent(self, event: QMouseEvent):
        if self._gizmo_drag_axis >= 0:
            self._commit_gizmo_drag()
            return
        self._last_mouse = None
        self._mouse_button = None

    def mouseMoveEvent(self, event: QMouseEvent):
        pos = event.position().toPoint()

        # Feed the X-ray flashlight. gl_FragCoord is in DEVICE pixels with a
        # bottom-left origin; Qt gives logical pixels from the top-left, so
        # this scales by the device pixel ratio and flips Y. Getting either
        # wrong puts the beam somewhere other than the pointer, and on a
        # HiDPI screen it is out by exactly a factor of two -- see
        # docs/wysiwyg.md on ctx.viewport vs logical size.
        if self._renderer is not None and self._renderer.torch_on:
            dpr = self.devicePixelRatioF()
            self._renderer.torch_centre = (pos.x() * dpr,
                                           (self.height() - pos.y()) * dpr)
            self.update()

        if self._measure_mode == self.MEASURE_FEATURES and self._last_mouse is None:
            picked = self._renderer.feature_at(pos.x(), pos.y(), self.width(), self.height())
            old = self._measure_hover_feature
            same = (picked is None) == (old is None) and (
                picked is None or (picked[0].kind == old[0].kind
                                   and np.allclose(picked[0].point, old[0].point)))
            self._measure_hover_feature = picked
            if not same:
                self._rebuild_measure_overlay()
                self.update()
                f = picked[0] if picked else None
                where = (f"  {f.kind} {point_literal(f.point)}" + (f" ({f.tag})" if f.tag else "")
                         if f else "")
                self.measure_progress.emit(self._measure_prompt() + where)
        elif self._measure_mode is not None and self._last_mouse is None:
            snap = self._renderer.snap_at(pos.x(), pos.y(), self.width(), self.height())
            hover = (np.asarray(snap[0], dtype=np.float64), snap[1]) if snap else None
            changed = (hover is None) != (self._measure_hover is None)
            if not changed and hover is not None:
                changed = not np.allclose(hover[0], self._measure_hover[0])
            self._measure_hover = hover
            if changed:
                self._rebuild_measure_overlay()
                self.update()
                # Where the next click would land, to read off or copy (#1118).
                where = f"  {point_literal(hover[0])} ({hover[1]})" if hover else ""
                self.measure_progress.emit(self._measure_prompt() + where)

        # Gizmo drag update
        if self._gizmo_drag_axis >= 0:
            self._update_gizmo_drag(pos)
            return

        # Highlight which gizmo axis the cursor is over
        if (self._active_tool in _GIZMO_TOOLS
                and self._renderer.show_gizmo
                and self._renderer.selected_id is not None
                and self._last_mouse is None):   # not orbiting
            axis = self._renderer.pick_gizmo_axis(pos.x(), pos.y(),
                                                   self.width(), self.height())
            if axis != self._renderer.active_gizmo_axis:
                self._renderer.active_gizmo_axis = axis
                self.update()

        if self._last_mouse is None:
            return
        dx = pos.x() - self._last_mouse.x()
        dy = pos.y() - self._last_mouse.y()
        self._last_mouse = pos

        cam = self._renderer.camera
        if self._mouse_button == Qt.MouseButton.LeftButton:
            if event.modifiers() & Qt.KeyboardModifier.AltModifier:
                self._renderer.light_view = light_from_pointer(
                    pos.x(), pos.y(), self.width(), self.height())
                self.update()
                return
            if not self._orbit_enabled:
                return
            if event.modifiers() & Qt.KeyboardModifier.ShiftModifier:
                roll_delta = _outer_ring_roll_delta_deg(
                    pos.x(), pos.y(), dx, dy, self.width(), self.height())
                if roll_delta is not None:
                    cam.roll -= roll_delta
                else:
                    # "Orbit" mode: true trackball rotation around the
                    # camera's own current up/right axes (see
                    # Camera.orbit_free's own doc comment) -- unlike
                    # Turntable mode below, this has no elevation clamp and
                    # composes in the camera's local frame rather than a
                    # fixed world one.
                    cam.orbit_free(-dx * 0.5, -dy * 0.5)
            else:
                self._orbit_turntable(dx, dy)
        elif self._mouse_button == Qt.MouseButton.RightButton:
            self._pan_by(dx, dy)

        if self._measurements:
            self._refresh_measure_labels()
        self.camera_changed.emit()
        self.update()

    def _orbit_turntable(self, dx: float, dy: float):
        """The default (non-Shift) drag rule: azimuth follows horizontal
        travel, elevation vertical. Shared with the orientation cube so
        dragging the cube turns the model exactly as dragging the model does.

        Elevation is not clamped: dragging past a pole carries on over it
        and leaves the model upside down, as OpenSCAD's drag does (#953).
        It is kept in [-180, 180) so it cannot grow without bound."""
        cam = self._renderer.camera
        cam.azimuth -= dx * 0.5
        cam.elevation = (cam.elevation + dy * 0.5 + 180.0) % 360.0 - 180.0

    def _pan_by(self, dx: float, dy: float):
        """Slide the camera target so on-screen content follows a drag of
        (dx, dy) screen pixels. Shared by right-button drag and trackpad
        two-finger scroll — same gesture, two input devices."""
        cam = self._renderer.camera
        az = np.radians(cam.azimuth)
        el = np.radians(cam.elevation)
        right = np.array([-np.sin(az), np.cos(az), 0], dtype=np.float32)
        up_approx = np.array([
            -np.sin(el) * np.cos(az),
            -np.sin(el) * np.sin(az),
            np.cos(el),
        ], dtype=np.float32)
        scale = cam.distance * 0.001 * self._pan_speed
        cam.target -= right * dx * scale
        cam.target += up_approx * dy * scale

    def wheelEvent(self, event: QWheelEvent):
        """Mouse wheel zooms; a trackpad swipe pans; a Magic Mouse swipe
        zooms (`_swipe_zooms`). Cmd/Ctrl swaps a swipe's pan and zoom.

        A swipe is told from a wheel by its scroll phase or a TouchPad
        device, never by `pixelDelta()`: Qt fills that in for ordinary
        wheels too -- always on macOS (20 px per line), and on X11 whenever
        the driver's scroll increment exceeds 15, as libinput's hi-res
        wheels do -- so plain wheels panned. Measured on macOS: trackpad and
        Magic Mouse both arrive as 'trackpad or magic mouse', type TouchPad,
        with phases; Wayland gives swipes phases and wheels none; X11 has no
        phases but types the device. A Magic Mouse's swipe is identical to
        a trackpad's, and Qt cannot count its fingers; but only the trackpad
        also sends touch points (see `event`), which is what tells them apart.
        """
        self.stop_view_animation()
        cam = self._renderer.camera
        pixel = event.pixelDelta()
        mods = event.modifiers()
        is_trackpad = _is_swipe(event)
        if is_trackpad and pixel.isNull():
            # X11's libinput touchpad reports no pixel offset (increment 15),
            # only angleDelta at 8 units per pixel of travel.
            pixel = event.angleDelta() / 8
        if is_trackpad and event.phase() not in (Qt.ScrollPhase.ScrollMomentum,
                                                 Qt.ScrollPhase.ScrollEnd):
            # Decided while the fingers are down, then kept: the momentum
            # after a trackpad swipe outlasts its touch points.
            self._swipe_zoom_mode = _swipe_zooms(
                sys.platform == "darwin",
                time.monotonic() - self._last_trackpad_touch < _TRACKPAD_TOUCH_WINDOW)
        swipe_zooms = self._swipe_zoom_mode != bool(mods & Qt.KeyboardModifier.ControlModifier)

        if mods & Qt.KeyboardModifier.ShiftModifier:
            delta = pixel.y() if is_trackpad else event.angleDelta().y()
            if abs(delta) <= _WHEEL_DEADSPOT:
                return
            cam.fov = max(1.0, min(120.0, cam.fov * (0.99 if delta > 0 else 1.01)))
            self._on_zoom_changed()
        elif is_trackpad and not swipe_zooms:
            # Pan only slides the target; apparent scale is unchanged, so
            # no _on_zoom_changed() here -- which matters, since a trackpad
            # pan fires a great many events and rebuilding screen-space
            # markers on each would be pure waste.
            self._pan_by(_TRACKPAD_PAN_SIGN * pixel.x(), _TRACKPAD_PAN_SIGN * pixel.y())
        else:
            delta = pixel.y() if is_trackpad else event.angleDelta().y()
            if abs(delta) <= _WHEEL_DEADSPOT:
                return
            if is_trackpad:
                # A zooming swipe. A fixed small step suits continuous
                # input, where the gesture itself sets the pace.
                factor = 0.99 if delta > 0 else 1.01
            else:
                # A mouse wheel gets OpenSCAD's own curve, which a 1% fixed
                # step was ten times slower than (issue #358). angleDelta is
                # in eighths of a degree, so one standard notch is 120 and
                # lands on exactly 0.9; a high-resolution wheel reporting
                # many small deltas sums to the same zoom over the same
                # physical travel, which a fixed step per event does not.
                # Camera::zoom, src/glview/Camera.cc: distance *= pow(0.9, v / 120).
                factor = _WHEEL_ZOOM_BASE ** (abs(delta) / 120.0)
                if delta < 0:
                    factor = 1.0 / factor
            self._zoom_to_cursor(factor, event.position().toPoint())
            self._on_zoom_changed()

        if self._measurements:
            self._refresh_measure_labels()
        self.camera_changed.emit()
        self.update()

    def _on_zoom_changed(self):
        """Called after anything that changes the camera's apparent scale
        (wheel/pinch zoom, FOV). No-op here; data-viewer subclasses that
        size vertex markers in screen space override it to rebuild them.

        A hook rather than each subclass overriding wheelEvent, because
        zoom now arrives by two routes -- the wheel and a pinch gesture,
        which never touches wheelEvent -- and markers must track both."""

    def event(self, event):
        """Route macOS/Windows multi-touch gestures, which arrive as
        QNativeGestureEvent rather than through any typed handler, and note
        trackpad touch points, which only tell a trackpad swipe from a Magic
        Mouse one (wheelEvent)."""
        if isinstance(event, QNativeGestureEvent) and self._handle_native_gesture(event):
            return True
        # macOS and X11 send the context menu on the right-button PRESS, so
        # a menu would open before a right-drag could pan. Hold it until the
        # release, and drop it if the pointer moved (a pan) in between.
        t = event.type()
        if (t == QEvent.Type.ContextMenu and event.reason() == QContextMenuEvent.Reason.Mouse
                and QGuiApplication.mouseButtons() & Qt.MouseButton.RightButton):
            self._held_menu = (event.pos(), event.globalPos(), event.modifiers())
            return True
        if (t == QEvent.Type.MouseButtonRelease and event.button() == Qt.MouseButton.RightButton
                and getattr(self, "_held_menu", None)):
            pos, gpos, mods = self._held_menu
            self._held_menu = None
            done = super().event(event)
            if (event.globalPosition().toPoint() - gpos).manhattanLength() <= 3:
                QGuiApplication.sendEvent(
                    self, QContextMenuEvent(QContextMenuEvent.Reason.Mouse, pos, gpos, mods))
            return done
        if (isinstance(event, QTouchEvent)
                and event.pointingDevice().type() == QInputDevice.DeviceType.TouchPad):
            self._last_trackpad_touch = time.monotonic()
            event.accept()
            return True
        return super().event(event)

    def _handle_native_gesture(self, event: QNativeGestureEvent) -> bool:
        cam = self._renderer.camera
        gesture = event.gestureType()

        if gesture == Qt.NativeGestureType.ZoomNativeGesture:
            # value() is an incremental magnification fraction (+0.05 means
            # "grow 5%"), but _zoom_to_cursor takes a distance multiplier,
            # where smaller means closer -- hence the reciprocal, not 1-value.
            # Guard the degenerate <= -1 case rather than dividing by zero.
            value = event.value()
            if value <= -0.99:
                return True
            # mapFromGlobal(globalPosition()), NOT position(): on macOS Qt
            # fills a native gesture's local position relative to the
            # WINDOW and never remaps it for the child widget that handles
            # it, so position() is offset by the viewport's own origin
            # inside the window. Measured on a real trackpad: a pointer
            # genuinely at (287, 270) in a 642x609 viewport reported
            # position() = (718.7, 328.4) -- past the right edge, which is
            # exactly the "zooms at centre-right whatever I do" symptom.
            # globalPosition() is correct, so map that one ourselves.
            # QWheelEvent is unaffected; ordinary mouse events do get
            # remapped, which is why wheel zoom always centred correctly.
            self._zoom_to_cursor(1.0 / (1.0 + value),
                                 self.mapFromGlobal(event.globalPosition().toPoint()))
            self._on_zoom_changed()
        elif gesture == Qt.NativeGestureType.RotateNativeGesture:
            if not self._orbit_enabled:
                return True
            # Same convention as Shift+drag's outer-ring roll: the applied
            # angle is clockwise-positive on screen and subtracted, since
            # increasing cam.roll spins the *up vector* clockwise and so
            # makes the scene appear to turn the other way.
            cam.roll -= _ROTATE_GESTURE_SIGN * event.value()
        elif gesture == Qt.NativeGestureType.SmartZoomNativeGesture:
            # Two-finger double tap -- the platform gesture for "fit the
            # content", which is exactly View All. set_view_preset already
            # emits/repaints; the reframe changes distance, so markers need
            # the same rebuild a zoom gets.
            self.set_view_preset("all")
            self._on_zoom_changed()
            return True
        else:
            # Begin/End bracket the sequence above and carry no value of
            # their own; swipe/pan natives are unused. Swallow them so the
            # platform keeps delivering the rest of the sequence.
            return True

        if self._measurements:
            self._refresh_measure_labels()
        self.camera_changed.emit()
        self.update()
        return True

    def _zoom_to_cursor(self, factor: float, pos: QPoint):
        """Dolly by `factor` centered on the cursor rather than cam.target
        -- see Camera.zoom_to_point for the actual math (pure, unit-tested
        in test_renderer.py; this is just the Qt-side (w, h, camera_ray)
        plumbing)."""
        cam = self._renderer.camera
        w, h = self.width(), self.height()
        if w <= 0 or h <= 0:
            cam.distance = max(Camera.MIN_DISTANCE, cam.distance * factor)
            return
        origin, ray_dir = self._renderer.camera_ray(pos.x(), pos.y(), w, h)
        cam.zoom_to_point(origin, ray_dir, factor)

    # ------------------------------------------------------------------
    # Selection
    # ------------------------------------------------------------------

    def contextMenuEvent(self, event):
        # Only a right-click that did not pan gets here (see event()). The
        # data viewers' viewports override this with their own menus.
        self.context_menu_requested.emit(event.pos(), event.globalPos())

    def pick_id_at(self, pos: QPoint):
        """The originalID of the shape under `pos`, or None."""
        ray_origin, ray_dir = self._renderer.camera_ray(pos.x(), pos.y(), self.width(), self.height())
        return self._renderer.ray_cast(ray_origin, ray_dir)

    def _do_selection(self, pos: QPoint):
        orig_id = self.pick_id_at(pos)
        self.set_selection(orig_id)
        self.selection_changed.emit(orig_id if orig_id is not None else -1)

    # ------------------------------------------------------------------
    # Gizmo drag
    # ------------------------------------------------------------------

    _AXIS_DIRS = [
        np.array([1.0, 0.0, 0.0], dtype=np.float32),
        np.array([0.0, 1.0, 0.0], dtype=np.float32),
        np.array([0.0, 0.0, 1.0], dtype=np.float32),
    ]

    def _start_gizmo_drag(self, pos: QPoint, axis: int):
        bbox = self._renderer._selected_buffer_bbox()
        if bbox is None:
            return
        center, _ = bbox
        self._drag_gizmo_center = center.copy()
        self._drag_axis_world = self._AXIS_DIRS[axis].copy()
        self._gizmo_drag_axis = axis
        self._renderer.active_gizmo_axis = axis

        if self._active_tool == 1:
            t = self._axis_ring_hit(pos.x(), pos.y())
        else:
            t = self._axis_plane_hit(pos.x(), pos.y())
        if t is None:
            self._gizmo_drag_axis = -1
            return
        self._drag_start_1d = t

        if self._active_tool == 1:
            self._renderer.drag_rotation_axis = axis
        elif self._active_tool == 2:
            self._renderer.drag_scale_axis = axis

    def _update_gizmo_drag(self, pos: QPoint):
        # Read live, not from the press: a drag is long enough to change
        # your mind about how fine you want it partway through.
        from PySide6.QtWidgets import QApplication
        mods = QApplication.keyboardModifiers()
        magnitude = _key_nudge_magnitude(mods)

        if self._active_tool == 0:
            t = self._axis_plane_hit(pos.x(), pos.y())
            if t is None:
                return
            delta = _quantize(t - self._drag_start_1d, magnitude)
            self._renderer.drag_offset = self._drag_axis_world * delta
            self._show_delta(
                f"{'XYZ'[self._gizmo_drag_axis]}  {delta:+g}")
        elif self._active_tool in EXTRUDE_GIZMOS:
            t = self._axis_plane_hit(pos.x(), pos.y())
            if t is None:
                return
            delta = _quantize(t - self._drag_start_1d, magnitude)
            self._renderer.drag_offset = self._drag_axis_world * delta
            self._show_extrude_label(self._preview_extrusion(delta))
        elif self._active_tool == 1:
            t = self._axis_ring_hit(pos.x(), pos.y())
            if t is None:
                return
            raw = t - self._drag_start_1d
            while raw >  180: raw -= 360
            while raw < -180: raw += 360
            delta_deg = _quantize(raw, ROTATION_NUDGE_STEPS[magnitude])
            self._renderer.drag_rotation_angle = float(delta_deg)
            self._show_delta(f"{'XYZ'[self._gizmo_drag_axis]}  {delta_deg:+g}\u00b0")
        else:
            t = self._axis_plane_hit(pos.x(), pos.y())
            if t is None:
                return
            gizmo_len = self._renderer.camera.distance * GIZMO_SCALE
            raw_factor = 1.0 + (t - self._drag_start_1d) / max(gizmo_len, 1e-6)
            step = _SCALE_DRAG_STEPS[magnitude]
            factor = max(step, _quantize(raw_factor, step))
            uniform = bool(mods & Qt.KeyboardModifier.ShiftModifier)
            self._renderer.drag_scale_factor = factor
            self._renderer.drag_scale_uniform = uniform
            axis_name = "XYZ" if uniform else "XYZ"[self._gizmo_drag_axis]
            self._show_delta(f"{axis_name}  \u00d7{factor:g}")
        self.update()

    def _preview_extrusion(self, delta: float):
        """Stretch the selection along Z into the extrusion this drag would
        commit, and return that extrusion's height (None if unknown).

        A 2D shape is a thin slab from its own plane upward, so it starts at
        height 0. An extrusion already there is as tall as it is, with its
        shape at the bottom, or in the middle when it is `center=true`. The
        new one grows up from that plane, or both ways for Extrude Centered.
        Past zero there is nothing to show, so the shape is left as it is.
        """
        r = self._renderer
        zr = r.selected_z_range()
        if zr is None:
            return None
        zmin, zmax = zr
        flat = r.selected_is_2d()
        height = round((0.0 if flat else zmax - zmin) + delta, 4)
        if height <= 0 or zmax - zmin <= 0:
            r.drag_extrude = None
            return height
        plane = zmin if flat or not getattr(self, "_extrude_centered", False) else (zmin + zmax) / 2
        lo = plane - height / 2 if self._active_tool == 4 else plane
        k = height / (zmax - zmin)
        r.drag_extrude = (k, lo - k * zmin)
        return height

    def _show_extrude_label(self, height):
        """The new height, just past the arrow's tip."""
        r = self._renderer
        bbox = r._selected_buffer_bbox()
        if bbox is None or height is None:
            self._extrude_label.hide()
            return
        tip = bbox[0] + r.drag_offset + np.array([0, 0, r.camera.distance * GIZMO_SCALE])
        w, h = self.width(), self.height()
        mvp = r.camera.projection_matrix(w / max(h, 1)) @ r.camera.view_matrix()
        at = _project_to_screen(tip, mvp, w, h)
        if at is None:
            self._extrude_label.hide()
            return
        self._extrude_label.setText(f"height {height:g}" if height > 0 else "height must be > 0")
        self._extrude_label.adjustSize()
        self._extrude_label.move(int(at[0]) + 14, int(at[1]) - self._extrude_label.height() // 2)
        self._extrude_label.show()

    def _show_delta(self, text: str):
        self._delta_label.setText(text)
        self._delta_label.adjustSize()
        x = (self.width() - self._delta_label.width()) // 2
        y = self.height() - self._delta_label.height() - 24
        self._delta_label.move(x, y)
        self._delta_label.show()

    def _commit_gizmo_drag(self):
        self._delta_label.hide()
        self._renderer.active_gizmo_axis = -1

        if self._active_tool == 0:
            offset = self._renderer.drag_offset.copy()
            self._renderer.drag_offset = np.zeros(3, dtype=np.float32)
            self._gizmo_drag_axis = -1
            self.update()
            # Already quantized during the drag; round only against the
            # float32 the renderer stored it in.
            dx = round(float(offset[0]), 4)
            dy = round(float(offset[1]), 4)
            dz = round(float(offset[2]), 4)
            if abs(dx) + abs(dy) + abs(dz) > 1e-4:
                self._hold_drag(lambda r: setattr(r, "drag_offset", offset))
                self.translate_committed.emit(dx, dy, dz)
        elif self._active_tool in EXTRUDE_GIZMOS:
            dz = round(float(self._renderer.drag_offset[2]), 4)
            self._renderer.drag_offset = np.zeros(3, dtype=np.float32)
            self._renderer.drag_extrude = None
            self._extrude_label.hide()
            self._gizmo_drag_axis = -1
            self.update()
            if abs(dz) > 1e-4:
                self.extrude_committed.emit(dz, self._active_tool == 4)
        elif self._active_tool == 1:
            angle = self._renderer.drag_rotation_angle
            axis  = self._gizmo_drag_axis
            self._renderer.drag_rotation_angle = 0.0
            self._renderer.drag_rotation_axis  = -1
            self._gizmo_drag_axis = -1
            self.update()
            if angle != 0:
                self._hold_drag(lambda r: (setattr(r, "drag_rotation_axis", axis),
                                           setattr(r, "drag_rotation_angle", angle)))
                self.rotate_committed.emit(axis, float(angle))
        else:
            factor  = self._renderer.drag_scale_factor
            axis    = self._gizmo_drag_axis
            uniform = self._renderer.drag_scale_uniform
            self._renderer.drag_scale_factor  = 1.0
            self._renderer.drag_scale_axis    = -1
            self._renderer.drag_scale_uniform = False
            self._gizmo_drag_axis = -1
            self.update()
            # Half the finest step: 0.05 silently threw away every Cmd-drag,
            # which quantizes to 0.01.
            if abs(factor - 1.0) > min(_SCALE_DRAG_STEPS.values()) / 2:
                self._hold_drag(lambda r: (setattr(r, "drag_scale_axis", axis),
                                           setattr(r, "drag_scale_factor", factor),
                                           setattr(r, "drag_scale_uniform", uniform)))
                self.scale_committed.emit(axis, factor, uniform)

    def _hold_drag(self, restore):
        """Hold the released drag's preview until its render lands (#817).
        The drag state is already reset by now, so `restore` puts it back
        for `Renderer.hold_drag` to read, and it is reset again after."""
        r = self._renderer
        restore(r)
        r.hold_drag()
        r.drag_offset = np.zeros(3, dtype=np.float32)
        r.drag_rotation_angle, r.drag_rotation_axis = 0.0, -1
        r.drag_scale_factor, r.drag_scale_axis, r.drag_scale_uniform = 1.0, -1, False
        self.update()

    def _axis_ring_hit(self, px: float, py: float) -> float | None:
        """
        Intersect camera ray with the ring's plane (normal = drag axis through center).
        Returns the angle in degrees of the hit point relative to the ring's reference frame.
        """
        w, h = self.width(), self.height()
        ray_o, ray_d = self._renderer.camera_ray(px, py, w, h)

        axis   = self._drag_axis_world.astype(np.float64)
        center = self._drag_gizmo_center.astype(np.float64)
        ray_o  = ray_o.astype(np.float64)
        ray_d  = ray_d.astype(np.float64)

        denom = float(np.dot(ray_d, axis))
        if abs(denom) < 1e-8:
            return None
        t = float(np.dot(center - ray_o, axis)) / denom
        hit = ray_o + t * ray_d

        radial = hit - center
        ai = self._gizmo_drag_axis
        p1 = _RING_PERP1[ai]
        p2 = _RING_PERP2[ai]
        return float(np.degrees(np.arctan2(np.dot(radial, p2), np.dot(radial, p1))))

    def _axis_plane_hit(self, px: float, py: float) -> float | None:
        """
        Intersect camera ray with the plane that contains the drag axis
        and faces the camera. Returns the 1-D position along the axis.
        """
        w, h = self.width(), self.height()
        ray_o, ray_d = self._renderer.camera_ray(px, py, w, h)

        axis = self._drag_axis_world
        cam_dir = (self._renderer.camera.eye_position()
                   - self._renderer.camera.target).astype(np.float64)
        cam_norm = np.linalg.norm(cam_dir)
        if cam_norm < 1e-8:
            return None
        cam_dir /= cam_norm

        # Plane normal: component of camera direction perpendicular to axis
        n = cam_dir - np.dot(cam_dir, axis.astype(np.float64)) * axis.astype(np.float64)
        n_len = np.linalg.norm(n)
        if n_len < 1e-6:
            # Camera looking along axis — pick any perpendicular plane
            ref = np.array([0, 1, 0], dtype=np.float64)
            if abs(np.dot(axis, ref)) > 0.9:
                ref = np.array([1, 0, 0], dtype=np.float64)
            n = np.cross(axis.astype(np.float64), ref)
            n /= np.linalg.norm(n)
        else:
            n /= n_len

        denom = float(np.dot(ray_d.astype(np.float64), n))
        if abs(denom) < 1e-8:
            return None

        center = self._drag_gizmo_center.astype(np.float64)
        t_plane = float(np.dot(center - ray_o.astype(np.float64), n)) / denom
        hit = ray_o.astype(np.float64) + t_plane * ray_d.astype(np.float64)
        return float(np.dot(hit - center, axis.astype(np.float64)))
