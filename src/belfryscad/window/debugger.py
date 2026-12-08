"""
Debugger session (runs evaluator in a worker thread) and the debugger pane widget.
"""
import os
import threading
from pathlib import Path
from PySide6.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QSplitter,
    QTableWidget, QTableWidgetItem, QPushButton,
    QLabel, QHeaderView, QAbstractItemView, QComboBox, QCheckBox,
    QMenu, QLineEdit,
)
from PySide6.QtGui import QFont, QIcon, QKeySequence, QPalette

from belfryscad.window.ui_colors import apply_themed_icon, themed_icon
from PySide6.QtCore import Qt, QObject, Signal

# The debugger's keys, defined once: DebuggerPane labels its buttons from
# these and MainWindow binds the QShortcuts from them. They used to be two
# hand-written lists, and they disagreed -- Step to Child is Qt's CTRL,
# which macOS renders as Command, but the tooltip said Control, and Restart
# claimed Command when the binding asks for Meta. Qt names the key, so
# neither the tooltip nor the platform can be got wrong by hand.
#
# Continue is F12, not VS Code's F5: F5 is Preview, as in OpenSCAD (#884).
# F12 sits beside the F10/F11 step keys; F8, the browsers' Resume, is
# OpenSCAD's 3D Print (Send to Slicer here).
DEBUG_SHORTCUTS = {
    "continue": Qt.Key.Key_F12,
    "step_over": Qt.Key.Key_F10,
    "step_into": Qt.Key.Key_F11,
    "step_to_child": Qt.Modifier.CTRL | Qt.Key.Key_F11,
    "step_out": Qt.Modifier.SHIFT | Qt.Key.Key_F11,
    "restart": Qt.Modifier.SHIFT | Qt.Modifier.META | Qt.Key.Key_F12,
    "stop": Qt.Modifier.SHIFT | Qt.Key.Key_F12,
}


def _key_label(name: str) -> str:
    """The shortcut as this platform writes it -- U+2318F11 on macOS,
    Ctrl+F11 on Windows and Linux."""
    return QKeySequence(DEBUG_SHORTCUTS[name]).toString(
        QKeySequence.SequenceFormat.NativeText)

_ICONS_DIR = Path(__file__).parent.parent / "resources" / "icons"


def _debug_icon(name: str) -> QIcon:
    path = _ICONS_DIR / f"debug-{name}.svg"
    return themed_icon(path) if path.exists() else QIcon()


def _set_debug_icon(target, name: str) -> None:
    """Give `target` the `debug-{name}` icon, kept correct across a
    light/dark switch. Used for the continue/pause button too, whose icon
    changes at runtime -- see apply_themed_icon."""
    path = _ICONS_DIR / f"debug-{name}.svg"
    if path.exists():
        apply_themed_icon(target, path)
    else:
        target.setIcon(QIcon())


def _fmt(v) -> str:
    if v is None:
        return "undef"
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, float):
        return f"{v:g}"
    if isinstance(v, list):
        return "[" + ", ".join(_fmt(x) for x in v) + "]"
    if isinstance(v, str):
        return f'"{v}"'
    from belfryscad.window.data_viewer_common import _is_oscobject
    if _is_oscobject(v):
        inner = ", ".join(f"{k} = {_fmt(val)}" for k, val in v.items())
        return f"object({inner})"
    return str(v)


def _is_hidden(name: str) -> bool:
    return name.startswith('_') or name.startswith('$_')


def _var_category(name: str, local_names: set) -> str:
    """Return 'specials', 'constants', 'locals', or 'globals'."""
    if name.startswith('$'):
        return 'specials'
    if name.isupper() and any(c.isalpha() for c in name):
        return 'constants'
    if name in local_names:
        return 'locals'
    return 'globals'


def _filtered_vars(frame_data: dict, category: str, show_hidden: bool) -> dict:
    local_scope = frame_data.get("local_scope", {})
    outer_scope = frame_data.get("outer_scope", {})
    local_names = set(local_scope.keys())
    all_vars = {**outer_scope, **local_scope}   # local overrides outer on name collision
    result = {}
    for name, value in all_vars.items():
        if _is_hidden(name) and not show_hidden:
            continue
        if _var_category(name, local_names) == category:
            result[name] = value
    return result


def _pretty_fmt_value(value, indent: int = 0) -> str | None:
    """Format OscObject values with multi-line layout. Returns None for other types."""
    from belfryscad.window.data_viewer_common import _is_oscobject
    if _is_oscobject(value):
        if not value.data:
            return "object()"
        pad = " " * (indent + 4)
        lines = [f"{pad}{k} = {_pretty_fmt_value(v, indent + 4) or _fmt(v)}" for k, v in value.items()]
        return "object(\n" + ",\n".join(lines) + "\n" + " " * indent + ")"
    return None


def _value_to_scad(v) -> str:
    """Render a debug value as an OpenSCAD literal (for 'Print to Console')."""
    if v is None:
        return "undef"
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, (int, float)):
        return f"{v:g}"
    if isinstance(v, str):
        return f'"{v}"'
    if isinstance(v, list):
        return "[" + ", ".join(_value_to_scad(x) for x in v) + "]"
    return _fmt(v)  # OscObject -> object(...); anything else -> str()


def _pretty_assignment(name: str, value) -> str:
    """Format ``name = value;`` for pasting into a script."""
    obj_fmt = _pretty_fmt_value(value)
    if obj_fmt is not None:
        return f"{name} = {obj_fmt};"
    return f"{name} = {_value_to_scad(value)};"


def _parse_val(s: str):
    """Lossily parse a user-edited value string back to a Python value. Returns None on failure."""
    s = s.strip()
    if s == "undef":
        return None
    if s == "true":
        return True
    if s == "false":
        return False
    try:
        return float(s)
    except ValueError:
        pass
    if s.startswith('"') and s.endswith('"'):
        return s[1:-1]
    return None


def _generate_partial_render(generate_partial) -> tuple[list | None, str | None]:
    """Best-effort live render of whatever's been resolved so far, via the
    debug hook's own `generate_partial` callable (openscad_cpp_evaluator's
    Evaluator::generatePartialTree(), exposed through debug_evaluate()'s
    hook/error_break kwargs). Returns (renderable_bodies, None) on success,
    (None, error_message) if a generate step raises. Empty/partial child
    lists are already handled gracefully by every generate function, so a
    real failure here is more likely a genuine script problem surfacing
    earlier than usual (via a live preview) than a false positive from mere
    incompleteness — either way, it must not abort the debug session.

    `generate_partial` reads the C++ evaluator's own in-progress tree stack
    directly (flattened across every nesting level, so a deeply-nested
    top-level statement's already-resolved leaves show up even before the
    whole statement finishes) — no bookkeeping needed on this side."""
    if generate_partial is None:
        return None, None
    from openscad_cpp_evaluator import bodies_from_dicts
    try:
        return bodies_from_dicts(generate_partial()), None
    except Exception as e:
        return None, str(e)


class DebugSession(QObject):
    """Runs the evaluator in a daemon worker thread, pausing at breakpoints."""

    # All emitted from the worker thread — PySide6 queues these to the main thread.
    # paused/error_break's trailing (partial_bodies, partial_error) come from
    # _generate_partial_render() via the debug hook's own `generate_partial`
    # callable (openscad_cpp_evaluator's Evaluator::generatePartialTree()),
    # called just before each emit — a live, best-effort render of whatever's
    # been resolved so far. partial_bodies is None (not []) when generation
    # itself failed; partial_error then carries the message.
    paused = Signal(str, int, object, object, object, object)       # origin, line, all_frame_locals (list, innermost first), call_stack, partial_bodies, partial_error
    error_break = Signal(str, int, str, object, object, object, object)  # origin, line, error header, all_frame_locals, call_stack, partial_bodies, partial_error
    finished = Signal(object, object)          # bodies, id_to_node
    errored = Signal(str)
    logged = Signal(str)
    logged_value = Signal(str, object)  # (name, value) for viewer-aware console logging

    def __init__(self, parent=None, manifold_cache=None):
        super().__init__(parent)
        self._manifold_cache = manifold_cache  # shared ManifoldCache -- passed through to the Evaluator() built in _run()
        self._pause_event = threading.Event()
        self._resume_command = "continue"
        self._pending_mods: dict = {}
        self._breakpoints: dict[str, set[int]] = {}
        # Step state (at most one active, cleared on each pause)
        self._break_on_first: bool = False
        self._step_cmd: str | None = None  # "into", "over", "out", "to_child"
        self._step_line: int = 0            # line at pause (for into/over: pause when line changes)
        self._step_depth: int = 0           # depth at pause (over: same depth; out: less than)
        self._step_origin: str = ""         # file at pause (over: same file; into: detect file change)
        self._step_to_child_targets: set = set()  # (origin, line) pairs from get_children_positions() at the paused call site
        self._stopped: bool = False
        self._pause_requested: bool = False
        self._thread: threading.Thread | None = None
        # See setFastContinueBreakpoints's own doc comment
        # (openscad_cpp_evaluator's evaluator.hpp) for hook-skippable mode:
        # a plain Continue with no step pending can skip checkDebug()'s own
        # Python round-trip entirely for a line with no breakpoint, not
        # just decide VM eligibility. Since evaluate() runs as one single
        # blocking call with the GIL released for its duration, there's no
        # live Evaluator handle pause()/set_breakpoints() (main thread)
        # could otherwise interrupt directly -- this flag is that
        # interrupt, created fresh each start() and handed to the
        # Evaluator constructor.
        self._fast_continue_signal = None

    def start(self, source_path: str, breakpoints: dict[str, set[int]], viewport_params: dict | None = None,
              current_file: str | None = None, cleanup_path: str | None = None):
        # cleanup_path: a temp .scad written for an unsaved buffer -- the C++
        # evaluator reads it throughout this async session, so _run unlinks
        # it only once evaluation ends.
        self._cleanup_path = cleanup_path
        self._current_file = os.path.realpath(current_file) if current_file else None
        self._breakpoints = dict(breakpoints)
        self._break_on_first = True
        self._step_cmd = None
        self._step_line = 0
        self._step_depth = 0
        self._step_origin = ""
        self._step_to_child_targets = set()
        self._stopped = False
        self._pause_requested = False
        self._pending_mods = {}
        from openscad_cpp_evaluator import FastContinueSignal
        self._fast_continue_signal = FastContinueSignal()
        self._thread = threading.Thread(
            target=self._run, args=(source_path, viewport_params or {}), daemon=True
        )
        self._thread.start()

    def _make_hook(self):
        _resolve_cache: dict[str, str] = {}
        _realpath = os.path.realpath
        _current = self._current_file or ""
        def _resolve(origin):
            if not origin:
                return _current
            cached = _resolve_cache.get(origin)
            if cached is not None:
                return cached
            resolved = _realpath(origin)
            _resolve_cache[origin] = resolved
            return resolved

        def _apply_fast_continue(set_fast_continue):
            # Tells the evaluator whether it's safe to speed up function
            # calls with the bytecode VM until the next debug-hook call --
            # see openscad_cpp_evaluator's Evaluator::setFastContinueBreakpoints
            # doc comment for the exact contract. Only safe when NONE of
            # the reasons every checkDebug() checkpoint might be needed
            # apply right now: no pause requested (a paused-by-request stop
            # needs to happen at the very next checkpoint, wherever that
            # is), the session's own initial break-on-first stop already
            # consumed, and -- for step commands specifically -- only
            # "over"/"out" are safe, not "into"/"to_child".
            #
            # "over"'s and "out"'s own step_hit conditions (below) NEVER
            # examine anything deeper than self._step_depth: "over" only
            # cares once execution returns to depth <= step_depth on a
            # different line, "out" only cares once depth < step_depth.
            # Whatever happens INSIDE the stepped-over/out-of call is
            # something we've already decided never to pause on for step
            # purposes -- exactly like a plain Continue, a function down
            # there that doesn't contain a currently-set breakpoint is
            # safe to run compiled (chunkEligibleNow, the C++ side, still
            # forces the interpreter for any function that DOES contain
            # one, so a breakpoint reached mid-step is never missed).
            # "into" and "to_child" both genuinely need the very next
            # statement-level checkpoint wherever it lands -- including
            # one level deeper, inside a call the stepped statement makes
            # -- so they still force the interpreter everywhere, unchanged.
            #
            # Called from every hook() exit point, not just once at
            # start(), because all of these can change on every single
            # call (a step command starting/finishing, pause() called from
            # the GUI thread) -- see set_breakpoints's own doc comment for
            # why breakpoint EDITS specifically don't need their own
            # separate call here: this reads self._breakpoints fresh every
            # time anyway.
            #
            # hook_skippable (2nd arg): true only for a plain Continue with
            # no step pending at all -- checkDebug() itself may then skip
            # calling into Python entirely for a line with no breakpoint,
            # not just decide VM eligibility (see setFastContinueBreakpoints's
            # own doc comment). "over"/"out" still pass a real breakpoints
            # set (their own step_hit logic above is unaffected -- see the
            # comment above this method), but keep hook_skippable=False:
            # both need every statement to actually reach the hook so their
            # own line/depth comparison can run, which a compile-time
            # breakpoint-location check can't decide in advance the way a
            # missing breakpoint can.
            if set_fast_continue is None:
                return
            stepping_needs_full_interpreter = self._step_cmd in ("into", "to_child")
            if stepping_needs_full_interpreter or self._break_on_first or self._pause_requested:
                set_fast_continue(None, False)
            else:
                # A step over ends at its own depth or shallower, a step out
                # only shallower: the evaluator skips calling this hook for
                # a deeper stop with no breakpoint, so stepping over a call
                # into a long loop does not come back here once per pass.
                step_depth = {"over": self._step_depth, "out": self._step_depth - 1}.get(self._step_cmd)
                set_fast_continue(self._breakpoints, self._step_cmd is None, step_depth)

        def hook(line: int, depth: int, *, forced: bool = False, expr_level: bool = False, expr_depth: int = 0,
                 origin: str | None = None, get_frames=None, generate_partial=None,
                 get_children_positions=None, set_fast_continue=None) -> tuple[str, dict]:
            if self._stopped:
                return ("stop", {})

            resolved_origin = _resolve(origin)
            pause_now = self._pause_requested
            if pause_now:
                self._pause_requested = False

            step = self._step_cmd
            step_hit = False
            if step == "over":
                step_hit = (
                    depth <= self._step_depth
                    and resolved_origin == self._step_origin
                    and line != self._step_line
                    and not expr_level
                )
            elif step == "into":
                step_hit = (
                    (line != self._step_line or resolved_origin != self._step_origin)
                    and not expr_level
                )
            elif step == "out":
                step_hit = depth < self._step_depth and not expr_level
            elif step == "to_child":
                # Pause the first time control reaches one of the paused
                # call's own children (wherever children()/children(N)
                # forwards to them) — or, if the module never calls
                # children() at all, fall back to the same "call returned"
                # safety net step_out uses, so this can never hang.
                step_hit = not expr_level and (
                    (resolved_origin, line) in self._step_to_child_targets
                    or depth < self._step_depth
                )

            should_pause = (
                forced
                or pause_now
                or (self._break_on_first and not expr_level and resolved_origin == _current)
                or (line in self._breakpoints.get(resolved_origin, set()) and not expr_level)
                or step_hit
            )

            if not should_pause:
                _apply_fast_continue(set_fast_continue)
                return ("continue", {})

            # Clear all step state before pausing
            self._break_on_first = False
            self._step_cmd = None

            (locals_dict, all_frame_locals), call_stack = get_frames()
            display_stack = [("toplevel", "<toplevel>", None)] + list(call_stack)
            partial_bodies, partial_error = _generate_partial_render(generate_partial)
            # Clear *before* emitting: paused's queued delivery can run
            # resume() -> _pause_event.set() on the main thread the instant
            # emit() returns (it only enqueues; it doesn't block), racing
            # this thread's own next statement. Clearing after emit() risks
            # wiping out a set() that already landed, permanently losing the
            # wakeup and hanging in wait() below -- clearing first guarantees
            # any subsequent set() (whenever it actually happens) sticks.
            self._pause_event.clear()
            self.paused.emit(origin or "", line, list(all_frame_locals), display_stack,
                              partial_bodies, partial_error)
            self._pause_event.wait()

            if self._stopped:
                return ("stop", {})

            cmd = self._resume_command
            mods = dict(self._pending_mods)
            self._pending_mods.clear()

            if cmd in ("step_into", "step_over", "step_out"):
                self._step_cmd = cmd.split("_")[1]
                self._step_line = line
                self._step_depth = depth
                self._step_origin = resolved_origin
            elif cmd == "step_to_child":
                self._step_cmd = "to_child"
                self._step_line = line
                self._step_depth = depth
                self._step_origin = resolved_origin
                self._step_to_child_targets = set(
                    (get_children_positions() if get_children_positions else None) or []
                )

            _apply_fast_continue(set_fast_continue)
            return ("continue", mods)
        return hook

    def _error_break(self, line: int, msg: str, all_frame_locals: list, call_stack: list, origin: str | None = None,
                     generate_partial=None):
        """Called by the evaluator on any runtime error in debug mode.
        Pauses so the user can inspect state; returns when the user resumes.
        The EvalError is raised by the evaluator after this returns.
        """
        if self._stopped:
            return
        display_stack = [("toplevel", "<toplevel>", None)] + list(call_stack)
        partial_bodies, partial_error = _generate_partial_render(generate_partial)
        # See the matching comment in hook() above: clear before emitting,
        # not after, or a resume() that lands right after emit() returns can
        # be silently wiped out by this clear() and hang wait() forever.
        self._pause_event.clear()
        self.error_break.emit(origin or "", line, msg, list(all_frame_locals), display_stack,
                               partial_bodies, partial_error)
        self._pause_event.wait()

    def _on_function_return(self, name: str, value, depth: int):
        step = self._step_cmd
        display_name = f"{name}() return value"
        if step == "out" and depth == self._step_depth:
            self.logged_value.emit(display_name, value)
        elif step == "over" and depth == self._step_depth + 1:
            self.logged_value.emit(display_name, value)

    def _run(self, source_path: str, viewport_params: dict):
        from openscad_cpp_evaluator import Evaluator, EvalError
        from belfryscad.engine.renderer import FLAT_PREVIEW_HEIGHT
        from belfryscad.export_name import seed_params
        ev = Evaluator(echo_fn=self.logged.emit, debug_hook=self._make_hook(), error_break_fn=self._error_break,
                      return_hook=self._on_function_return, manifold_cache=self._manifold_cache,
                      fast_continue_signal=self._fast_continue_signal,
                      flat_preview_height=FLAT_PREVIEW_HEIGHT)
        try:
            # Same seed as a normal render, so stepping through a script
            # sees the same $export_name it would see when rendered.
            bodies, id_to_node = ev.evaluate(source_path, seed_params(viewport_params, source_path))
            self._remove_cleanup_path()
            if not self._stopped:
                self.finished.emit(bodies, id_to_node)
        except EvalError as e:
            self._remove_cleanup_path()
            if not self._stopped:
                self.errored.emit(str(e))
        except Exception as e:
            import traceback
            self._remove_cleanup_path()
            if not self._stopped:
                self.errored.emit(f"{e}\n{traceback.format_exc()}")
        finally:
            self._remove_cleanup_path()     # anything else that ends the run

    def _remove_cleanup_path(self):
        """Delete the temp .scad written for an unsaved buffer, once.

        Called BEFORE `finished`/`errored` is emitted, not in a `finally`
        after it: the session is over as far as a listener is concerned the
        moment that signal arrives, and a listener on another thread could
        look for the file before this thread got round to deleting it -- which
        is how test_cleanup_path_removed_after_session_ends failed now and
        then on CI."""
        if getattr(self, "_cleanup_path", None):
            try:
                os.unlink(self._cleanup_path)
            except OSError:
                pass
            self._cleanup_path = None

    def pause(self):
        """Request the evaluator to pause at the next debug hook call."""
        self._pause_requested = True
        # In hook-skippable mode (a plain Continue with no step pending,
        # see _apply_fast_continue's own doc comment), checkDebug() may be
        # skipping the Python round-trip entirely for most checkpoints --
        # without this, a request landing mid-render could go unnoticed
        # until whatever's running finishes on its own. request() forces
        # the very next checkDebug() call through regardless of whether it
        # hits a breakpoint, where pause_now (above) is then seen normally.
        if self._fast_continue_signal is not None:
            self._fast_continue_signal.request()

    def set_breakpoints(self, breakpoints: dict[str, set[int]]):
        """Update the breakpoint set for a running/paused session — called
        whenever a breakpoint is toggled in any editor tab while debugging,
        so newly-added breakpoints take effect immediately rather than only
        on the next Restart. Read by the hook (worker thread); reassigning
        the dict wholesale (rather than mutating it) makes the update
        atomic enough under the GIL without needing a lock.

        Doesn't need to push anything to the evaluator's own fast-continue
        BREAKPOINTS state itself: hook()'s own _apply_fast_continue reads
        self._breakpoints fresh on every single call (the next checkDebug()
        checkpoint, wherever that lands), so an edit made here is picked up
        at the same granularity breakpoint checking itself already has --
        no extra plumbing, no risk of it going stale. It DOES need to
        force a checkpoint to actually happen soon, though: in
        hook-skippable mode checkDebug() may be skipping the Python
        round-trip entirely (see pause()'s own comment, just above, for
        why -- same reasoning applies here), so a newly-added breakpoint
        could otherwise go unnoticed until some OTHER checkpoint happens to
        reach Python on its own."""
        self._breakpoints = dict(breakpoints)
        if self._fast_continue_signal is not None:
            self._fast_continue_signal.request()

    def resume(self, command: str = "continue", mods: dict | None = None):
        self._resume_command = command
        self._pending_mods = dict(mods) if mods else {}
        if command == "stop":
            self._stopped = True
        self._pause_event.set()

    def stop(self):
        self._stopped = True
        # See pause()'s own comment -- _stopped is only ever checked at the
        # top of hook(), which hook-skippable mode may not reach again for
        # a while otherwise.
        if self._fast_continue_signal is not None:
            self._fast_continue_signal.request()
        self._pause_event.set()

    def is_running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()


class DebuggerPane(QWidget):
    """Pane showing call stack, local variables, and step controls."""

    continue_requested = Signal()
    pause_requested = Signal()
    step_into_requested = Signal()
    step_over_requested = Signal()
    step_to_child_requested = Signal()
    step_out_requested = Signal()
    restart_requested = Signal()
    stop_requested = Signal()
    print_to_console = Signal(str)
    print_value_to_console = Signal(str, object)  # (name, value) for viewer-aware console logging
    frame_selected = Signal(str, int)  # file_path, line

    def __init__(self, parent=None):
        super().__init__(parent)
        self._original_locals: dict[str, str] = {}
        self._all_frame_locals: list[dict] = []
        self._stack_positions: list[tuple[str, int]] = []  # (file_path, line) per row
        self._innermost_row: int = 0  # row index of the innermost (current) frame
        self._is_running: bool = False
        self._setup_ui()
        self.setMinimumWidth(180)

    def _setup_ui(self):
        layout = QVBoxLayout(self)
        layout.setContentsMargins(4, 4, 4, 4)
        layout.setSpacing(4)

        self._btn_continue = QPushButton()
        _set_debug_icon(self._btn_continue, "continue")
        self._btn_continue.setToolTip(f"Continue / Pause ({_key_label('continue')})")
        self._btn_continue.setFixedSize(28, 28)
        self._btn_step_over = QPushButton()
        _set_debug_icon(self._btn_step_over, "step-over")
        self._btn_step_over.setToolTip(f"Step Over ({_key_label('step_over')})")
        self._btn_step_over.setFixedSize(28, 28)
        self._btn_step_into = QPushButton()
        _set_debug_icon(self._btn_step_into, "step-into")
        self._btn_step_into.setToolTip(f"Step Into Call ({_key_label('step_into')})")
        self._btn_step_into.setFixedSize(28, 28)
        self._btn_step_to_child = QPushButton()
        _set_debug_icon(self._btn_step_to_child, "step-to-child")
        self._btn_step_to_child.setToolTip(f"Step to Child ({_key_label('step_to_child')})")
        self._btn_step_to_child.setFixedSize(28, 28)
        self._btn_step_out = QPushButton()
        _set_debug_icon(self._btn_step_out, "step-out")
        self._btn_step_out.setToolTip(f"Step Out ({_key_label('step_out')})")
        self._btn_step_out.setFixedSize(28, 28)
        self._btn_restart = QPushButton()
        _set_debug_icon(self._btn_restart, "restart")
        self._btn_restart.setToolTip(f"Restart ({_key_label('restart')})")
        self._btn_restart.setFixedSize(28, 28)
        self._btn_stop = QPushButton()
        _set_debug_icon(self._btn_stop, "stop")
        self._btn_stop.setToolTip(f"Stop ({_key_label('stop')})")
        self._btn_stop.setFixedSize(28, 28)

        for btn in (self._btn_continue, self._btn_step_over, self._btn_step_into,
                    self._btn_step_to_child, self._btn_step_out, self._btn_restart, self._btn_stop):
            btn.setFlat(True)
            btn.setEnabled(btn is self._btn_restart)

        self._splitter = QSplitter(Qt.Orientation.Horizontal)
        splitter = self._splitter

        mono = QFont("Menlo", 10)

        stack_widget = QWidget()
        sv = QVBoxLayout(stack_widget)
        sv.setContentsMargins(0, 0, 0, 0)
        sv.setSpacing(2)
        stack_header = QHBoxLayout()
        stack_header.addWidget(QLabel("Call Stack"))
        stack_header.addStretch()
        for btn in (self._btn_continue, self._btn_step_over, self._btn_step_into,
                    self._btn_step_to_child, self._btn_step_out, self._btn_restart, self._btn_stop):
            stack_header.addWidget(btn)
        sv.addLayout(stack_header)
        self._stack_list = QTableWidget(0, 3)
        self._stack_list.setFont(mono)
        self._stack_list.setHorizontalHeaderLabels(["Name", "File", "Line"])
        from belfryscad.window.data_viewer_common import _style_table_headers
        _style_table_headers(self._stack_list)
        stack_header_view = self._stack_list.horizontalHeader()
        stack_header_view.setSectionResizeMode(0, QHeaderView.ResizeMode.Interactive)
        stack_header_view.resizeSection(0, 120)
        stack_header_view.setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        stack_header_view.setSectionResizeMode(2, QHeaderView.ResizeMode.Interactive)
        stack_header_view.resizeSection(2, 50)
        self._stack_list.verticalHeader().setVisible(False)
        self._stack_list.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self._stack_list.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        # Keep active highlight color even when the list loses keyboard focus.
        pal = self._stack_list.palette()
        pal.setColor(QPalette.ColorGroup.Inactive,
                     QPalette.ColorRole.Highlight,
                     pal.color(QPalette.ColorGroup.Active, QPalette.ColorRole.Highlight))
        pal.setColor(QPalette.ColorGroup.Inactive,
                     QPalette.ColorRole.HighlightedText,
                     pal.color(QPalette.ColorGroup.Active, QPalette.ColorRole.HighlightedText))
        self._stack_list.setPalette(pal)
        sv.addWidget(self._stack_list)
        splitter.addWidget(stack_widget)

        vars_widget = QWidget()
        vv = QVBoxLayout(vars_widget)
        vv.setContentsMargins(0, 0, 0, 0)
        vv.setSpacing(0)
        vars_header = QHBoxLayout()
        vars_header.setContentsMargins(0, 0, 0, 0)
        self._filter_combo = QComboBox()
        self._filter_combo.addItem("Local",    "locals")
        self._filter_combo.addItem("Global",   "globals")
        self._filter_combo.addItem("$special", "specials")
        self._filter_combo.addItem("CONST",    "constants")
        self._filter_combo.setCurrentIndex(0)
        vars_header.addWidget(self._filter_combo)
        vars_header.addSpacing(10)
        self._var_search = QLineEdit()
        self._var_search.setPlaceholderText("Search…")
        self._var_search.setClearButtonEnabled(True)
        vars_header.addWidget(self._var_search, 1)
        vars_header.addSpacing(10)
        self._hidden_check = QCheckBox("Hiddens")
        self._hidden_check.setToolTip("Show variables starting with _ or $_")
        vars_header.addWidget(self._hidden_check)
        vv.addLayout(vars_header)
        self._vars_table = QTableWidget(0, 2)
        self._vars_table.setFont(mono)
        self._vars_table.setHorizontalHeaderLabels(["Name", "Value"])
        from belfryscad.window.data_viewer_common import _style_table_headers
        _style_table_headers(self._vars_table)
        self._vars_table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
        self._vars_table.horizontalHeader().setStretchLastSection(True)
        self._vars_table.horizontalHeader().resizeSection(0, 78)
        self._vars_table.verticalHeader().setVisible(False)
        self._vars_table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self._vars_table.setEditTriggers(QAbstractItemView.EditTrigger.DoubleClicked)
        self._vars_table.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self._vars_table.customContextMenuRequested.connect(self._on_vars_context_menu)
        vv.addWidget(self._vars_table)
        splitter.addWidget(vars_widget)

        layout.addWidget(splitter)

        self._status = QLabel("Not debugging")
        layout.addWidget(self._status)

        self._partial_warn_label = QLabel("")
        self._partial_warn_label.setStyleSheet("QLabel { color: #d08a00; }")
        self._partial_warn_label.hide()
        layout.addWidget(self._partial_warn_label)

        self._btn_continue.clicked.connect(self._on_continue_pause_clicked)
        self._btn_step_into.clicked.connect(self.step_into_requested)
        self._btn_step_over.clicked.connect(self.step_over_requested)
        self._btn_step_to_child.clicked.connect(self.step_to_child_requested)
        self._btn_step_out.clicked.connect(self.step_out_requested)
        self._btn_restart.clicked.connect(self.restart_requested)
        self._btn_stop.clicked.connect(self.stop_requested)
        self._stack_list.currentCellChanged.connect(lambda row, col, prow, pcol: self._on_frame_selected(row))
        self._filter_combo.currentIndexChanged.connect(self._on_filter_changed)
        self._hidden_check.toggled.connect(self._on_filter_changed)
        self._var_search.textChanged.connect(self._apply_search_filter)

    def set_splitter_orientation(self, orientation: Qt.Orientation):
        self._splitter.setOrientation(orientation)

    def _on_continue_pause_clicked(self):
        if self._is_running:
            self.pause_requested.emit()
        else:
            self.continue_requested.emit()

    def get_modifications(self) -> dict:
        """Return variable values the user edited in the innermost-frame vars table."""
        mods = {}
        for row in range(self._vars_table.rowCount()):
            name_item = self._vars_table.item(row, 0)
            val_item = self._vars_table.item(row, 1)
            if name_item and val_item:
                if not (val_item.flags() & Qt.ItemFlag.ItemIsEditable):
                    continue  # parent-frame rows are read-only; skip
                name = name_item.text()
                new_str = val_item.text()
                if new_str != self._original_locals.get(name, ""):
                    parsed = _parse_val(new_str)
                    if parsed is not None:
                        mods[name] = parsed
        return mods

    def _set_stack_row(self, row: int, name: str, file_str: str, line_str: str):
        for col, text in enumerate((name, file_str, line_str)):
            item = QTableWidgetItem(text)
            item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsEditable)
            if col == 2:  # Line
                item.setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
            self._stack_list.setItem(row, col, item)

    def _populate_stack(self, call_stack: list, pause_origin: str = "", pause_line: int = 0,
                        main_file: str = "", parse_path: str = ""):
        self._stack_list.blockSignals(True)
        self._stack_list.setRowCount(0)
        self._stack_positions.clear()
        main_file_name = os.path.basename(main_file) if main_file else ''
        _parse_real = os.path.realpath(parse_path) if parse_path else None

        def _remap(o: str) -> str:
            # MainWindow always parses the debugged tab's own live buffer
            # from an ephemeral temp file (see _start_debug), so an origin
            # equal to *that* temp path really means "the tab being
            # debugged" -- remap it back to main_file (that tab's real,
            # already-open file_path) so navigation (_stack_positions ->
            # frame_selected -> _find_or_open_tab) lands on the real,
            # already-open tab instead of trying to open a temp file that
            # vanishes the moment the session ends, and so the File column
            # shows a real filename instead of a random temp one.
            if o and _parse_real and os.path.realpath(o) == _parse_real:
                return main_file
            return o

        pause_origin = _remap(pause_origin)
        # call_stack is [toplevel, outermost, ..., innermost].
        # Navigation: each entry shows where it calls the next;
        # the innermost (last) entry shows the current pause point.
        # A blank origin means "the main file" (position.origin is None for
        # top-level nodes there) — fall back to main_file/main_file_name so
        # the File column and click-navigation both still resolve correctly
        # when debugging a saved file, rather than showing/going nowhere.
        non_toplevel = [e for e in call_stack if e[0] != "toplevel"]
        for i, entry in enumerate(call_stack):
            row = self._stack_list.rowCount()
            self._stack_list.insertRow(row)
            if entry[0] == "toplevel":
                if non_toplevel:
                    cp = non_toplevel[0][2]  # call_pos of first callee
                    cp_origin = _remap(getattr(cp, 'origin', '') or '')
                    cp_line = int(getattr(cp, 'line', 0)) if cp else 0
                else:
                    cp_origin = pause_origin
                    cp_line = pause_line
                self._stack_positions.append((cp_origin or main_file, cp_line))
                file_str = os.path.basename(cp_origin) if cp_origin else main_file_name
                self._set_stack_row(row, "<toplevel>", file_str, str(cp_line) if cp_line else '')
            else:
                name = entry[1]
                decl_pos = entry[3] if len(entry) > 3 else None
                decl_line = str(getattr(decl_pos, 'line', '?')) if decl_pos is not None else '?'
                decl_origin = _remap(getattr(decl_pos, 'origin', '') if decl_pos is not None else '')
                file_str = os.path.basename(decl_origin) if decl_origin else main_file_name
                self._set_stack_row(row, f"{name}()", file_str, decl_line)
                # Find the next non-toplevel entry after this one
                next_idx = i + 1
                next_entry = call_stack[next_idx] if next_idx < len(call_stack) and call_stack[next_idx][0] != "toplevel" else None
                if next_entry is not None:
                    cp = next_entry[2]  # call_pos of callee
                    cp_origin = _remap(getattr(cp, 'origin', '') or '')
                    self._stack_positions.append((
                        cp_origin or main_file,
                        int(getattr(cp, 'line', 0)) if cp else 0))
                else:
                    self._stack_positions.append((pause_origin or main_file, pause_line))
        if self._stack_list.rowCount() > 0:
            row = min(self._innermost_row, self._stack_list.rowCount() - 1)
            self._stack_list.setCurrentCell(row, 0)
        self._stack_list.blockSignals(False)

    def _populate_vars(self, frame_data: dict, is_innermost: bool = False):
        category = self._filter_combo.currentData()
        show_hidden = self._hidden_check.isChecked()
        data = _filtered_vars(frame_data, category, show_hidden) if isinstance(frame_data, dict) else {}
        dyn_names = frame_data.get("dyn_names", set()) if isinstance(frame_data, dict) else set()
        self._vars_table.setRowCount(0)
        for name in sorted(data):
            row = self._vars_table.rowCount()
            self._vars_table.insertRow(row)
            name_item = QTableWidgetItem(name)
            name_item.setFlags(name_item.flags() & ~Qt.ItemFlag.ItemIsEditable)
            self._vars_table.setItem(row, 0, name_item)
            val_item = QTableWidgetItem(_fmt(data[name]))
            if not (is_innermost and category == "locals" and name in dyn_names):
                val_item.setFlags(val_item.flags() & ~Qt.ItemFlag.ItemIsEditable)
            self._vars_table.setItem(row, 1, val_item)
        self._apply_search_filter()

    def _apply_search_filter(self, _=None):
        text = self._var_search.text().strip().lower()
        for row in range(self._vars_table.rowCount()):
            name_item = self._vars_table.item(row, 0)
            match = not text or (name_item is not None and text in name_item.text().lower())
            self._vars_table.setRowHidden(row, not match)

    def _on_frame_selected(self, row: int):
        if row < 0 or row >= len(self._all_frame_locals):
            return
        self._populate_vars(self._all_frame_locals[row], is_innermost=(row == self._innermost_row))
        if row < len(self._stack_positions):
            fp, ln = self._stack_positions[row]
            if fp and ln:
                self.frame_selected.emit(fp, ln)

    def _on_filter_changed(self, _=None):
        row = self._stack_list.currentRow()
        if row < 0:
            row = 0
        if row < len(self._all_frame_locals):
            self._populate_vars(self._all_frame_locals[row], is_innermost=(row == self._innermost_row))

    def _on_vars_context_menu(self, pos):
        item = self._vars_table.itemAt(pos)
        if item is None:
            return
        row = item.row()
        name_item = self._vars_table.item(row, 0)
        if name_item is None:
            return
        name = name_item.text()
        frame_row = self._stack_list.currentRow()
        if frame_row < 0 or frame_row >= len(self._all_frame_locals):
            return
        frame = self._all_frame_locals[frame_row]
        all_vars = {**frame.get("outer_scope", {}), **frame.get("local_scope", {})}
        if name not in all_vars:
            return
        value = all_vars[name]
        menu = QMenu(self)
        menu.addAction("Print to Console",
                       lambda: self.print_value_to_console.emit(name, value))
        from belfryscad.window.data_viewers import build_viewer_menu
        build_viewer_menu(menu, name, value, self)
        menu.exec(self._vars_table.viewport().mapToGlobal(pos))

    def _set_partial_warning(self, msg: str | None):
        if msg:
            self._partial_warn_label.setText(f"⚠ live view stale: {msg}")
            self._partial_warn_label.show()
        else:
            self._partial_warn_label.hide()

    def set_paused(self, line: int, all_frame_locals: list, call_stack: list, origin: str = "",
                   partial_error: str | None = None, main_file: str = "", parse_path: str = ""):
        self._set_continue_mode()
        self._set_partial_warning(partial_error)
        self._status.setText(f"Paused at line {line}")
        # Reorder to match display: [toplevel, outermost, ..., innermost]
        if len(all_frame_locals) > 1:
            self._all_frame_locals = list(reversed(all_frame_locals))
            self._innermost_row = len(self._all_frame_locals) - 1
        else:
            self._all_frame_locals = list(all_frame_locals)
            self._innermost_row = 0
        innermost = all_frame_locals[0] if all_frame_locals else {}
        dyn_names = innermost.get("dyn_names", set())
        self._original_locals = {k: _fmt(v) for k, v in innermost.get("local_scope", {}).items()
                                  if k in dyn_names}
        self._populate_stack(call_stack, pause_origin=origin, pause_line=line, main_file=main_file,
                             parse_path=parse_path)
        self._populate_vars(self._all_frame_locals[self._innermost_row], is_innermost=True)
        for btn in (self._btn_continue, self._btn_step_into, self._btn_step_over,
                    self._btn_step_to_child, self._btn_step_out, self._btn_restart, self._btn_stop):
            btn.setEnabled(True)

    def set_error_break(self, line: int, msg: str, all_frame_locals: list, call_stack: list, origin: str = "",
                        partial_error: str | None = None, main_file: str = "", parse_path: str = ""):
        self._set_continue_mode()
        self._set_partial_warning(partial_error)
        display = msg.removeprefix("ERROR: ")
        if len(display) > 80:
            display = display[:77] + "…"
        self._status.setText(f"Line {line}: {display}")
        if len(all_frame_locals) > 1:
            self._all_frame_locals = list(reversed(all_frame_locals))
            self._innermost_row = len(self._all_frame_locals) - 1
        else:
            self._all_frame_locals = list(all_frame_locals)
            self._innermost_row = 0
        self._original_locals = {}
        self._populate_stack(call_stack, pause_origin=origin, pause_line=line, main_file=main_file,
                             parse_path=parse_path)
        self._populate_vars(self._all_frame_locals[self._innermost_row])
        self._btn_continue.setEnabled(True)
        self._btn_step_into.setEnabled(False)
        self._btn_step_over.setEnabled(False)
        self._btn_step_to_child.setEnabled(False)
        self._btn_step_out.setEnabled(False)
        self._btn_restart.setEnabled(True)
        self._btn_stop.setEnabled(True)

    def _set_continue_mode(self):
        self._is_running = False
        _set_debug_icon(self._btn_continue, "continue")
        self._btn_continue.setToolTip(f"Continue / Pause ({_key_label('continue')})")

    def set_running(self):
        self._is_running = True
        self._set_partial_warning(None)
        self._status.setText("Running…")
        _set_debug_icon(self._btn_continue, "pause")
        self._btn_continue.setToolTip(f"Pause ({_key_label('continue')})")
        self._btn_continue.setEnabled(True)
        for btn in (self._btn_step_into, self._btn_step_over, self._btn_step_to_child, self._btn_step_out):
            btn.setEnabled(False)
        self._btn_restart.setEnabled(True)
        self._btn_stop.setEnabled(True)

    def set_idle(self):
        self._set_continue_mode()
        self._set_partial_warning(None)
        self._status.setText("Not debugging")
        for btn in (self._btn_continue, self._btn_step_into, self._btn_step_over,
                    self._btn_step_to_child, self._btn_step_out, self._btn_stop):
            btn.setEnabled(False)
        self._btn_restart.setEnabled(True)
        self._stack_list.setRowCount(0)
        self._vars_table.setRowCount(0)
        self._var_search.clear()
